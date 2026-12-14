# cockpit-scheduler

`cockpit-scheduler` is a Cockpit module for creating, scheduling, and managing recurring server tasks from a web UI.

At a high level, the module lets operators automate:

- ZFS replication
- Automated ZFS snapshots
- Rsync jobs
- ZFS scrubs
- SMART self-tests
- Cloud Sync transfers with `rclone`
- Custom script or command execution

The Cockpit frontend stores task definitions, generates systemd services and timers, and uses backend scripts under `/opt/45drives/houston/scheduler/` to perform the actual work.

For end-user screens, task-by-task configuration details, scheduling behavior, retention rules, and Cloud Sync remote management, see the full [Task Scheduler User Guide](docs/Task_Scheduler_User_Guide.md).

## Repository Layout

- `scheduler/`
  Cockpit frontend application built with Vue/Vite.
- `houston-common/`
  Shared 45Drives UI/common code, included as a git submodule.
- `system_files/`
  Backend scripts, systemd templates, and packaged config assets that get installed onto the target system.
- `packaging/`
  RPM/DEB packaging assets used by the package pipeline.
- `docs/`
  User-facing documentation, including the full user guide.

## Supported Packaging Targets

The repository metadata currently defines package builds for:

- Ubuntu Focal
- Ubuntu Jammy
- Debian Bookworm
- Rocky Linux 8
- Rocky Linux 9

Those package targets are described in [manifest.json](manifest.json) and the distro packaging files under [packaging](packaging).

## Runtime Dependencies

The module expects these runtime dependencies on the target system:

- `cockpit`
- `python3`
- `rsync`
- `findutils`
- `smartmontools`
- `mbuffer`
- `rclone >= 1.59`
- `netcat`

Depending on which task types you actually use, you may also need:

- ZFS userspace tools for snapshot, scrub, and replication workflows
- SSH connectivity for remote replication or rsync jobs
- Valid cloud provider credentials or OAuth client information for Cloud Sync remotes

### Built-in OAuth client and token refresh (QA-14)

Packages no longer ship the 45Drives Google/Dropbox client secrets. The packaged
`cloud-sync-client-creds.json` holds only each provider's public `client_id` and
a `token_url` for `rclone-auth-server`'s RFC 6749 endpoint,
`POST https://cloud-sync.45d.io/oauth/token/{drive,cloud,dropbox}`. That server
adds the client secret, so rclone refreshes natively, including partway through
a long transfer.

- **New or edited remotes** that leave the client fields blank, or keep the
  built-in ID, are saved with the built-in `client_id` and `token_url` and no
  `client_secret`.
- **Existing remotes** are migrated the next time a Cloud Sync task runs. When
  the remote's `client_id` matches the packaged one, the task sets `token_url`,
  removes the stored built-in secret, and rewrites `rclone.conf` atomically with
  `0600` permissions, keeping the original owner.
- **Custom clients** (a different `client_id`) keep their own secret and refresh
  directly with the provider. Their tokens are never sent to the 45Drives
  server, and switching a remote to a custom ID drops the built-in `token_url`.
- **Legacy remotes** without client settings still use the old
  `/auth/refresh-token/*` pre-refresh.
- **Admin-managed creds files** without `token_url`, such as a modified file
  kept through an upgrade, keep the previous `client_id`/`client_secret` merge.

Rolling back to an older Scheduler still works: rclone uses `token_url`, and the
older script's pre-refresh still uses the legacy endpoint. The secrets shipped in
earlier packages should be rotated with the providers as a separate step.
Rotation breaks installs that haven't upgraded yet, so treat it as a release
decision rather than a code change.

## Snapshot Naming Compatibility

New automated snapshots and ZFS replication snapshots use `taskName-YYYY.MM.DD-HH.MM.SS`, for example `backup-2026.09.22-12.48.46`. A custom name replaces the task-name prefix; tiered schedules retain the optional `-tN` suffix before the timestamp. The timestamp continues to use the scheduler host's local time.

Existing snapshots are not renamed. Ownership matching accepts both the previous `YYYY-MM-DD_HH.MM.SS` format and the new dotted format, including custom prefixes and tiers. Retention uses ZFS creation metadata, and replication selects shared incremental bases by GUID, so changing the naming format does not itself require a full resync.

Deploy the updated scripts to every scheduler installation managing these snapshots. Older scheduler versions and external tools may have their own naming filters; verify those filters and support for tiered names before rollout. No changes to existing task settings are required.

## Build Prerequisites

To build from source locally, you should have:

- `git`
- `make`
- `node` and `yarn`
- `jq`
- `moreutils` for `sponge`

Notes:

- The build expects the `houston-common` submodule to be present.
- `bootstrap.sh` creates a local Yarn configuration and sets Yarn to use `node-modules` linking.
- The repo root declares `yarn@4.7.0`, but `bootstrap.sh` refreshes the local Yarn setup during the first build.

## Building From Source

### 1. Clone the repository

Clone with submodules:

```bash
git clone --recurse-submodules https://github.com/45Drives/cockpit-scheduler.git
cd cockpit-scheduler
```

If you already cloned it without submodules:

```bash
git submodule update --init --recursive
```

### 2. Build the project

The recommended build entry point is:

```bash
make
```

What `make` does in this repository:

- bootstraps Yarn locally if `.yarnrc.yml` is missing
- initializes the `houston-common` submodule if needed
- builds the shared `houston-common` packages
- installs frontend dependencies for `scheduler/`
- builds the Cockpit plugin into `scheduler/dist/`

Useful build variants:

```bash
make DEBUG=1
make clean
make clean-all
```

Notes:

- `DEBUG=1` disables minification in the frontend build.
- `clean` removes built outputs.
- `clean-all` also removes generated Yarn state and `node_modules`.

## Installing From Source

There are three main install paths supported by the Makefile.

### System Install

Install into the live filesystem:

```bash
sudo make install
```

If you also want Cockpit restarted automatically:

```bash
sudo make install RESTART_COCKPIT=1
```

Without `RESTART_COCKPIT=1`, restart Cockpit manually after install:

```bash
sudo systemctl restart cockpit.socket
```

This install path places files into:

- `/usr/share/cockpit/scheduler/`
  Cockpit plugin assets
- `/opt/45drives/houston/scheduler/`
  backend task scripts and systemd template files
- `/etc/45drives/houston/scheduler/`
  scheduler-related config assets

### Local Test Install

Install the Cockpit frontend into your user-local Cockpit plugin directory with a `-test` suffix:

```bash
make install-local
```

Optional:

```bash
make install-local RESTART_COCKPIT=1
```

This installs the plugin frontend into:

- `~/.local/share/cockpit/scheduler-test/`

It also invokes `scripts/install-local.sh` with `sudo` as needed. The script installs the supported-distribution runtime dependencies, copies `system_files/` into the live filesystem, runs the task-service migration, and reloads, enables, and restarts `houston-scheduler-monitor`.

This makes `make install-local` suitable for full local scheduler testing while keeping the UI isolated as `scheduler-test`. It does not alter the production `install`, remote-install, or package build paths, and it does not generate the packaged Cloud Sync OAuth credentials file.

### Remote Test Install

Install to another machine over SSH for testing:

```bash
make install-remote REMOTE_TEST_HOST=server.example.com REMOTE_TEST_USER=root
```

Optional:

```bash
make install-remote REMOTE_TEST_HOST=server.example.com REMOTE_TEST_USER=root RESTART_COCKPIT=1
```

The remote test install copies:

- frontend assets to the remote user's `~/.local/share/cockpit/scheduler-test/`
- `system_files/` into the remote filesystem root

For the backend portion to land successfully on the remote host, the remote user must have permission to write those target paths.

### Staged Install Root

If you need to stage files into a build root instead of installing directly into `/`, use `DESTDIR`:

```bash
make DESTDIR=/tmp/cockpit-scheduler-root install
```

This is the same pattern used by the RPM/DEB packaging flow.

## Cloud Sync OAuth Note for Source Installs

This is the main difference between a direct source install and a packaged install.

Packaged installs generate:

- `/etc/45drives/houston/scheduler/cloud-sync-client-creds.json`

Source installs via `make install` copy only the template:

- `/etc/45drives/houston/scheduler/cloud-sync-client-creds-template.json`

The Cloud Sync remote scripts look for the real JSON file at:

- `/etc/45drives/houston/scheduler/cloud-sync-client-creds.json`

If that file is missing, the module still works, but the built-in OAuth `client_id` and refresh `token_url` are not filled in for supported providers, and existing remotes are not migrated to native refresh. Users can still provide their own client credentials directly in the UI.

The template file looks like this:

```json
{
  "drive": {
    "client_id": "YOUR_GOOGLE_CLIENT_ID",
    "token_url": "https://cloud-sync.45d.io/oauth/token/drive"
  },
  "google cloud storage": {
    "client_id": "YOUR_GOOGLE_CLIENT_ID",
    "token_url": "https://cloud-sync.45d.io/oauth/token/cloud"
  },
  "dropbox": {
    "client_id": "YOUR_DROPBOX_CLIENT_ID",
    "token_url": "https://cloud-sync.45d.io/oauth/token/dropbox"
  }
}
```

If you want source installs to behave like packaged installs for built-in OAuth defaults, create `/etc/45drives/houston/scheduler/cloud-sync-client-creds.json` yourself. It contains no secrets, but keep it root-owned and not writable by other users, because its `token_url` decides where refresh tokens are sent. For example (matching packaged installs):

```bash
sudo install -d -m 755 /etc/45drives/houston/scheduler
sudo cp /etc/45drives/houston/scheduler/cloud-sync-client-creds-template.json \
  /etc/45drives/houston/scheduler/cloud-sync-client-creds.json
sudo chmod 600 /etc/45drives/houston/scheduler/cloud-sync-client-creds.json
```

Then replace the placeholder client IDs with the real ones. Do not add the built-in `client_secret`; it stays on the auth server.

## Packaging

For a generic distributable archive containing built artifacts and installed system files:

```bash
make package-generic
```

That produces versioned `.zip` and `.tar.gz` archives from the current tree.

Distribution-specific packaging assets live under [packaging](packaging), and the spec/rules files show how CI performs staged installs and package assembly for supported operating systems.

## Regression Checks

```bash
python3 -m pytest -q
yarn --cwd scheduler run type-check
node --test tests/qa-model-regressions.mjs
yarn --cwd scheduler run build
```

For isolated UI checks without a Cockpit connection, run
`node tests/qa-ui-fixture.mjs` and open `http://127.0.0.1:5187/qa`.
The fixture uses the real Vue components with mock commands and file writes;
it never executes scheduler operations on the host. Use `?mode=remote` to test
save-failure recovery (the first save fails, the second succeeds), `?mode=custom`
for dirty-state checks, `?mode=settings` for dialog layout/focus, or `?mode=logs`
for nested confirmation behavior. Stop it with Ctrl+C after testing.

### Live Server Harness

`tests/live-scheduler-qa.py` runs installed Scheduler scripts against real ZFS
datasets, transient systemd units and real cloud providers. Run it only on a
lab server as root, after `make install-remote REMOTE_TEST_HOST=<host> REMOTE_TEST_USER=root`:

Both live Python harnesses support Python 3.6 and newer, including Rocky 8's
system Python; a newer controller is not required. The main harness also runs
the component regression suite, which requires pytest. On Python 3.6, use
pytest 6.2.5 (pytest 7 and newer require a newer Python). Missing test tools
remain BLOCKED rather than counting as successful coverage.

```bash
cd /opt/45drives/houston/scheduler/tests
python3 live-scheduler-qa.py plan          # read-only coverage list
python3 live-scheduler-qa.py run --pool <disposable-pool> --confirm-disposable-data \
  --resume-mib 4096 --frontend-path /root/.local/share/cockpit/scheduler-test \
  --rclone-config /root/.config/rclone/rclone.conf \
  --cloud <drive-remote>:scheduler-qa --cloud <dropbox-remote>:scheduler-qa
```

Each run creates `<pool>/scheduler_qa_<runid>` (24 GiB quota) and one cloud
prefix per `--cloud` target, then destroys only resources carrying its ownership
marker. The original rclone config is copied, never modified, but forced OAuth
refreshes can rotate provider tokens, so use throwaway grants. The native OAuth
checks need a root-owned, secret-free
`/etc/45drives/houston/scheduler/cloud-sync-client-creds.json` with `token_url`
entries. They confirm that the Scheduler task itself migrated each
built-in-client remote, then force expiry and refresh through a Scheduler task
and again through direct rclone. Custom-client remotes must not be routed
through the proxy.
GCS targets need an explicit bucket (`remote:bucket/base`). Add
`--remote-host`/`--remote-pool` for SSH replication and `--allow-plaintext` for
Netcat/mBuffer on a trusted network. Interrupt tests can trigger real failure
alerts. Raise `--resume-mib` if a resume phase reports it finished before the
interrupt.

The private report and config stay in `/var/tmp/scheduler-qa-*/`; do not share
that directory. `report REPORT_JSON` exits 0 PASS, 1 FAIL, 2 INCOMPLETE.
`cleanup REPORT_JSON` recovers after an interruption or `--keep-data`. Browser,
packaging and long-expiry gates must be attested with
`record REPORT_JSON --finding QA-xx --status PASS --evidence FILE`, so a CLI-only
run never reports an overall PASS.

### Rocky 8 VM replication

On the packaged Scheduler host, place `rocky8-vm-qa.sh` beside the installed
test scripts. Run as root with `virsh` installed:

```bash
cd /opt/45drives/houston/scheduler/tests
# Only for a separate hypervisor; replace HOST with its address.
# export LIBVIRT_DEFAULT_URI=qemu+ssh://root@HOST/system
bash rocky8-vm-qa.sh check qa1208-r8-zs
# Replace labpool with the guest's disposable pool name from the check.
bash rocky8-vm-qa.sh run qa1208-r8-zs tank labpool --confirm-disposable-data
# Retest only SSH push, including interruption and Resume Only:
bash rocky8-vm-qa.sh push-ssh qa1208-r8-zs tank labpool --confirm-disposable-data
```

Both commands start a stopped VM and leave it running. The guest needs one
discoverable IPv4 address (guest agent or libvirt DHCP), verified root SSH key
access, Python 3, ZFS and mbuffer. Verify a new SSH host fingerprint against the
guest console before trusting it. Check the reported RAM against your intended
low-memory setup. The wrapper never resizes the VM, installs packages or creates
pools. Remote libvirt requires access to the hypervisor and direct SSH routing
from the Scheduler host to the guest. A host-only NAT subnet may not be reachable.

For `qa1208-*` guests on the fleet host, the wrapper uses the existing
`/tank/qa-vms/keys` identity and VM-name host record. It creates a temporary
SSH client alias under `/etc/ssh/ssh_config.d` so systemd tasks use the same
identity, then removes the alias on exit. No key is copied. If cleanup fails,
the report's temporary alias must be restored for the same verified guest
before retrying remote cleanup.

`run` repeats local checks and runs SSH push and pull with disposable data.
Allow space for the 3 GiB interruption payloads in both directions. Inspect
`replication/push_ssh`, `replication/pull_ssh` and `cleanup` in the private
report. The full release verdict remains incomplete without other coverage.
`push-ssh` selects `--replication-only push_ssh` and keeps preflight and cleanup.
After interruption, the matrix waits for the destination's original receiver
to exit before using its token. A token can appear while buffered writes are
still in progress. The receiver check requires `ps` and `awk` on the guest.

## Development Notes

Helpful Make targets:

```bash
make
make install
make install-local
make install-remote REMOTE_TEST_HOST=server.example.com REMOTE_TEST_USER=root
make clean
make help
```

Important implementation detail:

- task execution scripts and timer/service templates are expected under `/opt/45drives/houston/scheduler/`
- the Cockpit UI is expected under `/usr/share/cockpit/scheduler/`

So if you install by some method other than the provided Makefile or package pipeline, keep those paths aligned with what the code expects.

## User Documentation

For operator-facing documentation and screenshots, see:

- [Task Scheduler User Guide](docs/Task_Scheduler_User_Guide.md)

That guide covers:

- the dashboard
- creating, editing, scheduling, and removing tasks
- detailed configuration for every task type
- Cloud Sync remotes, OAuth behavior, and troubleshooting
