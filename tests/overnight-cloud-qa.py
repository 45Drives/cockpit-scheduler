#!/usr/bin/env python3
"""Unattended live cloud QA, Python 3.6+.

Run as root under systemd, using a dedicated test rclone config:
  systemd-run --unit=scheduler-cloud-qa --property=RuntimeMaxSec=12h -- \
    python3 overnight-cloud-qa.py --config /path/to/test.conf \
    --remote GOO1 --base disposable-bucket --confirm-disposable-data

Copies only the selected remote. Tests a simulated unreachable token endpoint,
recovery, natural-expiry Scheduler execution, and an independent SHA-256 download.
No shared auth service is stopped. PASS removes only the owned cloud prefix,
fixture files and private credential copies. FAIL/INCOMPLETE preserves private
evidence for inspection. The source config is never changed.
"""

import argparse
import configparser
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid


class Failure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def expiry(value):
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)", value)
    require(match is not None, "invalid OAuth expiry timestamp")
    zone = match.group(2)
    offset = timedelta()
    if zone != "Z":
        offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        if zone[0] == "-":
            offset = -offset
    return datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=timezone(offset))


def utcnow():
    return datetime.now(timezone.utc)


def validate_target(remote, base):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", remote) is not None,
            "invalid remote name")
    require(bool(base) and all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) is not None
        for part in base.split("/")), "provide a bucket or safe relative test base")


def file_hashes(root):
    result = {}
    require(root.is_dir() and not root.is_symlink(), "invalid fixture directory")
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), "symlink in QA fixture")
        if path.is_dir():
            continue
        require(path.is_file(), "nonregular file in QA fixture")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result[str(path.relative_to(root))] = digest.hexdigest()
    return result


def expiry_checks(started, finished, original, renewed):
    return {
        "transfer-spanned-natural-expiry":
            "PASS" if started < original < finished else "FAIL",
        "transfer-refreshed-token":
            "PASS" if renewed > original and renewed > finished else "INCOMPLETE",
    }


class OvernightQA:
    def __init__(self, args):
        self.args = args
        self.owner = uuid.uuid4().hex
        self.work = Path(tempfile.mkdtemp(prefix="scheduler-cloud-overnight-", dir="/var/tmp"))
        self.work.chmod(0o700)
        self.config = self.work / "rclone.conf"
        self.verifier = self.work / "verifier.conf"
        self.source = self.work / "source"
        self.download = self.work / "download"
        self.target = args.remote + ":" + args.base + "/scheduler_qa_" + self.owner
        self.unit = "houston_scheduler_CloudSyncTask_QaOvernight" + self.owner + ".service"
        self.report = {"status": "RUNNING", "checks": {}, "work": str(self.work),
                       "unit": self.unit, "target": self.target, "owner": self.owner}
        self.save()

    def save(self):
        path = self.work / "result.json"
        temporary = self.work / "result.json.tmp"
        with temporary.open("w") as stream:
            json.dump(self.report, stream, indent=2)
            stream.write("\n")
        temporary.chmod(0o600)
        temporary.replace(path)

    def check(self, name, status="PASS"):
        self.report["checks"][name] = status
        self.save()
        print(name + ": " + status, flush=True)

    def command(self, argv, label, timeout=120, allow_failure=False):
        with (self.work / "commands.log").open("ab") as log:
            process = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, timeout=timeout)
        if not allow_failure:
            require(process.returncode == 0,
                    label + " exited " + str(process.returncode) + "; inspect private commands.log")
        return process.returncode

    def rclone(self, config, arguments, label, **kwargs):
        return self.command(["rclone", "--config", str(config), "--retries=1",
                             "--low-level-retries=1", "--contimeout=5s", "--timeout=30s"]
                            + arguments, label, **kwargs)

    def read_config(self, path):
        parser = configparser.ConfigParser(interpolation=None)
        with path.open() as stream:
            parser.read_file(stream)
        return parser

    def write_config(self, path, parser):
        with path.open("w") as stream:
            parser.write(stream)
        path.chmod(0o600)

    def token_expiry(self, path):
        parser = self.read_config(path)
        return expiry(json.loads(parser[self.args.remote]["token"])["expiry"])

    def prepare(self):
        info = self.args.config.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                and stat.S_IMODE(info.st_mode) == 0o600,
                "source test config must be a root-owned regular file with mode 0600")
        source = self.read_config(self.args.config)
        require(source.has_section(self.args.remote), "test remote missing")
        remote = source[self.args.remote]
        require(remote.get("type") in ("google cloud storage", "drive", "dropbox"),
                "unsupported native OAuth test remote")
        require(remote.get("token_url", "").startswith("https://"),
                "test remote needs its native HTTPS token endpoint")
        parser = configparser.ConfigParser(interpolation=None)
        parser[self.args.remote] = dict(remote)
        self.write_config(self.config, parser)
        self.check("private-config-copy")

    def outage_recovery(self):
        parser = self.read_config(self.config)
        token = json.loads(parser[self.args.remote]["token"])
        token["expiry"] = "2000-01-01T00:00:00Z"
        parser[self.args.remote]["token"] = json.dumps(token)
        recovery = self.work / "recovery.conf"
        self.write_config(recovery, parser)
        parser[self.args.remote]["token_url"] = "https://127.0.0.1:1/token"
        outage = self.work / "outage.conf"
        self.write_config(outage, parser)
        arguments = ["lsf", self.args.remote + ":" + self.args.base, "--max-depth=1"]
        before = (self.work / "commands.log").stat().st_size if (
            self.work / "commands.log").exists() else 0
        code = self.rclone(outage, arguments, "isolated outage", allow_failure=True, timeout=60)
        with (self.work / "commands.log").open("rb") as stream:
            stream.seek(before)
            output = stream.read()
        require(code != 0 and b"127.0.0.1:1" in output,
                "outage did not fail at the isolated loopback token endpoint")
        self.check("simulated-endpoint-outage")
        self.rclone(recovery, arguments, "endpoint recovery")
        require(self.token_expiry(recovery) > utcnow() + timedelta(seconds=60),
                "recovery did not produce a future token expiry")
        shutil.copyfile(str(recovery), str(self.config))
        self.config.chmod(0o600)
        self.check("endpoint-recovery")

    def transfer(self):
        self.source.mkdir(mode=0o700)
        (self.source / ".scheduler-qa-owner").write_text(self.owner)
        with (self.source / "payload.bin").open("wb") as stream:
            for _ in range(self.args.payload_mib):
                stream.write(os.urandom(1024 * 1024))
        original = self.token_expiry(self.config)
        ttl = (original - utcnow()).total_seconds()
        require(60 < ttl <= 7200, "natural token lifetime must be between one minute and two hours")
        rate = max(1, int(self.args.payload_mib * 1024 / (ttl + 600)))
        started = utcnow()
        self.report.update({"started": started.isoformat(), "initial_expiry": original.isoformat(),
                            "bandwidth_kib_per_second": rate})
        self.save()
        environment = {
            "taskName": self.unit[len("houston_scheduler_CloudSyncTask_"):-8],
            "HOUSTON_SCHEDULER_UNIT": self.unit, "HOUSTON_SCHEDULER_MAX_ATTEMPTS": "1",
            "cloudSyncConfig_local_path": str(self.source),
            "cloudSyncConfig_target_path": self.target,
            "cloudSyncConfig_direction": "push", "cloudSyncConfig_type": "copy",
            "cloudSyncConfig_rclone_remote": self.args.remote,
            "cloudSyncConfig_rclone_config_path": str(self.config),
            "cloudSyncConfig_rcloneOptions_checksum_flag": "true",
            "cloudSyncConfig_rcloneOptions_transfers": "1",
            "cloudSyncConfig_rcloneOptions_bandwidth_limit_kbps": str(rate),
            "cloudSyncConfig_rcloneOptions_stats_interval": "30s",
            "CLOUDSYNC_DEBUG_LOG": str(self.work / "transfer.log"),
        }
        argv = ["systemd-run", "--quiet", "--wait", "--collect", "--unit=" + self.unit,
                "--service-type=notify", "--property=NotifyAccess=all",
                "--property=TimeoutStartSec=300", "--property=TimeoutStopSec=30",
                "--property=RuntimeMaxSec=" + str(self.args.timeout - 300)]
        argv += ["--setenv=" + key + "=" + value for key, value in environment.items()]
        argv += ["--", "/usr/bin/python3",
                 "/opt/45drives/houston/scheduler/scripts/cloudsync-script.py"]
        print("Transfer started; result: " + str(self.work / "result.json"), flush=True)
        try:
            self.command(argv, "Scheduler cloud transfer", timeout=self.args.timeout)
        finally:
            code = self.command(["systemctl", "stop", self.unit], "stop exact test unit",
                                allow_failure=True)
            if code:
                with (self.work / "commands.log").open("ab") as log:
                    state = subprocess.check_output(
                        ["systemctl", "show", self.unit, "-p", "ActiveState", "--value"],
                        stderr=log, timeout=30).decode().strip()
                require(state in ("inactive", "failed"),
                        "exact QA unit did not stop; inspect systemd")
        finished = utcnow()
        renewed = self.token_expiry(self.config)
        self.report.update({"finished": finished.isoformat(), "final_expiry": renewed.isoformat()})
        self.check("systemd-transfer")
        for name, status in expiry_checks(started, finished, original, renewed).items():
            self.check(name, status)

    def verify(self):
        # Independent download must not refresh the transfer config and falsify its renewal evidence.
        shutil.copyfile(str(self.config), str(self.verifier))
        self.verifier.chmod(0o600)
        self.rclone(self.verifier, ["copy", self.target, str(self.download)],
                    "independent download", timeout=900)
        expected = file_hashes(self.source)
        require(file_hashes(self.download) == expected, "download SHA-256 manifest differs")
        require((self.download / ".scheduler-qa-owner").read_text() == self.owner,
                "download ownership marker differs")
        self.report["sha256_manifest"] = expected
        self.check("independent-download-sha256")

    def cleanup(self):
        with (self.work / "commands.log").open("ab") as log:
            marker = subprocess.check_output(
                ["rclone", "--config", str(self.verifier), "--retries=1", "--low-level-retries=1",
                 "cat", self.target + "/.scheduler-qa-owner"],
                stderr=log, timeout=120).decode()
        require(marker == self.owner, "cloud ownership mismatch; refusing purge")
        self.rclone(self.verifier, ["purge", self.target], "purge exact owned prefix")
        for path in (self.config, self.verifier, self.work / "outage.conf", self.work / "recovery.conf"):
            path.unlink()
        for root in (self.source, self.download):
            for name in (".scheduler-qa-owner", "payload.bin"):
                (root / name).unlink()
            root.rmdir()
        self.check("owned-resource-cleanup")

    def run(self):
        print("Private result: " + str(self.work / "result.json"), flush=True)
        try:
            self.prepare()
            self.outage_recovery()
            self.transfer()
            self.verify()
            statuses = set(self.report["checks"].values())
            if statuses == {"PASS"}:
                self.cleanup()
                self.report["status"] = "PASS"
            else:
                self.report["status"] = "FAIL" if "FAIL" in statuses else "INCOMPLETE"
                self.report["retained_resources"] = "private configs, fixtures and owned cloud prefix"
        except (Failure, OSError, ValueError, configparser.Error,
                subprocess.SubprocessError) as error:
            self.report["status"] = "FAIL"
            self.report["error"] = str(error) if isinstance(error, Failure) else type(error).__name__
            self.report["retained_resources"] = "inspect private work directory and owned prefix"
            print("QA failed; inspect private result and logs.", flush=True)
        self.save()
        print("RESULT=" + self.report["status"], flush=True)
        return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[self.report["status"]]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--remote", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--confirm-disposable-data", action="store_true", required=True)
    parser.add_argument("--payload-mib", type=int, default=64)
    parser.add_argument("--timeout", type=int, default=36000)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error("run as root on the authorized test server")
    try:
        validate_target(args.remote, args.base)
        require(64 <= args.payload_mib <= 256 and 10800 <= args.timeout <= 36000,
                "payload must be 64-256 MiB and timeout 3-10 hours")
    except Failure as error:
        parser.error(str(error))
    os.umask(0o077)
    return OvernightQA(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
