import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SYS_SCRIPTS = REPO_ROOT / "system_files" / "opt" / "45drives" / "houston" / "scheduler" / "scripts"
if not SYS_SCRIPTS.is_dir():
    # Installed appliance layout: tests/ sits beside scripts/ under /opt/45drives/houston/scheduler.
    SYS_SCRIPTS = REPO_ROOT / "scripts"
FE_SCRIPTS = REPO_ROOT / "scheduler" / "src" / "scripts"
if not FE_SCRIPTS.is_dir():
    FE_SCRIPTS = Path(__file__).resolve().parent / "frontend-scripts"
HAS_FE_SCRIPTS = FE_SCRIPTS.is_dir()

requires_source_checkout = pytest.mark.skipif(
    not HAS_FE_SCRIPTS,
    reason="frontend helper sources unavailable; deploy the test bundle with make install-remote",
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Alert 2: task-file-creation.py, legacy-task-file-creation.py, legacy-set-env-flag.py
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("script_path", [
    SYS_SCRIPTS / "task-file-creation.py",
    pytest.param(
        FE_SCRIPTS / "legacy-task-file-creation.py",
        marks=requires_source_checkout,
    ),
])
def test_task_file_creation_rejects_traversal_and_newlines(script_path, tmp_path):
    mod = _load_module(f"tfc_{script_path.stem}", script_path)

    with pytest.raises(ValueError):
        mod._validate_full_unit_name("houston_scheduler_../evil")
    with pytest.raises(ValueError):
        mod._validate_full_unit_name("not_houston_unit")
    with pytest.raises(ValueError):
        mod._validate_task_instance_name("foo/../../etc/cron.d/pwn")
    with pytest.raises(ValueError):
        mod._validate_task_instance_name("bad\nExecStartPre=/bin/id")

    with pytest.raises(ValueError):
        mod.interval_to_on_calendar({
            "year": {"value": "*\nExecStartPre=/bin/id"},
            "month": {"value": "*"},
            "day": {"value": "*"},
            "hour": {"value": "0"},
            "minute": {"value": "0"},
        })
    with pytest.raises(ValueError):
        mod.interval_to_on_calendar({
            "dayOfWeek": ["Mon\nUser=nobody"],
            "year": {"value": "*"},
            "month": {"value": "*"},
            "day": {"value": "*"},
            "hour": {"value": "0"},
            "minute": {"value": "0"},
        })

    # Legitimate calendar still works
    assert mod.interval_to_on_calendar({
        "dayOfWeek": ["Mon", "Fri"],
        "year": {"value": "*"},
        "month": {"value": "*"},
        "day": {"value": "*/2"},
        "hour": {"value": "03"},
        "minute": {"value": "15"},
    }) == "OnCalendar=Mon,Fri *-*-1/2 03:15:0"

    # Single quotes in ExecStart are safely escaped and newlines rejected
    escaped = mod._escape_sh_single_quoted("python3 -u '/opt/a'b.py'")
    assert "''" not in escaped or "'\"'\"'" in escaped
    with pytest.raises(ValueError):
        mod._escape_sh_single_quoted("echo ok\nExecStartPre=/bin/id")


@requires_source_checkout
def test_legacy_set_env_flag_rejects_invalid_unit_key_and_value():
    mod = _load_module("legacy_set_env_flag", FE_SCRIPTS / "legacy-set-env-flag.py")

    with pytest.raises(SystemExit):
        mod.set_env_flag("../etc/passwd", "KEY", "val")
    with pytest.raises(SystemExit):
        mod.set_env_flag("sshd", "KEY", "val")
    with pytest.raises(SystemExit):
        mod.set_env_flag("houston_scheduler_ScrubTask_ok", "BAD KEY", "val")
    with pytest.raises(SystemExit):
        mod.set_env_flag("houston_scheduler_ScrubTask_ok", "GOOD_KEY", "ok\nLD_PRELOAD=/tmp/x.so")


# ---------------------------------------------------------------------------
# Alert 4 & 9: SSH helpers, option injection, remote quoting, host key check
# ---------------------------------------------------------------------------

@requires_source_checkout
def test_get_zfs_data_blocks_ssh_option_injection_and_quotes_pool(monkeypatch):
    mod = _load_module("get_zfs_data", FE_SCRIPTS / "get-zfs-data.py")

    res = mod.get_remote_zfs_pools("-oProxyCommand=id", "22", "root")
    assert res["success"] is False

    res2 = mod.get_remote_zfs_datasets("tank; id", "10.0.0.1", "22", "root")
    assert res2["success"] is False

    seen = []
    monkeypatch.setattr(mod.subprocess, "check_output", lambda cmd, **k: seen.append(cmd) or "tank/ds\n")
    ok = mod.get_remote_zfs_datasets("tank/ds", "10.0.0.1", "2222", "backup")
    assert ok["success"] is True
    assert "--" in seen[0]
    assert seen[0][seen[0].index("--") + 1] == "backup@10.0.0.1"
    assert seen[0][-1] == "zfs list -H -o name -r tank/ds"


@requires_source_checkout
def test_ssh_helper_uses_accept_new_and_blocks_option_injection(monkeypatch):
    mod = _load_module("test_ssh_mod", FE_SCRIPTS / "test-ssh.py")

    assert mod.test_passwordless_ssh("-oProxyCommand=id") is False

    seen = []

    class FakeProc:
        returncode = 0

        def communicate(self, timeout=None):
            return b"Success\n", b""

    monkeypatch.setattr(mod.subprocess, "Popen", lambda cmd, **k: seen.append(cmd) or FakeProc())
    assert mod.test_passwordless_ssh("root@10.0.0.5") is True
    assert "StrictHostKeyChecking=accept-new" in seen[0]
    assert "StrictHostKeyChecking=no" not in seen[0]
    assert "--" in seen[0]


@requires_source_checkout
def test_ensure_passwordless_ssh_quotes_pubkey_safely():
    mod = _load_module("ensure_ssh_mod", FE_SCRIPTS / "ensure_passwordless_ssh.py")
    cmd = mod._remote_cmd('ssh-ed25519 AAAAC3Nza $(touch /tmp/pwn) `id`')
    # Single-quoted via shlex.quote so $(...) and backticks cannot expand in remote shell
    assert "'ssh-ed25519 AAAAC3Nza $(touch /tmp/pwn) `id`'" in cmd
    assert '"ssh-ed25519' not in cmd


def test_replication_ssh_and_netcat_reject_option_and_port_injection():
    from replication import ssh
    from replication.transfers import netcat

    with pytest.raises(ValueError):
        ssh.ssh_base_args("root", "-oProxyCommand=id", "22")
    with pytest.raises(ValueError):
        ssh.ssh_base_args("-oProxyCommand=id", "10.0.0.1", "22")
    with pytest.raises(ValueError):
        ssh.ssh_base_args("root", "10.0.0.1", "notaport")

    args = ssh.ssh_base_args("root", "10.0.0.1", "22")
    assert "--" in args
    assert args[-1] == "root@10.0.0.1"

    with pytest.raises(ValueError):
        netcat._wait_for_port_remote("root", "10.0.0.1", "31337'; id #")


# ---------------------------------------------------------------------------
# Alert 5: netcat/mbuffer peer scoping & bind address support
# ---------------------------------------------------------------------------

def test_netcat_allow_ssh_peer_and_mbuffer_bind_address(monkeypatch):
    from replication.transfers import netcat

    monkeypatch.setattr(netcat, "_detect_nc", lambda *a, **k: ("ncat", ["--send-only"]))
    cmd = netcat.build_nc_listen_cmd("31337", allow_ssh_peer=True)
    assert '--allow "${SSH_CONNECTION%% *}"' in cmd

    assert netcat.mbuffer_listen_target("31337", None) == "31337"
    assert netcat.mbuffer_listen_target("31337", "10.10.0.2") == "10.10.0.2:31337"
    with pytest.raises(ValueError):
        netcat.mbuffer_listen_target("31337;id", None)


# ---------------------------------------------------------------------------
# Alert 6 & 10: rclone.conf stdin, atomic 0600 permissions, INI injection
# ---------------------------------------------------------------------------

@requires_source_checkout
@pytest.mark.parametrize("helper", ["create", "update", "delete"])
def test_rclone_ensure_parent_preserves_existing_dirs(helper, tmp_path):
    mod = _load_module(f"rclone_{helper}_mod", FE_SCRIPTS / f"{helper}-rclone-remote.py")

    shared = tmp_path / "etc"
    shared.mkdir()
    shared.chmod(0o755)
    mod._ensure_parent(str(shared / "rclone.conf"), None, None)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755

    mod._ensure_parent(str(shared / "a" / "b" / "rclone.conf"), None, None)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE((shared / "a").stat().st_mode) == 0o700
    assert stat.S_IMODE((shared / "a" / "b").stat().st_mode) == 0o700


@requires_source_checkout
def test_rclone_remote_writers_stdin_permissions_and_ini_injection(tmp_path):
    conf_dir = tmp_path / "rclone"
    conf_path = conf_dir / "rclone.conf"

    # Valid creation via --data-stdin (secrets not on argv)
    payload = json.dumps({
        "name": "my_s3",
        "type": "s3",
        "authParams": {"provider": "AWS", "secret_access_key": "supersecret"},
    })
    proc = subprocess.run(
        [sys.executable, str(FE_SCRIPTS / "create-rclone-remote.py"), "--data-stdin", "--config", str(conf_path)],
        input=payload,
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert stat.S_IMODE(conf_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(conf_dir.stat().st_mode) == 0o700

    # INI section injection via remote name is rejected
    bad_name = json.dumps({
        "name": "ok]\n[injected",
        "type": "s3",
        "authParams": {"provider": "AWS"},
    })
    proc_bad = subprocess.run(
        [sys.executable, str(FE_SCRIPTS / "create-rclone-remote.py"), "--data-stdin", "--config", str(conf_path)],
        input=bad_name,
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc_bad.returncode != 0

    # INI option newline injection via value is rejected on update
    bad_val = json.dumps({
        "name": "my_s3",
        "type": "s3",
        "authParams": {"provider": "AWS\n[pwn]\ntype = local"},
    })
    proc_bad_upd = subprocess.run(
        [sys.executable, str(FE_SCRIPTS / "update-rclone-remote.py"), "--old_name", "my_s3", "--data-stdin", "--config", str(conf_path)],
        input=bad_val,
        universal_newlines=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc_bad_upd.returncode != 0


# ---------------------------------------------------------------------------
# Alert 7: rsync and rclone custom argument restrictions
# ---------------------------------------------------------------------------

def test_rsync_custom_args_block_dangerous_flags():
    mod = _load_module("rsync_script_mod", SYS_SCRIPTS / "rsync-script.py")

    assert mod.validate_custom_rsync_args(["--partial", "--max-size=100M", "-z"]) == [
        "--partial", "--max-size=100M", "-z"
    ]
    for ok in (
        ["-f", "- *.cache"],
        ["-avf- *.temp"],
        ["--exclude", "-e"],
        ["--filter", "- .Trash-*"],
        ["-T", "/tmp/-e"],
        ["--", "-e"],
    ):
        assert mod.validate_custom_rsync_args(ok) == ok
    for bad in (
        ["-e", "sh -c id"],
        ["-avze", "sh"],
        ["-f", "- x", "-e", "sh"],
        ["--exclude=-x", "-e", "sh"],
        ["--rsh=sh"],
        ["--rsync-path=id"],
        ["--log-file=/etc/cron.d/pwn"],
        ["--config=/tmp/evil.conf"],
    ):
        with pytest.raises(ValueError):
            mod.validate_custom_rsync_args(bad)


def test_cloudsync_custom_args_and_token_redaction():
    mod = _load_module("cloudsync_script_mod", SYS_SCRIPTS / "cloudsync-script.py")

    assert mod.validate_custom_rclone_args(["--fast-list", "--transfers=8"]) == [
        "--fast-list", "--transfers=8"
    ]
    for bad in (
        ["--password-command=id"],
        ["--config=/tmp/evil.conf"],
        ["--log-file=/etc/cron.d/pwn"],
        ["--rc"],
        ["--rc-no-auth"],
        ["--dump-headers"],
        ["--sftp-ssh=sh"],
    ):
        with pytest.raises(ValueError):
            mod.validate_custom_rclone_args(bad)

    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("gdrive")
    cfg.set("gdrive", "type", "drive")
    cfg.set("gdrive", "token", "NOT_JSON_SECRET_TOKEN_VALUE")
    with pytest.raises(ValueError) as exc:
        mod.get_remote_details(cfg, "gdrive")
    assert "NOT_JSON_SECRET_TOKEN_VALUE" not in str(exc.value)


# ---------------------------------------------------------------------------
# Alert 8: replication debug logging O_NOFOLLOW & 0600 permissions
# ---------------------------------------------------------------------------

def test_replication_debug_log_refuses_symlink_and_uses_0600(tmp_path, monkeypatch):
    from replication import logging_utils

    real_log = tmp_path / "zfs_rep_debug_test.log"
    monkeypatch.setattr(logging_utils, "DEBUG_LOG", str(real_log))
    monkeypatch.setattr(logging_utils, "DEBUG_ENABLED", True)
    monkeypatch.setattr(logging_utils, "_DEBUG_WRITE_FAILED", False)

    logging_utils.dbg("hello secure log")
    assert real_log.exists()
    assert stat.S_IMODE(real_log.stat().st_mode) == 0o600

    real_log.chmod(0o644)
    logging_utils.dbg("tighten existing log")
    assert stat.S_IMODE(real_log.stat().st_mode) == 0o600

    other_user_log = tmp_path / "other-user.log"
    other_user_log.write_text("existing")
    other_user_log.chmod(0o644)
    monkeypatch.setattr(logging_utils, "DEBUG_LOG", str(other_user_log))
    monkeypatch.setattr(
        logging_utils.os,
        "geteuid",
        lambda: other_user_log.stat().st_uid + 1,
    )
    logging_utils.dbg("do not change another user's log")
    assert stat.S_IMODE(other_user_log.stat().st_mode) == 0o644

    victim = tmp_path / "victim.txt"
    victim.write_text("original")
    symlink_log = tmp_path / "symlink.log"
    symlink_log.symlink_to(victim)

    monkeypatch.setattr(logging_utils, "DEBUG_LOG", str(symlink_log))
    monkeypatch.setattr(logging_utils, "_DEBUG_WRITE_FAILED", False)
    logging_utils.dbg("should not follow symlink")
    assert victim.read_text() == "original"
