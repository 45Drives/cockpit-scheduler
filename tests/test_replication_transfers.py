import subprocess
import sys
import threading

import pytest

from conftest import FakeProcess, RecordingNotifier
from replication.transfers import common, pull, push, resume

_REAL_POPEN = subprocess.Popen


def test_local_push_constructs_force_receive_and_completes(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd[:2] == ["zfs", "recv"]))

    recorder = RecordingNotifier()
    monkeypatch.setattr(push.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(push, "estimate_send_size", lambda cmd: 100)
    monkeypatch.setattr(push, "stream_with_progress_stall", lambda *args, **kwargs: (100, False))
    monkeypatch.setattr(push, "_wait_with_finalize_heartbeat", lambda *args, **kwargs: 0)
    monkeypatch.setattr(push, "_communicate_with_finalize_heartbeat", lambda *args, **kwargs: (b"", b""))
    monkeypatch.setattr(push, "notifier", recorder)
    push.send_snapshot_push("tank/source@s1", "backup/target", transferMethod="local", forceOverwrite=True)
    assert commands[0] == ["zfs", "send", "tank/source@s1"]
    assert commands[1] == ["zfs", "recv", "-s", "-F", "backup/target"]
    assert recorder.messages[-1] == "STATUS=Local receive completed."


def test_ssh_pull_standard_pipeline_constructs_both_ends(monkeypatch):
    local_commands = []
    remote_commands = []

    def fake_popen(cmd, **kwargs):
        local_commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "mbuffer"))

    def fake_ssh(*args, **kwargs):
        remote_commands.append(args[3])
        return FakeProcess(args[3], with_stdin=False)

    recorder = RecordingNotifier()
    monkeypatch.setattr(pull.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pull, "ssh_popen_args", fake_ssh)
    monkeypatch.setattr(pull, "estimate_send_size_remote", lambda *args: 100)
    monkeypatch.setattr(pull, "stream_with_progress_stall", lambda *args, **kwargs: (100, False))
    monkeypatch.setattr(pull, "DIRECT_PIPE_ENABLED", False)
    monkeypatch.setattr(pull, "notifier", recorder)
    pull.send_snapshot_pull(
        "tank/source@s2", "backup/target", remoteBaseSnapName="tank/source@s1",
        remoteHost="host", remoteSshPort="2222", remoteUser="root", forceOverwrite=True,
    )
    assert remote_commands == [["zfs", "send", "-i", "tank/source@s1", "tank/source@s2"]]
    assert ["zfs", "recv", "-s", "-F", "backup/target"] in local_commands
    assert recorder.messages[-1] == "STATUS=Pull receive completed."


def test_local_resume_push_uses_token_and_force_receive(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd[:2] == ["zfs", "recv"]))

    recorder = RecordingNotifier()
    monkeypatch.setattr(resume.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(resume, "estimate_send_size", lambda cmd: 2048)
    monkeypatch.setattr(resume, "stream_with_progress_stall", lambda *args, **kwargs: (2048, False))
    monkeypatch.setattr(resume, "notifier", recorder)
    ok, error = resume.resume_receive_push("1-token", "backup/target", transferMethod="local", forceOverwrite=True)
    assert (ok, error) == (True, "")
    assert commands == [
        ["zfs", "send", "-t", "1-token"],
        ["zfs", "recv", "-s", "-F", "backup/target"],
    ]
    assert recorder.messages[-1] == "STATUS=Local resume receive completed."


def test_ssh_resume_pull_uses_remote_token_stream(monkeypatch):
    local_commands = []
    remote_commands = []

    def fake_popen(cmd, **kwargs):
        local_commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "mbuffer"))

    def fake_ssh(*args, **kwargs):
        remote_commands.append(args[3])
        return FakeProcess(args[3], with_stdin=False)

    recorder = RecordingNotifier()
    monkeypatch.setattr(resume.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(resume, "ssh_popen_args", fake_ssh)
    monkeypatch.setattr(resume, "estimate_send_size_remote", lambda *args: 2048)
    monkeypatch.setattr(resume, "stream_with_progress_stall", lambda *args, **kwargs: (2048, False))
    monkeypatch.setattr(resume, "notifier", recorder)
    ok, error = resume.resume_receive_pull(
        "1-token", "backup/target", remoteHost="host", remoteSshPort="2222", remoteUser="root", forceOverwrite=True
    )
    assert (ok, error) == (True, "")
    assert remote_commands == [["zfs", "send", "-t", "1-token"]]
    assert ["zfs", "recv", "-s", "-F", "backup/target"] in local_commands
    assert recorder.messages[-1] == "STATUS=Pull resume receive completed."


# Stream must exceed the 64 KiB pipe buffer, or mbuffer finishes writing before recv is gone.
_STUB_SENDER = "import sys; sys.stdout.buffer.write(b'x' * (2 * 1024 * 1024))"
_STUB_MBUFFER_BUFFERED = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush()"
# Real mbuffer streams, so it dies on SIGPIPE mid-transfer and the copy loop sees a broken pipe.
_STUB_MBUFFER_STREAMING = "import sys, shutil; shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer, 65536)"
_STUB_RECV_REJECTS = (
    "import sys; sys.stderr.write('cannot receive resume stream: injected rejection\\n'); sys.exit(1)"
)


@pytest.mark.parametrize("method", ["netcat", "mbuffer"])
@pytest.mark.parametrize("failure", ["recv", "allocation"])
def test_remote_resume_preserves_real_failure_on_broken_pipe(monkeypatch, method, failure):
    spawned = []
    detail = "cannot receive resume stream: injected out of space"
    allocation = "mbuffer: fatal: Could not allocate enough memory"

    def stub_popen(cmd, **kwargs):
        if cmd[0] == "ssh":
            script = "import sys; sys.stderr.write(%r); sys.exit(1)" % (detail + "\n")
        elif cmd[:2] == ["zfs", "send"]:
            script = _STUB_SENDER
        elif cmd[0] == "mbuffer":
            script = (
                "import sys; sys.stderr.write(%r); sys.exit(1)" % (allocation + "\n")
                if failure == "allocation" else (
                    "import sys; sys.stderr.write('injected network pipe broken\\n'); sys.exit(1)"
                    if method == "mbuffer" else _STUB_MBUFFER_STREAMING
                )
            )
        else:
            script = "import sys; sys.exit(1)"
        p = _REAL_POPEN([sys.executable, "-c", script], **kwargs)
        spawned.append(p)
        return p

    monkeypatch.setattr(resume.subprocess, "Popen", stub_popen)
    monkeypatch.setattr(resume, "remote_has_command", lambda *args: True)
    monkeypatch.setattr(resume, "_wait_for_port_remote", lambda *args, **kwargs: True)
    monkeypatch.setattr(resume, "build_nc_listen_cmd", lambda *args, **kwargs: "nc -l 31337")
    monkeypatch.setattr(resume, "_build_nc_connect_cmd", lambda *args, **kwargs: ["nc", "host", "31337"])
    monkeypatch.setattr(resume, "estimate_send_size", lambda *args: None)
    monkeypatch.setattr(resume, "notifier", RecordingNotifier())
    result = {}
    worker = threading.Thread(
        target=lambda: result.update(value=resume.resume_receive_push(
            "token", "backup/target", recvHost="host", recvHostUser="root", transferMethod=method,
            recvDataPort="31337", stall_timeout=5,
        )), daemon=True,
    )
    worker.start()
    worker.join(15)
    try:
        assert not worker.is_alive(), "remote failure path hung"
        ok, error = result["value"]
        assert not ok
        assert detail in error
        if failure == "allocation":
            assert allocation in error
    finally:
        for p in spawned:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)


def test_commit_pv_progress_joins_monitor_before_adding_bytes(monkeypatch):
    calls = []

    class Monitor:
        def join(self):
            calls.append("joined")

    monkeypatch.setattr(resume, "add_transferred_bytes", lambda count: calls.append(count))

    resume._commit_pv_progress(Monitor(), [1234])

    assert calls == ["joined", 1234]


@pytest.mark.parametrize("mbuffer_stub", [_STUB_MBUFFER_BUFFERED, _STUB_MBUFFER_STREAMING], ids=["buffered", "streaming"])
def test_ssh_resume_pull_returns_recv_error_instead_of_hanging(monkeypatch, mbuffer_stub):
    """zfs recv rejecting a resumed stream used to leave the run stuck at 100% forever."""
    spawned = []

    def stub_popen(cmd, **kwargs):
        if cmd and cmd[0] == "mbuffer":
            cmd = [sys.executable, "-c", mbuffer_stub]
        elif cmd[:2] == ["zfs", "recv"]:
            cmd = [sys.executable, "-c", _STUB_RECV_REJECTS]
        p = _REAL_POPEN(cmd, **kwargs)
        spawned.append(p)
        return p

    def stub_ssh(user, host, port, args, **kwargs):
        p = _REAL_POPEN([sys.executable, "-c", _STUB_SENDER], **kwargs)
        spawned.append(p)
        return p

    monkeypatch.setattr(resume.subprocess, "Popen", stub_popen)
    monkeypatch.setattr(resume, "ssh_popen_args", stub_ssh)
    monkeypatch.setattr(resume, "remote_has_command", lambda *args, **kwargs: False)
    monkeypatch.setattr(resume, "estimate_send_size_remote", lambda *args: None)
    monkeypatch.setattr(resume, "notifier", RecordingNotifier())

    result = {}

    def run():
        result["value"] = resume.resume_receive_pull(
            "1-token", "backup/target", remoteHost="host", remoteUser="root",
            forceOverwrite=True, stall_timeout=0,
        )

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=30)
    if worker.is_alive():
        for p in spawned:
            p.kill()
        worker.join(timeout=10)
        pytest.fail("resume_receive_pull deadlocked after zfs recv exited early")

    ok, error = result["value"]
    assert ok is False
    assert "injected rejection" in error


def test_mbuffer_push_constructs_listener_and_network_sender(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "mbuffer"))

    recorder = RecordingNotifier()
    monkeypatch.setattr(push.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(push, "estimate_send_size", lambda cmd: 1024)
    monkeypatch.setattr(push, "stream_with_progress_stall", lambda *args, **kwargs: (1024, False))
    monkeypatch.setattr(push, "_wait_with_finalize_heartbeat", lambda *args, **kwargs: 0)
    monkeypatch.setattr(push, "_wait_for_port_remote", lambda *args, **kwargs: True)
    monkeypatch.setattr(push, "ssh_run_args", lambda *args, **kwargs: type("R", (), {"returncode": 0, "stderr": "", "stdout": ""})())
    monkeypatch.setattr(push, "notifier", recorder)

    push.send_snapshot_push(
        "tank/source@s1",
        "backup/target",
        recvHost="192.0.2.10",
        recvSshPort="2222",
        recvHostUser="root",
        mBufferSize="1",
        mBufferUnit="G",
        transferMethod="mbuffer",
        recvDataPort="31337",
    )

    assert commands[0] == ["zfs", "send", "tank/source@s1"]
    assert commands[1][0] == "ssh"
    assert commands[2][:4] == ["mbuffer", "-s", "256k", "-m"]
    assert commands[2][-2:] == ["-O", "192.0.2.10:31337"]
    assert recorder.messages[-1] == "STATUS=mBuffer send/receive completed."


def test_mbuffer_resume_push_constructs_listener_and_network_sender(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "mbuffer"))

    recorder = RecordingNotifier()
    monkeypatch.setattr(resume.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(resume, "estimate_send_size", lambda cmd: 2048)
    monkeypatch.setattr(resume, "stream_with_progress_stall", lambda *args, **kwargs: (2048, False))
    monkeypatch.setattr(resume, "_wait_for_port_remote", lambda *args, **kwargs: True)
    monkeypatch.setattr(resume, "notifier", recorder)

    ok, error = resume.resume_receive_push(
        "1-token",
        "backup/target",
        recvHost="192.0.2.10",
        recvSshPort="2222",
        recvHostUser="root",
        transferMethod="mbuffer",
        recvDataPort="31337",
    )

    assert (ok, error) == (True, "")
    assert commands[0] == ["zfs", "send", "-t", "1-token"]
    assert commands[1][0] == "ssh"
    assert commands[2][:4] == ["mbuffer", "-s", "256k", "-m"]
    assert commands[2][-2:] == ["-O", "192.0.2.10:31337"]
    assert recorder.messages[-1] == "STATUS=mBuffer resume send/receive completed."


def test_mbuffer_pull_constructs_listener_and_remote_network_sender(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "zfs" and "recv" in cmd))

    recorder = RecordingNotifier()
    monkeypatch.setattr(pull.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pull, "estimate_send_size_remote", lambda *args: 1024)
    monkeypatch.setattr(pull, "stream_with_progress_stall", lambda *args, **kwargs: (1024, False))
    monkeypatch.setattr(pull, "_wait_with_finalize_heartbeat", lambda *args, **kwargs: 0)
    monkeypatch.setattr(pull, "_communicate_with_finalize_heartbeat", lambda *args, **kwargs: (b"", b""))
    monkeypatch.setattr(pull, "resolve_mbuffer_callback_target_for_remote", lambda *args, **kwargs: ("203.0.113.7", "203.0.113.7", "203.0.113.7:31337"))
    monkeypatch.setattr(pull, "preflight_remote_callback_connectivity", lambda *args, **kwargs: (True, "", True))
    monkeypatch.setattr(pull, "notifier", recorder)

    pull.send_snapshot_pull(
        "tank/source@s2",
        "backup/target",
        remoteBaseSnapName="tank/source@s1",
        remoteHost="192.0.2.20",
        remoteSshPort="2222",
        remoteUser="root",
        forceOverwrite=True,
        transferMethod="mbuffer",
        recvDataPort="31337",
    )

    assert commands[0][:4] == ["mbuffer", "-s", "256k", "-m"]
    assert commands[0][-2:] == ["-I", "31337"]
    assert commands[1] == ["zfs", "recv", "-s", "-F", "backup/target"]
    assert commands[2][0] == "ssh"
    assert recorder.messages[-1] == "STATUS=mBuffer pull receive completed."


def test_mbuffer_resume_pull_constructs_listener_and_remote_network_sender(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "zfs" and "recv" in cmd))

    recorder = RecordingNotifier()
    monkeypatch.setattr(resume.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(resume, "estimate_send_size_remote", lambda *args: 2048)
    monkeypatch.setattr(resume, "stream_with_progress_stall", lambda *args, **kwargs: (2048, False))
    monkeypatch.setattr(resume, "resolve_mbuffer_callback_target_for_remote", lambda *args, **kwargs: ("203.0.113.7", "203.0.113.7", "203.0.113.7:31337"))
    monkeypatch.setattr(resume, "preflight_remote_callback_connectivity", lambda *args, **kwargs: (True, "", True))
    monkeypatch.setattr(resume, "notifier", recorder)

    ok, error = resume.resume_receive_pull(
        "1-token",
        "backup/target",
        remoteHost="192.0.2.20",
        remoteSshPort="2222",
        remoteUser="root",
        forceOverwrite=True,
        transferMethod="mbuffer",
        recvDataPort="31337",
    )

    assert (ok, error) == (True, "")
    assert commands[0][:4] == ["mbuffer", "-s", "256k", "-m"]
    assert commands[0][-2:] == ["-I", "31337"]
    assert commands[1] == ["zfs", "recv", "-s", "-F", "backup/target"]
    assert commands[2][0] == "ssh"
    assert recorder.messages[-1] == "STATUS=mBuffer pull resume receive completed."


def test_mbuffer_pull_uses_explicit_callback_host_when_set(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "zfs" and "recv" in cmd))

    recorder = RecordingNotifier()
    monkeypatch.setattr(pull.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pull, "estimate_send_size_remote", lambda *args: 512)
    monkeypatch.setattr(pull, "stream_with_progress_stall", lambda *args, **kwargs: (512, False))
    monkeypatch.setattr(pull, "_wait_with_finalize_heartbeat", lambda *args, **kwargs: 0)
    monkeypatch.setattr(pull, "_communicate_with_finalize_heartbeat", lambda *args, **kwargs: (b"", b""))
    monkeypatch.setattr(pull, "resolve_mbuffer_callback_target_for_remote", lambda *args, **kwargs: ("10.0.0.15", "10.0.0.15", "10.0.0.15:31337"))
    monkeypatch.setattr(pull, "preflight_remote_callback_connectivity", lambda *args, **kwargs: (True, "", True))
    monkeypatch.setattr(pull, "notifier", recorder)

    pull.send_snapshot_pull(
        "tank/source@s2",
        "backup/target",
        remoteHost="192.0.2.20",
        remoteSshPort="2222",
        remoteUser="root",
        transferMethod="mbuffer",
        recvDataPort="31337",
        mbufferCallbackHost="10.0.0.15",
    )

    assert commands[2][0] == "ssh"
    remote_cmd = commands[2][-1]
    assert "-O 10.0.0.15:31337" in remote_cmd


def test_mbuffer_resume_pull_uses_explicit_callback_host_when_set(monkeypatch):
    commands = []

    def fake_popen(cmd, **kwargs):
        commands.append(cmd)
        return FakeProcess(cmd, with_stdin=(cmd and cmd[0] == "zfs" and "recv" in cmd))

    recorder = RecordingNotifier()
    monkeypatch.setattr(resume.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(resume, "estimate_send_size_remote", lambda *args: 1024)
    monkeypatch.setattr(resume, "stream_with_progress_stall", lambda *args, **kwargs: (1024, False))
    monkeypatch.setattr(resume, "resolve_mbuffer_callback_target_for_remote", lambda *args, **kwargs: ("10.0.0.15", "10.0.0.15", "10.0.0.15:31337"))
    monkeypatch.setattr(resume, "preflight_remote_callback_connectivity", lambda *args, **kwargs: (True, "", True))
    monkeypatch.setattr(resume, "notifier", recorder)

    ok, error = resume.resume_receive_pull(
        "1-token",
        "backup/target",
        remoteHost="192.0.2.20",
        remoteSshPort="2222",
        remoteUser="root",
        forceOverwrite=True,
        transferMethod="mbuffer",
        recvDataPort="31337",
        mbufferCallbackHost="10.0.0.15",
    )

    assert (ok, error) == (True, "")
    assert commands[2][0] == "ssh"
    remote_cmd = commands[2][-1]
    assert "-O 10.0.0.15:31337" in remote_cmd


def test_resume_push_rejects_unknown_transfer_method(monkeypatch):
    monkeypatch.setattr(resume.subprocess, "Popen", lambda cmd, **kwargs: FakeProcess(cmd, with_stdin=False))
    monkeypatch.setattr(resume, "estimate_send_size", lambda cmd: None)
    ok, error = resume.resume_receive_push("1-token", "backup/target", recvHost="host", transferMethod="carrier-pigeon")
    assert ok is False
    assert "only supported for local, ssh, netcat, or mbuffer" in error


def test_resolve_mbuffer_callback_target_auto_mode_uses_literal_and_port():
    expr, display, cli = common.resolve_mbuffer_callback_target("", "31337")
    assert expr == "${SSH_CLIENT%% *}"
    assert display == "<ssh-client-source-ip>"
    assert cli == "${SSH_CLIENT%% *}:31337"
