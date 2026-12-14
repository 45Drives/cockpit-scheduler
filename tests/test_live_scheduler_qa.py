import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from conftest import SCRIPTS_DIR


spec = importlib.util.spec_from_file_location("live_scheduler_qa", Path(__file__).with_name("live-scheduler-qa.py"))
qa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qa)

overnight_spec = importlib.util.spec_from_file_location(
    "overnight_cloud_qa", Path(__file__).with_name("overnight-cloud-qa.py"))
overnight = importlib.util.module_from_spec(overnight_spec)
overnight_spec.loader.exec_module(overnight)


@pytest.fixture
def runner(tmp_path, monkeypatch):
    work = tmp_path / "run"
    work.mkdir(mode=0o700)
    monkeypatch.setattr(qa.tempfile, "mkdtemp", lambda **kwargs: str(work))
    args = argparse.Namespace(pool="tank", remote_host=None, remote_pool=None, remote_user="root",
                              ssh_port=22, timeout=15, keep_data=False, cloud=[],
                              frontend_path=None, rclone_config=None)
    harness = qa.Harness(args)
    harness.data.mkdir()
    harness.source = harness.data / "source"
    qa.seed(harness.source, 0)
    harness.expected = qa.manifest(harness.source)
    return harness


@pytest.mark.parametrize("validator,value", [
    (qa.safe_pool, "tank/customer"),
    (qa.safe_pool, "-rf"),
    (qa.safe_host, "-oProxyCommand=anything"),
    (qa.safe_host, "host; touch file"),
    (qa.cloud_target, "remote:"),
    (qa.cloud_target, "remote:bucket/../customer"),
    (qa.cloud_target, "remote:/"),
    (qa.cloud_target, "remote:bucket\nother"),
])
def test_refuses_unsafe_resource_boundaries(validator, value):
    with pytest.raises(argparse.ArgumentTypeError):
        validator(value)


def test_missing_confirmation_never_constructs_runner(monkeypatch):
    monkeypatch.setattr(qa, "Harness", lambda *_: pytest.fail("mutating runner was constructed"))
    with pytest.raises(SystemExit) as result:
        qa.main(["run", "--pool", "tank"])
    assert result.value.code == 2
    assert qa.main(["plan"]) == 0


def test_matrix_skip_is_blocked_and_incomplete_output_is_failure():
    lines = ["[{}] push_local / {} - detail".format("SKIP" if p == "interrupt-resume" else "PASS", p)
             for p in qa.PHASES]
    assert qa.matrix_results("\n".join(lines), "push_local")["interrupt-resume"] == "BLOCKED"
    for incomplete in (lines[:-1], lines + lines[:1], [line.replace("push_local", "pull_ssh") for line in lines]):
        with pytest.raises(qa.Failed, match="matrix"):
            qa.matrix_results("\n".join(incomplete), "push_local")


def test_release_verdict_cannot_hide_missing_coverage_or_failed_automation(runner):
    report = runner.report
    report["finished"] = True
    report["checks"]["transfer"] = {"status": "PASS"}
    assert qa.verdict(report) == "INCOMPLETE"
    report["attestations"] = {gate: {"status": "PASS"} for gate in qa.GATES}
    report["checks"]["transfer"]["status"] = "BLOCKED"
    assert qa.verdict(report) == "INCOMPLETE"
    report["checks"]["transfer"]["status"] = "FAIL"
    assert qa.verdict(report) == "FAIL"
    report["checks"]["transfer"]["status"] = "PASS"
    assert qa.verdict(report) == "PASS"


def test_existing_dataset_is_not_adopted_or_registered_for_cleanup(runner, monkeypatch):
    calls = []

    def side(remote, argv, label, **kwargs):
        calls.append(argv)
        if argv[0] == "zpool":
            return 0, "ONLINE\n"
        assert argv[:2] == ["zfs", "create"]
        assert "-p" not in argv
        assert qa.OWNER_PROPERTY + "=" + runner.run_id in argv
        raise qa.Failed("dataset already exists")

    runner.args.quota_gib = 24
    monkeypatch.setattr(runner, "side", side)
    with pytest.raises(qa.Failed, match="already exists"):
        runner.provision()
    assert not runner.report["resources"]["datasets"]
    assert len(calls) == 2


def test_dataset_cleanup_requires_matching_owner(runner, monkeypatch):
    resource = {"remote": False, "pool": "tank", "name": runner.root}
    runner.report["resources"]["datasets"].append(resource)
    calls = []
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: (0, ""))

    def side(remote, argv, label, **kwargs):
        calls.append(argv)
        assert argv[:2] == ["zfs", "get"]
        return 0, "different-owner\n"

    monkeypatch.setattr(runner, "side", side)
    with pytest.raises(qa.Failed, match="cleanup failed"):
        runner.cleanup()
    assert len(calls) == 1
    assert not resource.get("cleaned")


def test_failed_unit_stop_prevents_dataset_destruction(runner, monkeypatch):
    unit = "houston_scheduler_CustomTask_" + runner.task_prefix + "_custom.service"
    runner.report["resources"]["units"].append(unit)
    runner.report["resources"]["datasets"].append({"remote": False, "pool": "tank", "name": runner.root})

    def command(argv, label, **kwargs):
        if argv[1] == "show":
            return 0, "loaded\n"
        if argv[1] == "stop":
            assert argv[2] == unit
            raise qa.Failed("could not stop owned unit")
        return 0, ""

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner, "side", lambda *a, **k: pytest.fail("must not destroy while unit may be running"))
    with pytest.raises(qa.Failed, match="unit cleanup failed"):
        runner.cleanup()


def test_cloud_cleanup_refuses_mismatched_marker(runner, monkeypatch):
    runner.report["resources"]["cloud"].append({"remote": "qa", "prefix": "bucket/" + runner.prefix})
    monkeypatch.setattr(runner, "command", lambda *a, **k: (0, ""))
    calls = []

    def rclone(arguments, label, **kwargs):
        calls.append(arguments)
        assert arguments[0] == "cat"
        return 0, "someone-else"

    monkeypatch.setattr(runner, "rclone", rclone)
    with pytest.raises(qa.Failed, match="cloud prefix retained"):
        runner.cleanup()
    assert len(calls) == 1


def test_config_copy_is_private_selective_and_does_not_change_original(runner):
    original = runner.work / "dedicated.conf"
    original.write_text("[test]\ntype = drive\ntoken = test-only-not-a-credential\n"
                        "[unrelated]\ntype = s3\n", encoding="utf-8")
    before = original.read_bytes()
    runner.args.rclone_config = original
    runner.args.cloud = ["test:qa-base"]
    runner.import_cloud()
    assert runner.read_config().sections() == ["test"]
    assert original.read_bytes() == before
    assert runner.config.stat().st_mode & 0o777 == 0o600


PROXY = "https://auth.example.invalid/oauth/token/drive"


@pytest.fixture
def oauth_remote(runner, monkeypatch):
    credentials = runner.work / "credentials.json"
    credentials.write_text(json.dumps({"drive": {"client_id": "test-client", "token_url": PROXY}}))
    monkeypatch.setattr(qa, "CREDENTIALS", credentials)
    credentials.chmod(0o644)
    monkeypatch.setattr(qa, "CREDENTIALS_OWNER", os.geteuid())

    def seed(**section):
        parser = qa.configparser.ConfigParser(interpolation=None)
        parser["test"] = dict(type="drive", token=json.dumps(
            {"refresh_token": "test-refresh", "expiry": "2000-01-01T00:00:00Z"}), **section)
        runner.write_config(parser)
        runner.report["resources"]["cloud"].append({"remote": "test", "prefix": "qa/" + runner.prefix})
    return seed


def rotate(runner, calls, label):
    current = runner.read_config()
    token = json.loads(current["test"]["token"])
    assert token["expiry"] == "2000-01-01T00:00:00Z"
    assert current["test"]["token_url"] == PROXY and "client_secret" not in current["test"]
    calls.append(label)
    token.update(refresh_token="rotated-" + str(len(calls)), access_token="test-access",
                 expiry="2099-01-01T00:00:00Z")
    current["test"]["token"] = json.dumps(token)
    runner.write_config(current)


def test_native_refresh_proves_scheduler_migration_task_and_restart(runner, monkeypatch, oauth_remote):
    oauth_remote(client_id="test-client", token_url=PROXY)
    calls = []
    monkeypatch.setattr(runner, "cloudsync", lambda *a: rotate(runner, calls, "task"))
    monkeypatch.setattr(runner, "rclone", lambda *a, **k: rotate(runner, calls, "rclone") or (0, ""))
    runner.oauth("drive")
    assert calls == ["task", "rclone"]
    assert json.loads(runner.read_config()["test"]["token"])["refresh_token"] == "rotated-2"
    saved = runner.report_path.read_text()
    assert "test-refresh" not in saved and "test-access" not in saved


@pytest.mark.parametrize("section, outcome", [
    ({"client_id": "test-client", "client_secret": "test-only"}, (qa.Failed, "did not migrate")),
    ({"client_id": "custom", "token_url": PROXY}, (qa.Failed, "custom-client")),
    ({"client_id": "custom", "client_secret": "mine"}, (qa.Blocked, "packaged client ID")),
])
def test_native_refresh_rejects_unmigrated_or_misrouted_remotes(runner, monkeypatch, oauth_remote, section, outcome):
    oauth_remote(**section)
    monkeypatch.setattr(runner, "cloudsync", lambda *a: pytest.fail("refresh attempted"))
    monkeypatch.setattr(runner, "rclone", lambda *a, **k: pytest.fail("refresh attempted"))
    with pytest.raises(outcome[0], match=outcome[1]):
        runner.oauth("drive")


def test_failed_command_does_not_echo_captured_credentials(runner):
    with pytest.raises(qa.Failed) as error:
        runner.command([sys.executable, "-c", "print('private-test-token'); raise SystemExit(3)"], "probe")
    assert "private-test-token" not in str(error.value)
    assert "exited 3" in str(error.value)


def test_timeout_reaps_only_launched_process_group(runner, monkeypatch):
    original = subprocess.Popen
    children = []

    def launch(*args, **kwargs):
        process = original(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(qa.subprocess, "Popen", launch)
    with pytest.raises(qa.Failed, match="timed out"):
        runner.command([sys.executable, "-c", "import time; time.sleep(30)"], "probe", timeout=0.1)
    assert len(children) == 1 and children[0].poll() is not None


@pytest.mark.parametrize("suite,tool", [("rsync", "rsync"), ("cloud_local", "rclone")])
def test_real_local_transfers_without_systemd_or_zfs(runner, monkeypatch, suite, tool):
    if not shutil.which(tool):
        pytest.skip("real local transfer binary unavailable: " + tool)

    def direct_task(template, suffix, script, values, arguments=()):
        # Execute the product main, not its systemd retry/last-run wrapper.
        # This self-test never writes units, /run locks, datasets, or cloud objects.
        code = ("import importlib.util,sys; from pathlib import Path; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); "
                "s=importlib.util.spec_from_file_location('probe',sys.argv[1]); "
                "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); m.main()")
        env = dict(runner.env, **{k: str(v) for k, v in values.items()})
        runner.command([sys.executable, "-c", code, str(SCRIPTS_DIR / script)],
                       "local real-binary self-test", env=env)

    monkeypatch.setattr(runner, "task", direct_task)
    getattr(runner, suite)()


def test_restore_refuses_tampered_resource_path_before_cleanup(runner):
    runner.report["resources"]["datasets"].append({"remote": False, "pool": "tank", "name": "tank/customer"})
    runner.persist()
    with pytest.raises(qa.Failed, match="invalid owned dataset"):
        qa.restore_harness(runner.report_path)


def test_restore_accepts_per_target_cloud_prefix_and_refuses_foreign_one(runner):
    owned = {"remote": "qa", "prefix": "base/" + runner.prefix + "_0"}
    runner.report["resources"]["cloud"].append(owned)
    runner.report["settings"]["timeout"] = 900
    runner.persist()
    assert qa.restore_harness(runner.report_path).report["resources"]["cloud"] == [owned]
    owned["prefix"] = "base/customer"
    runner.persist()
    with pytest.raises(qa.Failed, match="invalid owned cloud prefix"):
        qa.restore_harness(runner.report_path)


@pytest.mark.parametrize("probe_status", [0, 2])
def test_replication_port_cleanup_never_kills_unrelated_processes(probe_status):
    script = Path(__file__).with_name("replication-matrix.sh").read_text()
    start = script.index("free_data_port()")
    end = script.index("\nseed_data()", start)
    function = script[start:end]
    # Execute only this function with stubbed commands, never the live matrix main.
    code = """
systemctl() { [[ "$*" == "stop qa-owned.service" ]]; }
unit_for() { echo qa-owned.service; }
case_method() { echo netcat; }
case_data_port() { echo 9999; }
case_src_side() { echo local; }
case_dst_side() { echo remote; }
port_busy() { return PROBE_STATUS; }
sleep() { :; }
info() { :; }
pkill() { exit 77; }
fuser() { exit 78; }
""" .replace("PROBE_STATUS", str(probe_status))
    result = subprocess.run(["bash", "-c", code + function + "\nfree_data_port push_netcat"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    assert result.returncode == 1


@pytest.mark.parametrize("probe, expected", [
    ("zfs zfs recv -s pool/qa/dst", 1),
    ("zfs /usr/sbin/zfs receive -s -F pool/qa/dst", 1),
    ("zfs zfs recv -s pool/qa/dst_other", 0),
    ("zfs zfs send pool/qa/dst", 0),
    ("probe-error", 2),
])
def test_interrupt_waits_for_exact_remote_receiver(probe, expected):
    script = Path(__file__).with_name("replication-matrix.sh").read_text()
    helpers = script[script.index("resume_token()"):script.index("recv_bytes()")]
    code = helpers + """
ps() {
  [[ $PROBE != probe-error ]] || return 1
  printf '%s\\n' "$PROBE"
}
export -f ps
on_side() { [[ $1 == remote ]] && bash -c "$2"; }
receiver_stopped remote pool/qa/dst
"""
    result = subprocess.run(["bash", "-c", code], env=dict(os.environ, PROBE=probe), timeout=5)
    assert result.returncode == expected


def test_native_refresh_blocks_without_secret_free_packaged_client_file(runner, monkeypatch, oauth_remote):
    oauth_remote(client_id="test-client", token_url=PROXY)
    monkeypatch.setattr(qa, "CREDENTIALS", runner.work / "absent.json")
    with pytest.raises(qa.Blocked, match="install the packaged OAuth client file"):
        runner.oauth("drive")


def test_parse_expiry_accepts_rclone_nanoseconds():
    parsed = qa.parse_expiry("2026-12-02T09:25:31.123456789-04:00")
    assert parsed.microsecond == 123456 and parsed.utcoffset() is not None


@pytest.mark.parametrize("base", ["", "/", "bucket/../other", "bucket//other", "bucket\nother"])
def test_overnight_cloud_rejects_unsafe_target(base):
    with pytest.raises(overnight.Failure):
        overnight.validate_target("testremote", base)


def test_overnight_cloud_does_not_claim_refresh_from_an_unchanged_token():
    started = overnight.expiry("2026-12-03T13:55:59-05:00")
    original = overnight.expiry("2026-12-03T14:55:05.397772087-05:00")
    finished = overnight.expiry("2026-12-03T15:20:00-05:00")
    checks = overnight.expiry_checks(started, finished, original, original)
    assert checks == {"transfer-spanned-natural-expiry": "PASS",
                      "transfer-refreshed-token": "INCOMPLETE"}
    renewed = overnight.expiry("2026-12-03T16:00:00-05:00")
    assert set(overnight.expiry_checks(started, finished, original, renewed).values()) == {"PASS"}
    assert overnight.expiry_checks(started, started, original, renewed)[
        "transfer-spanned-natural-expiry"] == "FAIL"


def test_overnight_cloud_refuses_purge_on_wrong_marker(tmp_path, monkeypatch):
    harness = overnight.OvernightQA.__new__(overnight.OvernightQA)
    harness.work = tmp_path
    harness.verifier = tmp_path / "verifier.conf"
    harness.target = "testremote:bucket/scheduler_qa_owned"
    harness.owner = "owned"
    monkeypatch.setattr(overnight.subprocess, "check_output", lambda *a, **k: b"not-owned")
    monkeypatch.setattr(harness, "rclone", lambda *a, **k: pytest.fail("unsafe purge"))
    with pytest.raises(overnight.Failure, match="ownership mismatch"):
        harness.cleanup()


def test_overnight_cloud_manifest_rejects_symlinks(tmp_path):
    (tmp_path / "payload.bin").write_bytes(b"fixture")
    (tmp_path / "link").symlink_to(tmp_path / "payload.bin")
    with pytest.raises(overnight.Failure, match="symlink"):
        overnight.file_hashes(tmp_path)
