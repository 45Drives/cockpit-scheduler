#!/usr/bin/env python3
"""Opt-in appliance QA using disposable, ownership-marked data. Python 3.6+."""

import argparse
import configparser
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone


TESTS = Path(__file__).resolve().parent
INSTALLED = Path("/opt/45drives/houston/scheduler")
CREDENTIALS = Path("/etc/45drives/houston/scheduler/cloud-sync-client-creds.json")
CREDENTIALS_OWNER = 0
OWNER_PROPERTY = "org.45drives:scheduler-qa"
PHASES = ("dryrun", "full", "incremental", "force-full", "resume-no-token", "interrupt-resume")
CASES = ("push_local", "push_ssh", "push_netcat", "push_mbuffer",
         "pull_ssh", "pull_netcat", "pull_mbuffer")
PROVIDERS = {"drive": "drive", "google cloud storage": "cloud", "dropbox": "dropbox"}

# These are actual release gates, not assertions about source text or mock UIs.
GATES = {
    "SEC-01": "Live elevated Cockpit: malicious client_id/SMB client.json cannot execute commands.",
    "SEC-02": "Live import rejects traversal, CR/LF/NUL and unit/calendar injection without writes.",
    "SEC-03": "Live OAuth dialogs reject wrong-origin and wrong-window messages.",
    "SEC-04": "Live UI and SSH helpers reject option/shell injection; probes stop only their own PID.",
    "SEC-05": "Trusted-network Netcat/mBuffer: verify peer restriction/bind address and UI warning.",
    "SEC-06": "Live remote CRUD uses stdin, config 0600/parent 0700, no secrets in argv/console/logs.",
    "SEC-07": "Live UI rejects dangerous rsync/rclone custom arguments without executing them.",
    "SEC-08": "Live debug-log clear and notification writers reject symlinks; new logs are 0600.",
    "SEC-09": "New SSH host is accepted once; changed host key is rejected (do not alter production keys).",
    "SEC-10": "Live remote CRUD rejects INI section/option injection without partial config writes.",
    "SEC-11": "Cockpit account in adm but not wheel cannot obtain privileged task templates/actions.",
    "QA-01": "Both transports/themes: status role and measured warning contrast >=4.5:1.",
    "QA-02": "Build/install Bookworm AND Trixie DEBs: valid credential JSON, 0600, no template left.",
    "QA-03": "Actual Cockpit at 1024x768 AND 800x700: toolbar visible, no document overflow/header overlap.",
    "QA-04": "Settings at 800x700: Vacuum Journal entirely inside dialog.",
    "QA-05": "Backend rejects remote save, Save re-enables; corrected retry succeeds.",
    "QA-06": "Confirm Clean Debug Log: parent LogView remains open and log is truncated.",
    "QA-07": "Add ZFS/Cloud Sync at 800px AND 576px: all controls inside dialog.",
    "QA-08": "Escape closes pristine dialogs, dirty state confirms discard, focus returns to opener.",
    "QA-09": "Keyboard-visible focus and accessible names on affected controls/remote dialogs.",
    "QA-10": "Matching checkout: production frontend build AND TypeScript check succeed.",
    "QA-11": "Actual Rocky EL9 RPM upgrade preserves a deliberately modified credential config.",
    "QA-12": "Build all six package targets; About/version embeds correct release, not built_from_source.",
    "QA-13": "Installed frontend AND tests/scripts are root-owned and not group/other writable.",
    "QA-14": "Proxy deployment + scheduler opt-in migration; Drive/GCS/Dropbox long-transfer expiry, "
             "restart, outage, rotation, custom-client isolation and rollback; only then remove secrets.",
    "QA-15": "Invalid imported env values leave no uploaded script/unit/registration; valid import works.",
    "QA-16": "Unchanged/reverted Custom Task closes cleanly; edited task confirms discard.",
    "QA-17": "Execution label, unique populated remote DOM IDs, task deletion removes only own debug log.",
    "QA-18": "Measured pending/danger/red-warning contrast >=4.5:1 in both themes.",
    "QA-19": "Actual dialog DOM: no nested headings or block children of paragraphs.",
    "QA-20": "Build/install Debian packages: architecture and concrete netcat dependency resolve.",
    "QA-21": "Release package/frontend/manifest versions agree; validate final built artifacts.",
}


class Failed(RuntimeError):
    pass


class Blocked(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Failed(message)


def safe_pool(value):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", value) or value in {"log", "mirror", "raidz"}:
        raise argparse.ArgumentTypeError("provide a pool name, not a dataset/path")
    return value


def safe_host(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value):
        raise argparse.ArgumentTypeError("invalid SSH host")
    return value


def safe_user(value):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]*", value):
        raise argparse.ArgumentTypeError("invalid SSH user")
    return value


def cloud_target(value):
    remote, separator, base = value.partition(":")
    if not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", remote):
        raise argparse.ArgumentTypeError("expected simple-remote:bucket-or-disposable-base")
    if not base or base.startswith("/") or any(p in {"", ".", ".."} for p in base.split("/")):
        raise argparse.ArgumentTypeError("a nonempty relative disposable cloud base is required")
    if any(ord(c) < 32 for c in base) or "\\" in base:
        raise argparse.ArgumentTypeError("invalid cloud base")
    return value


EXPIRY_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)\Z")


def parse_expiry(value):
    # rclone writes nanosecond RFC 3339 times; parse by hand because Python 3.6 lacks fromisoformat.
    match = EXPIRY_RE.match(str(value))
    require(match is not None, "token expiry is not an RFC 3339 timestamp")
    parts = match.groups()
    micros = int((parts[6] or "0")[:6].ljust(6, "0"))
    zone = timezone.utc
    if parts[7] != "Z":
        offset = timedelta(hours=int(parts[7][1:3]), minutes=int(parts[7][4:6]))
        zone = timezone(offset if parts[7][0] == "+" else -offset)
    return datetime(*(int(p) for p in parts[:6]), micros, tzinfo=zone)


def manifest(directory):
    result = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            result[relative] = "link:" + os.readlink(path)
        elif path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            result[relative] = digest.hexdigest()
    return result


def seed(directory, mib):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "nested folder").mkdir(exist_ok=True)
    for name in ("plain.txt", "-leading-dash.txt", "nested folder/spaced name.txt", "empty"):
        (directory / name).write_bytes(b"" if name == "empty" else os.urandom(257))
    with (directory / "payload.bin").open("wb") as stream:
        for _ in range(mib):
            stream.write(os.urandom(1024 * 1024))


def matrix_results(output, case):
    found = re.findall(r"^\s*\[(PASS|FAIL|SKIP)\] (\w+) / ([\w-]+)(?: |$)", output, re.M)
    require(len(found) == len(PHASES), "matrix did not report all six phases exactly once")
    require({(c, p) for _, c, p in found} == {(case, p) for p in PHASES},
            "matrix reported unexpected/missing phases")
    return {p: ("BLOCKED" if status == "SKIP" else status) for status, _, p in found}


def verdict(report):
    statuses = [item["status"] for item in report["checks"].values()]
    statuses += [report["attestations"].get(gate, {}).get("status", "BLOCKED") for gate in GATES]
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS" if report["finished"] and statuses and all(s == "PASS" for s in statuses) else "INCOMPLETE"


def save_report(path, report):
    report["verdict"] = verdict(report)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    temporary.chmod(0o600)
    temporary.replace(path)


class Harness:
    def __init__(self, args):
        self.args = args
        self.run_id = uuid.uuid4().hex[:12]
        self.work = Path(tempfile.mkdtemp(prefix="scheduler-qa-", dir="/var/tmp"))
        self.work.chmod(0o700)
        self.report_path = self.work / "report.json"
        self.prefix = "scheduler_qa_" + self.run_id
        self.task_prefix = "Qa" + self.run_id
        self.root = args.pool + "/" + self.prefix
        self.data = self.work / "data"
        self.config = self.work / "rclone.conf"
        self.env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(self.work),
                    "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        self.report = {"run_id": self.run_id, "started": datetime.now(timezone.utc).isoformat(),
                       "finished": False, "checks": {}, "attestations": {}, "required_gates": GATES,
                       "settings": {key: getattr(args, key) for key in
                                    ("remote_host", "remote_user", "remote_pool", "ssh_port", "timeout")},
                       "resources": {"datasets": [], "units": [], "cloud": []}}
        self.persist()

    def persist(self):
        save_report(self.report_path, self.report)

    def command(self, argv, label, env=None, timeout=None, allow_failure=False, input_data=None):
        process = subprocess.Popen(
            [str(a) for a in argv], env=self.env if env is None else env,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            output, _ = process.communicate(input_data, timeout=timeout or self.args.timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                # The child exited between communicate's timeout and group cleanup.
                process.wait()
            process.communicate()
            if isinstance(error, KeyboardInterrupt):
                raise
            raise Failed(label + " timed out; inspect the exact QA unit journal")
        if process.returncode and not allow_failure:
            # Provider/pytest output can contain credentials. Never print it automatically.
            raise Failed("{} exited {}; raw output suppressed".format(label, process.returncode))
        return process.returncode, output.decode("utf-8", errors="replace")

    def check(self, name, function):
        try:
            detail = function()
        except Blocked as error:
            status, detail = "BLOCKED", str(error)
        except (Failed, OSError, ValueError, configparser.Error, ET.ParseError) as error:
            status = "FAIL"
            detail = str(error) if isinstance(error, Failed) else type(error).__name__ + "; inspect private run state"
        else:
            status, detail = "PASS", detail or "completed"
        self.report["checks"][name] = {"status": status, "detail": detail}
        self.persist()
        print("{}: {}".format(name, status), flush=True)

    def tools(self, *names):
        missing = [name for name in names if not shutil.which(name, path=self.env["PATH"])]
        if missing:
            raise Blocked("missing tools: " + ", ".join(missing))

    def side(self, remote, argv, label, **kwargs):
        if remote:
            argv = ["ssh", "-p", str(self.args.ssh_port), "-o", "BatchMode=yes",
                    "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
                    "--", self.args.remote_user + "@" + self.args.remote_host,
                    " ".join(shlex.quote(a) for a in argv)]
        return self.command(argv, label, **kwargs)

    def provision(self, remote=False):
        pool = self.args.remote_pool if remote else self.args.pool
        root = pool + "/" + self.prefix
        _, health = self.side(remote, ["zpool", "list", "-H", "-o", "health", pool], "pool health")
        require(health.strip() == "ONLINE", "refusing an unhealthy pool")
        mountpoint = "/var/tmp/" + self.prefix if remote else str(self.data)
        # No -p: an existing dataset must cause failure, never adoption/destruction.
        self.side(remote, ["zfs", "create", "-o", OWNER_PROPERTY + "=" + self.run_id,
                          "-o", "mountpoint=" + mountpoint,
                          "-o", "quota={}G".format(self.args.quota_gib),
                          "-o", "compression=off", root], "create owned QA root")
        self.report["resources"]["datasets"].append(
            {"remote": remote, "name": root, "pool": pool})
        self.persist()
        return root

    def preflight(self):
        self.tools("zfs", "zpool", "systemctl", "systemd-run", "python3")
        require(INSTALLED.joinpath("scripts/replication-script.py").is_file(),
                "install scheduler before running live QA")
        self.command(["systemctl", "show", "--property=Version"], "systemd availability")
        self.provision()
        self.source = self.data / "source"
        seed(self.source, self.args.payload_mib)
        self.expected = manifest(self.source)
        return "healthy pool; fresh marked dataset; real random-file fixture"

    def regression_tests(self):
        code, _ = self.command(["python3", "-m", "pytest", "--version"], "pytest availability",
                               allow_failure=True)
        if code:
            raise Blocked("pytest is not installed; install the existing test dependency")
        junit = self.work / "regressions.xml"
        # The extra-args parity suite drives the TypeScript form via Node and needs the source tree.
        self.command(["python3", "-m", "pytest", "-q", str(TESTS), "--junitxml=" + str(junit),
                      "--ignore=" + str(TESTS / "test_extra_args_matrix.py")],
                     "component regressions")
        root = ET.parse(junit).getroot()
        cases = list(root.iter("testcase"))
        require(bool(cases), "pytest collected no test cases")
        skipped = sum(1 for case in cases if case.find("skipped") is not None)
        if skipped:
            raise Blocked("{} component tests collected; {} skipped; see private XML".format(len(cases), skipped))
        return "{} component regressions passed (not live UI evidence)".format(len(cases))

    def permissions(self):
        paths = [INSTALLED / "scripts", TESTS]
        if self.args.frontend_path is None:
            raise Blocked("supply --frontend-path for the actual installed Cockpit frontend")
        paths.append(self.args.frontend_path)
        for root in paths:
            require(root.is_dir(), "installed permission-check directory is missing")
            for path in [root] + list(root.rglob("*")):
                info = path.lstat()
                require(not stat.S_ISLNK(info.st_mode), "symlink in deployment; inspect permissions manually")
                require(info.st_uid == CREDENTIALS_OWNER and not info.st_mode & 0o022,
                        "deployment contains a non-root-owned or group/other-writable entry")
        return "frontend, backend and test bundle ownership/modes checked"

    def task(self, template, suffix, script, values, arguments=()):
        name = self.task_prefix + "_" + suffix
        unit = "houston_scheduler_" + template + "_" + name + ".service"
        if unit not in self.report["resources"]["units"]:
            self.report["resources"]["units"].append(unit)
            self.persist()
        environment = dict(self.env, taskName=name, HOUSTON_SCHEDULER_UNIT=unit,
                           HOUSTON_SCHEDULER_MAX_ATTEMPTS="1")
        environment.update({k: str(v) for k, v in values.items()})
        command = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                   "--unit=" + unit, "--service-type=notify", "--property=NotifyAccess=all",
                   "--property=TimeoutStartSec=" + str(self.args.timeout),
                   "--property=RuntimeMaxSec=" + str(self.args.timeout),
                   "--property=TimeoutStopSec=30"]
        command += ["--setenv=" + k + "=" + v for k, v in environment.items()]
        command += ["--", "/usr/bin/python3", str(INSTALLED / "scripts" / script)] + list(arguments)
        self.command(command, template + " " + suffix)

    def rsync(self):
        self.tools("rsync")
        for parallel in (False, True):
            destination = self.data / ("rsync-parallel" if parallel else "rsync")
            destination.mkdir()
            values = {"rsyncConfig_local_path": str(self.source) + "/",
                      "rsyncConfig_target_info_path": str(destination) + "/",
                      "rsyncConfig_rsyncOptions_archive_flag": "true",
                      "rsyncConfig_rsyncOptions_parallel_flag": str(parallel).lower(),
                      "rsyncConfig_rsyncOptions_parallel_threads": "2",
                      "RSYNC_DEBUG_LOG": self.work / "rsync-debug.log"}
            self.task("RsyncTask", "rsync" + str(int(parallel)), "rsync-script.py", values)
            require(manifest(destination) == self.expected, "rsync SHA256 manifest mismatch")
        return "serial/parallel installed rsync tasks; filenames, empty files and SHA256 verified"

    def read_config(self):
        parser = configparser.ConfigParser(interpolation=None)
        with self.config.open(encoding="utf-8") as stream:
            parser.read_file(stream)
        return parser

    def write_config(self, parser):
        with self.config.open("w", encoding="utf-8") as stream:
            parser.write(stream)
        self.config.chmod(0o600)

    def cloudsync(self, remote, target, suffix):
        self.tools("rclone")
        destination = self.data / ("download-" + suffix)
        # The UI stores the remote inside target_path; a bare path would be written to the local cwd.
        remote_target = remote + ":" + target
        values = {"cloudSyncConfig_local_path": self.source,
                  "cloudSyncConfig_target_path": remote_target,
                  "cloudSyncConfig_direction": "push", "cloudSyncConfig_type": "copy",
                  "cloudSyncConfig_rclone_remote": remote,
                  "cloudSyncConfig_rclone_config_path": self.config,
                  "cloudSyncConfig_rcloneOptions_checksum_flag": "true",
                  "CLOUDSYNC_DEBUG_LOG": self.work / ("cloud-" + suffix + ".log")}
        self.task("CloudSyncTask", "cloud_" + suffix, "cloudsync-script.py", values)
        self.rclone(["copy", remote_target, str(destination)], "download cloud fixture")
        actual = manifest(destination)
        actual.pop(".scheduler-qa-owner", None)
        require(actual == self.expected, "cloud round-trip SHA256 manifest mismatch")
        return "installed cloud task plus independent download/SHA256 verification"

    def rclone(self, arguments, label, **kwargs):
        return self.command(["rclone", "--config", str(self.config)] + arguments, label, **kwargs)

    def cloud_local(self):
        self.tools("rclone")
        parser = configparser.ConfigParser(interpolation=None)
        parser["qa_local"] = {"type": "local"}
        if self.config.exists():
            existing = self.read_config()
            for section in existing:
                if section != "DEFAULT":
                    parser[section] = dict(existing[section])
        self.write_config(parser)
        target = self.data / "rclone-local"
        values = {"cloudSyncConfig_rcloneOptions_dry_run_flag": "true",
                  "cloudSyncConfig_local_path": self.source,
                  "cloudSyncConfig_target_path": "qa_local:" + str(target),
                  "cloudSyncConfig_rclone_remote": "qa_local",
                  "cloudSyncConfig_rclone_config_path": self.config,
                  "CLOUDSYNC_DEBUG_LOG": self.work / "cloud-dryrun.log"}
        self.task("CloudSyncTask", "cloud_dryrun", "cloudsync-script.py", values)
        require(not target.exists() or not manifest(target), "cloud dry run wrote files")
        self.cloudsync("qa_local", str(target), "local")
        # Modify bytes, not just timestamps, then run a second real task.
        original = (self.source / "plain.txt").read_bytes()
        (self.source / "plain.txt").write_bytes(b"incremental-" + original)
        try:
            self.expected = manifest(self.source)
            self.cloudsync("qa_local", str(target), "incremental")
        finally:
            (self.source / "plain.txt").write_bytes(original)
            self.expected = manifest(self.source)
        return "dry run, full and incremental local-rclone cloud tasks; SHA256 round trips"

    def import_cloud(self):
        if not self.args.cloud:
            raise Blocked("supply dedicated test --cloud remotes and --rclone-config")
        if self.args.rclone_config is None:
            raise Blocked("--rclone-config is required for cloud tests")
        parser = configparser.ConfigParser(interpolation=None)
        with self.args.rclone_config.open(encoding="utf-8") as stream:
            parser.read_file(stream)
        require(not parser.defaults(), "dedicated rclone config must not use DEFAULT credentials")
        selected = self.read_config() if self.config.exists() else configparser.ConfigParser(interpolation=None)
        for target in self.args.cloud:
            remote = target.split(":", 1)[0]
            require(parser.has_section(remote), "dedicated cloud remote not found")
            require(parser.get(remote, "type") in {"drive", "dropbox", "google cloud storage", "s3"},
                    "only direct Drive/GCS/Dropbox/S3 test remotes are supported")
            require(remote != "qa_local", "qa_local is reserved")
            selected[remote] = dict(parser[remote])
        self.write_config(selected)
        return "only explicitly named dedicated test remotes copied to private config"

    def cloud_provider(self, target, index):
        self.tools("rclone")
        remote, base = target.split(":", 1)
        # Distinct remotes may share one provider account, so every target gets its own prefix.
        prefix = base + "/" + self.prefix + "_" + str(index)
        marker = self.work / "cloud-owner"
        marker.write_text(self.run_id, encoding="ascii")
        code, existing = self.rclone(["lsf", remote + ":" + prefix, "--recursive"],
                                     "inspect fresh cloud prefix", allow_failure=True)
        require(code == 3 or (code == 0 and not existing.strip()),
                "cloud prefix is not demonstrably empty/missing; refusing adoption")
        self.report["resources"]["cloud"].append({"remote": remote, "prefix": prefix})
        self.persist()
        self.rclone(["copyto", str(marker), remote + ":" + prefix + "/.scheduler-qa-owner"],
                    "write cloud ownership marker")
        return self.cloudsync(remote, prefix, "provider" + str(index))

    def builtin_client(self, provider):
        if not CREDENTIALS.is_file():
            raise Blocked("install the packaged OAuth client file " + str(CREDENTIALS))
        info = CREDENTIALS.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == CREDENTIALS_OWNER and not info.st_mode & 0o022,
                "OAuth client file must be root-owned and not group/other writable")
        entry = json.loads(CREDENTIALS.read_text(encoding="utf-8")).get(provider)
        require(isinstance(entry, dict), "OAuth client file lacks provider " + provider)
        require("client_secret" not in entry, "OAuth client file still ships a client_secret")
        require(str(entry.get("token_url", "")).startswith("https://") and entry.get("client_id"),
                "OAuth client file lacks client_id/HTTPS token_url for " + provider)
        return entry

    def expire_token(self, remote):
        parser = self.read_config()
        token = json.loads(parser[remote].get("token", "{}"))
        require(isinstance(token, dict) and bool(token.get("refresh_token")),
                "dedicated OAuth remote has no refresh token")
        token["expiry"] = "2000-01-01T00:00:00Z"
        parser[remote]["token"] = json.dumps(token)
        self.write_config(parser)

    def require_refreshed(self, remote, label):
        updated = json.loads(self.read_config()[remote].get("token", "{}"))
        require(isinstance(updated, dict), "invalid updated token structure")
        expiry = parse_expiry(updated.get("expiry", ""))
        require(expiry.tzinfo is not None, "refreshed token has no timezone")
        require(expiry > datetime.now(timezone.utc) and bool(updated.get("access_token")),
                label + " did not persist a newly valid access token")
        require(bool(updated.get("refresh_token")), "refresh token lost after " + label)

    def oauth(self, provider):
        matching = [r for r in self.report["resources"]["cloud"]
                    if self.read_config().get(r["remote"], "type") == provider]
        if not matching:
            raise Blocked("no dedicated " + provider + " test remote")
        entry = self.builtin_client(provider)
        migrated = 0
        for index, resource in enumerate(matching):
            remote = resource["remote"]
            section = self.read_config()[remote]
            if section.get("client_id") != entry["client_id"]:
                # Custom clients must never be pointed at the 45Drives proxy.
                require(section.get("token_url") != entry["token_url"],
                        "custom-client remote was routed through the built-in proxy")
                continue
            # The cloud-live task already ran Scheduler, which must have migrated the remote itself.
            require(section.get("token_url") == entry["token_url"] and "client_secret" not in section,
                    "Scheduler did not migrate built-in remote to token_url without client_secret")
            self.expire_token(remote)
            self.cloudsync(remote, resource["prefix"], "oauth-" + PROVIDERS[provider] + str(index))
            self.require_refreshed(remote, "Scheduler cloud task")
            self.expire_token(remote)
            # Direct rclone in a new process proves refresh does not depend on Scheduler's pre-refresh.
            self.rclone(["lsf", remote + ":" + resource["prefix"], "--max-depth", "1"], "native OAuth refresh")
            self.require_refreshed(remote, "direct rclone")
            require("client_secret" not in self.read_config()[remote], "client_secret reappeared")
            migrated += 1
        if not migrated:
            raise Blocked("no " + provider + " test remote uses the packaged client ID")
        return ("Scheduler migrated {} remote(s) to the proxy; forced-expiry refresh via Scheduler task "
                "and direct rclone; no client_secret stored").format(migrated)

    def autosnapshot(self):
        dataset = self.root + "/autosnap"
        self.command(["zfs", "create", dataset], "create autosnapshot dataset")
        fixture = self.data / "autosnap" / "real-data.txt"
        fixture.write_bytes(os.urandom(4096))
        before = hashlib.sha256(fixture.read_bytes()).hexdigest()
        self.task("AutomatedSnapshotTask", "autosnap", "autosnap-script.py", {
            "autoSnapConfig_filesystem_dataset": dataset,
            "autoSnapConfig_snapshotRetention_retentionTime": "0",
            "AUTOSNAP_DEBUG_LOG": self.work / "autosnap.log",
        })
        _, snapshots = self.command(["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "-r", dataset],
                                    "inspect created snapshot")
        names = snapshots.splitlines()
        require(len(names) == 1 and names[0].startswith(dataset + "@"), "expected one real autosnapshot")
        snapshot_file = fixture.parent / ".zfs/snapshot" / names[0].split("@", 1)[1] / fixture.name
        require(hashlib.sha256(snapshot_file.read_bytes()).hexdigest() == before,
                "autosnapshot file SHA256 mismatch")
        return "installed autosnapshot task created a readable snapshot with identical real bytes"

    def custom(self):
        probe = self.work / "custom-probe.py"
        destination = self.data / "custom-result"
        probe.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text('qa-ok')\n",
                         encoding="ascii")
        self.task("CustomTask", "custom", "run-custom-task.py",
                  {"CUSTOM_TASK_DEBUG_LOG": self.work / "custom.log"},
                  ("/usr/bin/python3", str(probe), str(destination)))
        require(destination.read_text() == "qa-ok", "custom task did not execute fixture script")
        return "installed custom runner under real notify-type systemd unit"

    def replication(self, case):
        if case != "push_local" and not self.args.remote_host:
            raise Blocked("requires explicit --remote-host and --remote-pool; no default SSH target")
        if any(transport in case for transport in ("netcat", "mbuffer")):
            if not self.args.allow_plaintext:
                raise Blocked("requires --allow-plaintext on an isolated trusted network")
        self.tools("bash", "pv", "mbuffer", "nc", "ssh", "ss")
        remote = case != "push_local"
        if remote and not any(r["remote"] for r in self.report["resources"]["datasets"]):
            self.provision(remote=True)
        source_remote = case.startswith("pull_")
        source_pool = self.args.remote_pool if source_remote else self.args.pool
        source_ds = source_pool + "/" + self.prefix + "/src_" + case
        self.side(source_remote, ["zfs", "create", source_ds], "create matrix source")
        _, mountpoint = self.side(source_remote, ["zfs", "get", "-H", "-o", "value", "mountpoint", source_ds],
                                  "matrix mountpoint")
        self.side(source_remote, ["dd", "if=/dev/urandom", "of=" + mountpoint.strip() + "/base.bin",
                                  "bs=1M", "count=" + str(self.args.payload_mib), "status=none"],
                  "seed real replication bytes")
        environment = dict(self.env, LOCAL_POOL=self.args.pool, REMOTE_POOL=self.args.remote_pool or self.args.pool,
                           REMOTE_HOST=self.args.remote_host or "", REMOTE_USER=self.args.remote_user,
                           SSH_PORT=str(self.args.ssh_port), TEST_PREFIX=self.prefix, TASK_PREFIX=self.task_prefix,
                           SEED_MB=str(self.args.payload_mib), INCREMENT_MB="4",
                           RESUME_SEED_MB=str(self.args.resume_mib),
                           MIN_RECV_BYTES=str(8 * 1024 * 1024), RUN_TIMEOUT=str(self.args.timeout),
                           LOGDIR=str(self.work / "matrix"), SYSTEMD_DIR="/etc/systemd/system",
                           SCRIPT_PATH=str(INSTALLED / "scripts/replication-script.py"))
        unit = "houston_scheduler_ZfsReplicationTask_" + self.task_prefix + "_" + case + ".service"
        self.report["resources"]["units"].append(unit)
        self.persist()
        script = ["bash", str(TESTS / "replication-matrix.sh")]
        self.command(script + ["create-tasks", "--case", case], "create matrix unit", env=environment)
        code, output = self.command(script + ["run", "--case", case], "replication phase matrix",
                                    env=environment, timeout=self.args.timeout * 7, allow_failure=True)
        results = matrix_results(output, case)
        for phase, status in results.items():
            self.report["checks"]["replication/" + case + "/" + phase] = {"status": status}
        self.persist()
        require(code == 0 and "FAIL" not in results.values(), "one or more replication phases failed")
        if "BLOCKED" in results.values():
            raise Blocked("transfer finished before interruption; raise --resume-mib; resume proof is missing")
        # Send the same manifest implementation to the peer; never interpolate paths into Python.
        destination_remote = remote and not source_remote
        destination_pool = self.args.remote_pool if destination_remote else self.args.pool
        destination_ds = destination_pool + "/" + self.prefix + "/dst_" + case
        digests = []
        hash_script = ("import hashlib, json, os, sys\nfrom pathlib import Path\n"
                       + inspect.getsource(manifest)
                       + "\nprint(hashlib.sha256(json.dumps(manifest(Path(sys.argv[1])), "
                       "sort_keys=True).encode()).hexdigest())\n")
        for side, dataset in ((source_remote, source_ds), (destination_remote, destination_ds)):
            _, mountpoint = self.side(side, ["zfs", "get", "-H", "-o", "value", "mountpoint", dataset],
                                      "replica mountpoint")
            _, digest = self.side(side, ["python3", "-c", hash_script, mountpoint.strip()],
                                  "hash complete replicated file tree")
            digests.append(digest.strip())
        require(digests[0] == digests[1] and re.fullmatch("[0-9a-f]{64}", digests[0]),
                "replication file SHA256 mismatch")
        return "six live phases, snapshot GUID checks and complete file-tree SHA256 equality"

    def cleanup(self):
        failures = []
        for unit in self.report["resources"]["units"]:
            try:
                code, load_state = self.command(["systemctl", "show", unit, "-p", "LoadState", "--value"],
                                                "inspect exact QA unit", allow_failure=True)
                require(code == 0 or load_state.strip() == "not-found", "could not inspect exact QA unit")
                if load_state.strip() != "not-found":
                    self.command(["systemctl", "stop", unit], "stop exact QA unit")
                for extension in (".service", ".env", ".lastrun", ".lastrun.tmp"):
                    path = Path("/etc/systemd/system") / (unit[:-8] + extension)
                    if path.exists() or path.is_symlink():
                        path.unlink()
                self.command(["systemctl", "reset-failed", unit], "reset QA unit", allow_failure=True)
            except (Failed, OSError) as error:
                failures.append(type(error).__name__ + ": exact QA unit cleanup failed")
        self.command(["systemctl", "daemon-reload"], "reload after QA unit cleanup")
        if self.args.keep_data:
            require(not failures, "; ".join(failures))
            raise Blocked("data/config preserved in private run directory; units stopped; cleanup not proven")
        for resource in self.report["resources"]["cloud"]:
            if resource.get("cleaned"):
                continue
            try:
                target = resource["remote"] + ":" + resource["prefix"]
                _, marker = self.rclone(["cat", target + "/.scheduler-qa-owner"], "check cloud ownership")
                require(marker == self.run_id, "cloud ownership marker mismatch; refusing purge")
                self.rclone(["purge", target], "purge owned cloud prefix")
                resource["cleaned"] = True
                self.persist()
            except (Failed, OSError) as error:
                failures.append(type(error).__name__ + ": cloud prefix retained; ownership/deletion failed")
        # If stopping an exact unit failed, do not destroy datasets it may still be using.
        if not failures:
            for resource in reversed(self.report["resources"]["datasets"]):
                if resource.get("cleaned"):
                    continue
                try:
                    _, owner = self.side(resource["remote"], ["zfs", "get", "-H", "-o", "value",
                                                              OWNER_PROPERTY, resource["name"]], "check dataset ownership")
                    require(owner.strip() == self.run_id, "dataset owner mismatch; refusing destroy")
                    self.side(resource["remote"], ["zfs", "destroy", "-r", resource["name"]],
                              "destroy owned QA dataset")
                    resource["cleaned"] = True
                    self.persist()
                except (Failed, OSError) as error:
                    failures.append(type(error).__name__ + ": marked dataset cleanup failed")
        require(not failures, "; ".join(failures))
        return "exact units removed; owned datasets/cloud prefixes removed; private evidence/config retained"

    def run(self):
        print("Private report: " + str(self.report_path), flush=True)
        completed = False
        try:
            self.check("preflight", self.preflight)
            case = self.args.replication_only
            if not case:
                self.check("component-regressions", self.regression_tests)
                self.check("deployment-permissions", self.permissions)
            if self.report["checks"]["preflight"]["status"] != "PASS":
                self.report["checks"]["live-data"] = {"status": "BLOCKED", "detail": "preflight did not pass"}
            elif case:
                self.check("replication/" + case, lambda: self.replication(case))
            else:
                for name, function in (("rsync-live", self.rsync), ("cloud-local-live", self.cloud_local),
                                       ("autosnapshot-live", self.autosnapshot), ("custom-live", self.custom)):
                    self.check(name, function)
                self.check("cloud-config", self.import_cloud)
                if self.report["checks"]["cloud-config"]["status"] == "PASS":
                    for index, target in enumerate(self.args.cloud):
                        self.check("cloud-live/" + str(index),
                                   lambda t=target, i=index: self.cloud_provider(t, i))
                for provider in PROVIDERS:
                    self.check("native-oauth/" + PROVIDERS[provider], lambda p=provider: self.oauth(p))
                for case in CASES:
                    self.check("replication/" + case, lambda c=case: self.replication(c))
            completed = True
        finally:
            if not completed:
                self.report["checks"]["runner"] = {"status": "FAIL", "detail": "run interrupted unexpectedly"}
            self.check("cleanup", self.cleanup)
            self.report["finished"] = completed
            self.persist()
        print("Verdict: " + self.report["verdict"] + " (unrecorded release gates remain BLOCKED)")
        return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[self.report["verdict"]]


def load_report(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "report must be a private regular file owned by the current user")
    parent = path.parent.stat()
    require(parent.st_uid == os.geteuid() and not parent.st_mode & 0o077,
            "report directory must be private and owned by the current user")
    return json.loads(path.read_text(encoding="utf-8"))


def restore_harness(path):
    report = load_report(path)
    run_id = report["run_id"]
    require(bool(re.fullmatch(r"[a-f0-9]{12}", run_id)), "invalid run ID")
    for resource in report["resources"]["datasets"]:
        pool = safe_pool(resource["pool"])
        require(resource["name"] == pool + "/scheduler_qa_" + run_id, "invalid owned dataset path")
        require(isinstance(resource["remote"], bool), "invalid dataset side")
    for unit in report["resources"]["units"]:
        require(bool(re.fullmatch(
            r"houston_scheduler_(RsyncTask|CloudSyncTask|AutomatedSnapshotTask|CustomTask|ZfsReplicationTask)_Qa"
            + run_id + r"_[A-Za-z0-9_]+\.service", unit)), "invalid owned unit name")
    for resource in report["resources"]["cloud"]:
        cloud_target(resource["remote"] + ":" + resource["prefix"])
        require(bool(re.search(r"/scheduler_qa_" + run_id + r"_[0-9]+\Z", resource["prefix"])),
                "invalid owned cloud prefix")
    settings = report["settings"]
    if settings["remote_host"]:
        safe_host(settings["remote_host"])
        safe_user(settings["remote_user"])
    require(1 <= settings["ssh_port"] <= 65535 and settings["timeout"] >= 30, "invalid saved SSH/timeout")
    harness = Harness.__new__(Harness)
    harness.report = report
    harness.run_id = run_id
    harness.work = path.resolve().parent
    harness.report_path = path.resolve()
    harness.config = harness.work / "rclone.conf"
    harness.args = argparse.Namespace(**settings, keep_data=False)
    harness.env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(harness.work), "LANG": "C.UTF-8"}
    return harness


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    sub.required = True
    sub.add_parser("plan", help="read-only coverage and safety requirements")
    run = sub.add_parser("run", help="root-only live tests; creates/deletes only new QA resources")
    run.add_argument("--pool", required=True, type=safe_pool)
    run.add_argument("--confirm-disposable-data", action="store_true", required=True,
                     help="accept temporary datasets/transfers/task failures and possible alert/email delivery")
    run.add_argument("--remote-host", type=safe_host)
    run.add_argument("--replication-only", choices=CASES, help="run just one six-phase replication case")
    run.add_argument("--remote-pool", type=safe_pool)
    run.add_argument("--remote-user", default="root", type=safe_user)
    run.add_argument("--ssh-port", default=22, type=int)
    run.add_argument("--allow-plaintext", action="store_true", help="trusted-network Netcat/mBuffer opt-in")
    run.add_argument("--payload-mib", type=int, default=16)
    run.add_argument("--resume-mib", type=int, default=512)
    run.add_argument("--quota-gib", type=int, default=24, help="maximum space per QA root dataset")
    run.add_argument("--timeout", type=int, default=900, help="seconds per task/replication phase")
    run.add_argument("--frontend-path", type=Path)
    run.add_argument("--cloud", type=cloud_target, action="append", default=[])
    run.add_argument("--rclone-config", type=Path, help="dedicated throwaway test grants only; never production remotes")
    run.add_argument("--keep-data", action="store_true", help="retain data; cleanup gate stays BLOCKED")
    record = sub.add_parser("record", help="record operator evidence, not an automated verification")
    record.add_argument("report", type=Path)
    record.add_argument("--finding", choices=GATES, required=True)
    record.add_argument("--status", choices=("PASS", "FAIL", "BLOCKED"), required=True)
    record.add_argument("--evidence", type=Path, required=True)
    show = sub.add_parser("report", help="summarize checks and outstanding release gates")
    show.add_argument("report", type=Path)
    cleanup = sub.add_parser("cleanup", help="retry cleanup after interruption/--keep-data; verifies ownership")
    cleanup.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    if args.command == "cleanup":
        if os.geteuid() != 0:
            parser.error("cleanup requires root on the original test server")
        harness = restore_harness(args.report)
        harness.check("cleanup", harness.cleanup)
        return 0 if harness.report["checks"]["cleanup"]["status"] == "PASS" else 1
    if args.command == "plan":
        print("Live: serial/parallel rsync; local/provider rclone round trips; snapshots/custom tasks;")
        print("7 replication cases x 6 phases; Scheduler native-refresh migration; Drive/GCS/Dropbox forced refresh via task + direct rclone.")
        print("Real datasets/systemd/SSH/cloud are opt-in. No production config writes. Missing coverage = BLOCKED.")
        print("Long transfers, outages/rotation/rollback, browser workflows and package upgrades require real evidence.")
        for gate, requirement in GATES.items():
            print(gate + ": " + requirement)
        return 0
    if args.command in {"report", "record"}:
        report = load_report(args.report)
        if args.command == "record":
            require(args.evidence.is_file(), "evidence file does not exist")
            report["attestations"][args.finding] = {
                "status": args.status, "evidence": str(args.evidence.resolve()),
                "method": "operator-attested; runner does not validate evidence contents",
            }
            save_report(args.report, report)
        print("Verdict: " + verdict(report))
        for name, result in report["checks"].items():
            print("{}: {} {}".format(name, result["status"], result.get("detail", "")))
        for gate, requirement in GATES.items():
            print("{}: {} {}".format(gate, report["attestations"].get(gate, {}).get("status", "BLOCKED"), requirement))
        return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[verdict(report)]
    if os.geteuid() != 0:
        parser.error("run as root on the intended disposable-data test server")
    if bool(args.remote_host) != bool(args.remote_pool):
        parser.error("--remote-host and --remote-pool must be supplied together")
    if args.remote_host in {"localhost", "127.0.0.1", "::1"}:
        parser.error("remote host must be another machine, not this server")
    if not (1 <= args.ssh_port <= 65535 and 1 <= args.payload_mib <= 1024
            and 16 <= args.resume_mib <= 4096 and 8 <= args.quota_gib <= 128 and args.timeout >= 30):
        parser.error("invalid port/size/timeout bounds; see --help")
    os.umask(0o077)
    return Harness(args).run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("QA interrupted; inspect private report and retry its cleanup command.", file=sys.stderr)
        sys.exit(130)
    except (Failed, OSError, ValueError, configparser.Error) as error:
        # Do not echo provider exceptions, configuration values or token-bearing output.
        print("QA runner stopped: {}. Inspect private report/state.".format(type(error).__name__), file=sys.stderr)
        sys.exit(1)
