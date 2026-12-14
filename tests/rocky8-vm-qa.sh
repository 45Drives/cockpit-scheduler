#!/usr/bin/env bash
# Run on the Scheduler host with local or remote system libvirt access.
set -euo pipefail
export LC_ALL=C

fail() { echo "ERROR: $*" >&2; exit 1; }
usage() {
  echo "Usage: bash rocky8-vm-qa.sh check VM
       bash rocky8-vm-qa.sh run|push-ssh VM LOCAL_POOL GUEST_POOL --confirm-disposable-data
Set LIBVIRT_DEFAULT_URI for a separate hypervisor (default: qemu:///system).
All commands start a stopped guest and leave it running. Testing creates and
removes QA datasets on both pools and may trigger real failure alerts."
}

case ${1:-} in
  check) [[ $# == 2 ]] || { usage >&2; exit 2; } ;;
  run|push-ssh) [[ $# == 5 && $5 == --confirm-disposable-data ]] || { usage >&2; exit 2; }
       for pool in "$3" "$4"; do
         [[ $pool =~ ^[A-Za-z][A-Za-z0-9_.-]*$ ]] || fail "Expected a pool name, not a dataset."
       done ;;
  -h|--help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac
vm=$2
[[ $vm =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ]] || fail "Invalid VM name."
[[ $EUID == 0 ]] || fail "Run as root on the Scheduler host."
tests=$(cd -- "$(dirname -- "$0")" && pwd)
[[ -f $tests/live-scheduler-qa.py && -f $tests/replication-matrix.sh ]] ||
  fail "Install this script beside the live Scheduler harness and replication matrix."

virt() { virsh -c "${LIBVIRT_DEFAULT_URI:-qemu:///system}" "$@"; }
virt list --all --name | grep -Fx -- "$vm" >/dev/null || fail "No matching system VM: $vm"
case $(virt domstate "$vm") in
  'shut off') virt start "$vm" ;;
  running) ;;
  *) fail "Expected a running or shut-off guest." ;;
esac

deadline=$((SECONDS + 120))
while :; do
  for source in agent lease; do
    if addresses=$(virt domifaddr "$vm" --source "$source" 2>/dev/null); then
      mapfile -t ips < <(awk '$3=="ipv4" && $4 !~ /^127\./ {split($4,a,"/"); print a[1]}' \
        <<<"$addresses" | sort -u)
      ((${#ips[@]} <= 1)) || fail "Multiple guest IPv4 addresses; use the main harness with an explicit --remote-host."
      if ((${#ips[@]})); then
        ip=${ips[0]}
        break 2
      fi
    fi
  done
  ((SECONDS < deadline)) || fail "No guest IPv4 address. Check guest agent or libvirt DHCP."
  sleep 3
done

echo "$vm: $ip"
target=$ip
if [[ $vm == qa1208-* && -d /tank/qa-vms/keys ]]; then
  keys=/tank/qa-vms/keys
  [[ -r $keys/id_ed25519 && -r $keys/known_hosts ]] || fail "Missing QA fleet identity or host records."
  [[ $ip =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "Invalid guest address."
  # The matrix and its systemd services launch independent SSH clients.
  config=$(mktemp /etc/ssh/ssh_config.d/scheduler-qa-XXXXXXXX.conf)
  trap 'rm -f -- "$config"' EXIT
  trap 'exit 1' HUP INT TERM
  target=$(basename "$config" .conf)
  cat >"$config" <<EOF
Host $target
    HostName $ip
    HostKeyAlias $vm
    UserKnownHostsFile $keys/known_hosts
    IdentityFile $keys/id_ed25519
    IdentitiesOnly yes
    StrictHostKeyChecking yes
EOF
  [[ $(ssh -T -G "root@$target" | awk '$1=="hostname" {print $2}') == "$ip" ]] ||
    fail "SSH client does not load the QA alias."
fi
peer=(ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=5 -- "root@$target")
until "${peer[@]}" true; do
  ((SECONDS < deadline)) || fail "Check SSH readiness, verified host key and root key access for $ip."
  sleep 5
done

"${peer[@]}" bash -s -- "${4:-}" <<'GUEST'
set -eu
source /etc/os-release
echo "$PRETTY_NAME"
[[ $ID == rocky && $VERSION_ID == 8.* ]] || { echo "Expected Rocky Linux 8" >&2; exit 1; }
awk '/^MemTotal:/ {printf "Guest RAM: %.0f MiB\n", $2/1024}' /proc/meminfo
python3 -V
for tool in zfs zpool mbuffer; do
  command -v "$tool" || { echo "Missing guest tool: $tool" >&2; exit 1; }
done
zpool list -o name,health,free
if [[ -n ${1:-} ]]; then
  [[ $(zpool list -H -o health "$1") == ONLINE ]] || { echo "Guest pool not ONLINE: $1" >&2; exit 1; }
fi
GUEST

[[ $1 != check ]] || exit 0
selection=()
if [[ $1 == push-ssh ]]; then
  selection=(--replication-only push_ssh)
fi
[[ $(zpool list -H -o health "$3") == ONLINE ]] || fail "Local pool not ONLINE: $3"
python3 "$tests/live-scheduler-qa.py" run --pool "$3" \
  --remote-host "$target" --remote-pool "$4" --remote-user root \
  --resume-mib 3072 --timeout 1800 --frontend-path /usr/share/cockpit/scheduler \
  --confirm-disposable-data "${selection[@]}"
