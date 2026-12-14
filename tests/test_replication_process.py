import io
import os
import subprocess
import tempfile

import pytest

from conftest import RecordingNotifier
from replication import process


@pytest.mark.parametrize(
    "lines,expected_activity,expected_size",
    [
        ([b"0 B 0:00:01 [0 B/s] 0%"] * 4, 0.0, 0),
        ([b"140 TiB 0:00:01 [0 B/s] 100%"] * 4, 10.0, 140 * 1024**4),
        ([b"140 TiB [1.25 MiB/s] 100%"] * 4, 40.0, 140 * 1024**4),
        ([b"140 TiB [0.00 B/s] 100%"] * 4, 10.0, 140 * 1024**4),
        ([b"1 KiB [1 KiB/s] 10%", b"2 KiB [1 KiB/s] 20%"], 20.0, 2048),
        ([b"1 KiB [0 B/s] 10%", b"0 B [0 B/s] 0%"], 10.0, 0),
        ([b"unparseable status [0 B/s] 100%"] * 4, 0.0, -1),
    ],
)
@pytest.mark.parametrize("track_size", [False, True])
def test_pv_monitor_activity_requires_data_flow(
    monkeypatch, lines, expected_activity, expected_size, track_size
):
    clock = iter(10.0 * step for step in range(1, len(lines) + 1))
    monkeypatch.setattr(process.time, "time", lambda: next(clock))
    monkeypatch.setattr(process, "dbg", lambda message: None)
    last_activity = [0.0]
    size_holder = [-1] if track_size else None

    process._pv_monitor_thread(
        io.BytesIO(b"\r".join(lines) + b"\n"),
        1024,
        "Resuming",
        RecordingNotifier(),
        last_activity,
        size_holder,
    )

    assert last_activity[0] == expected_activity
    if track_size:
        assert size_holder[0] == expected_size


def test_pv_monitor_zero_rate_output_does_not_prevent_stall_timeout(monkeypatch):
    clock = iter([10.0, 1810.0, 3610.0])
    monkeypatch.setattr(process.time, "time", lambda: next(clock))
    monkeypatch.setattr(process, "dbg", lambda message: None)
    last_activity = [0.0]

    process._pv_monitor_thread(
        io.BytesIO(b"140 TiB [0.00 B/s] 100%\r" * 3),
        1024,
        "Resuming",
        RecordingNotifier(),
        last_activity,
    )

    assert last_activity[0] == 10.0
    assert 3610.0 - last_activity[0] >= 3600


@pytest.mark.parametrize(
    "raw,expected",
    [
        (b"size\t1048576\n", 1048576),
        (b"full\ttank/a@s1\t100\nincremental\ttank/a@s1\ttank/a@s2\t25\n", 125),
        (b"warning only\n", None),
        (b"full\tbad\n", None),
    ],
)
def test_parse_send_size_output(raw, expected):
    assert process._parse_send_size_output(raw) == expected


# `zfs send -nP -t <token>` prints a negative remainder as an unsigned 64-bit value
# when the resumed stream is already complete. Feeding that to pv pins progress at
# 0.0% and yields a multi-million-year ETA, so it must be rejected.
@pytest.mark.parametrize(
    "total,expected",
    [
        (18446744072580570568, None),
        (process.MAX_PLAUSIBLE_SEND_SIZE, None),
        (process.MAX_PLAUSIBLE_SEND_SIZE - 1, process.MAX_PLAUSIBLE_SEND_SIZE - 1),
        (0, None),
        (-5, None),
        (None, None),
        (1048576, 1048576),
    ],
)
def test_validated_send_size(total, expected):
    assert process._validated_send_size(total) == expected


def test_parse_send_size_output_rejects_wrapped_negative():
    assert process._parse_send_size_output(b"size\t18446744072580570568\n") is None


def test_parse_send_size_output_rejects_wrapped_negative_summary():
    raw = b"incremental\ttank/a@s1\ttank/a@s2\t18446744072580570568\n"
    assert process._parse_send_size_output(raw) is None


def test_effective_mbuffer_block_defaults_when_transfer_is_not_mbuffer(monkeypatch):
    monkeypatch.setenv("zfsRepConfig_sendOptions_transferMethod", "ssh")
    monkeypatch.setenv("zfsRepConfig_sendOptions_mbufferBlockSize", "512")
    monkeypatch.setenv("zfsRepConfig_sendOptions_mbufferBlockUnit", "k")
    assert process._effective_mbuffer_block() == process.MBUFFER_BLOCK_SIZE


def test_effective_mbuffer_block_uses_task_override_for_mbuffer(monkeypatch):
    monkeypatch.setenv("zfsRepConfig_sendOptions_transferMethod", "mbuffer")
    monkeypatch.setenv("zfsRepConfig_sendOptions_mbufferBlockSize", "512")
    monkeypatch.setenv("zfsRepConfig_sendOptions_mbufferBlockUnit", "k")
    assert process._effective_mbuffer_block() == "512k"


def test_mbuffer_clamps_to_available_memory_not_total(monkeypatch):
    monkeypatch.setattr(process, "_available_memory_bytes", lambda: 64 * 1024**2, raising=False)
    cmd = process._build_mbuffer_cmd("1", "G")
    assert int(cmd[cmd.index("-m") + 1]) == 8 * 1024**2


def test_mbuffer_preserves_smaller_request_and_rejects_unusable_budget(monkeypatch):
    monkeypatch.setattr(process, "_available_memory_bytes", lambda: 64 * 1024**2, raising=False)
    assert process._build_mbuffer_cmd("2", "M")[4] == str(2 * 1024**2)
    monkeypatch.setattr(process, "_available_memory_bytes", lambda: 1024, raising=False)
    with pytest.raises(RuntimeError, match="available memory"):
        process._build_mbuffer_cmd("1", "G")


def test_estimate_send_size_adds_dry_run_flag(monkeypatch):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return type("Result", (), {"returncode": 0, "stdout": b"size 4096\n", "stderr": b""})()

    monkeypatch.setattr(process, "run_logged", fake_run)
    assert process.estimate_send_size(["zfs", "send", "tank/data@s1"]) == 4096
    assert seen[0] == ["zfs", "send", "-nP", "tank/data@s1"]
    assert process.estimate_send_size(["echo", "nope"]) is None


def test_stream_copy_preserves_bytes_and_reports_zero_to_one_hundred(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)
    payload = b"replication-data" * 8192
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        src.write(payload)
        src.seek(0)
        sent, broken = process.stream_with_progress_stall(src, dst, len(payload), min_interval=0, stall_timeout=0)
        dst.seek(0)
        assert dst.read() == payload
    assert sent == len(payload)
    assert broken is False
    assert recorder.messages[0].endswith("0.0% complete")
    assert recorder.messages[-1].endswith("100.0% complete")
    percentages = [float(message.split("… ", 1)[1].split("%", 1)[0]) for message in recorder.messages]
    assert percentages == sorted(percentages)
    assert all(0 <= value <= 100 for value in percentages)


def test_stream_copy_reports_broken_downstream(monkeypatch, capsys):
    monkeypatch.setattr(process, "notifier", RecordingNotifier())
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with tempfile.TemporaryFile() as src, os.fdopen(write_fd, "wb", buffering=0) as dst:
        src.write(b"x" * 32)
        src.seek(0)
        sent, broken = process.stream_with_progress_stall(src, dst, 32, min_interval=0, stall_timeout=0)
    assert sent == 0
    assert broken is True
    assert "pipe broken" in capsys.readouterr().out


def test_progress_switches_to_bytes_when_estimate_is_too_small(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        src.write(b"x" * 100)
        src.seek(0)
        process.stream_with_progress_stall(src, dst, 10, min_interval=0, stall_timeout=0)
    assert any("stream is larger than zfs estimated" in message for message in recorder.messages)
    assert not any("99.9% complete" in message for message in recorder.messages)
    assert recorder.messages[-1].endswith("100.0% complete")


def test_progress_emits_liveness_notice_when_percent_is_static(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)

    class StepClock:
        def __init__(self):
            self.value = 0.0

        def __call__(self):
            self.value += 20.0
            return self.value

    monkeypatch.setattr(process.time, "time", StepClock())

    payload = b"x" * (1024 * 1024 * 5)
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        src.write(payload)
        src.seek(0)
        process.stream_with_progress_stall(src, dst, 10**12, min_interval=0, stall_timeout=0)

    assert any("still active; replaying many small snapshot deltas" in message for message in recorder.messages)


def test_progress_liveness_notice_includes_optional_progress_note(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)

    class StepClock:
        def __init__(self):
            self.value = 0.0

        def __call__(self):
            self.value += 20.0
            return self.value

    monkeypatch.setattr(process.time, "time", StepClock())

    payload = b"x" * (1024 * 1024 * 5)
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        src.write(payload)
        src.seek(0)
        process.stream_with_progress_stall(
            src,
            dst,
            10**12,
            min_interval=0,
            stall_timeout=0,
            progress_note_getter=lambda: "; snapshots replayed 12/34",
        )

    assert any("snapshots replayed 12/34" in message for message in recorder.messages)


def test_progress_liveness_notice_mentions_receive_finalization_near_99_9(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)

    class StepClock:
        def __init__(self):
            self.value = 0.0

        def __call__(self):
            self.value += 20.0
            return self.value

    monkeypatch.setattr(process.time, "time", StepClock())
    monkeypatch.setenv("ZFS_REP_CHUNK_SIZE", "5")

    # Land exactly on the estimate so percent clamps at 99.9 for the final chunks
    # without overrunning, which is the only case that genuinely means the send is
    # done and we are waiting on the receive side.
    payload = b"x" * 10000
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        src.write(payload)
        src.seek(0)
        process.stream_with_progress_stall(
            src,
            dst,
            len(payload),
            min_interval=0,
            stall_timeout=0,
        )

    assert any("near stream completion, waiting for receive-side finalization" in message for message in recorder.messages)


def test_finalize_wait_emits_heartbeat_then_completes(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)

    class Proc:
        args = ["zfs", "recv"]
        pid = 42

        def __init__(self):
            self.calls = 0

        def wait(self, timeout):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired(self.args, timeout)
            return 0

    clock = iter([0.0, 0.0, 1.1, 1.1])
    monkeypatch.setattr(process.time, "time", lambda: next(clock))
    assert process._wait_with_finalize_heartbeat(Proc(), "remote zfs recv", 10, heartbeat_interval=1) == 0
    assert any("waiting on remote zfs recv" in message for message in recorder.messages)


@pytest.mark.parametrize(
    "value,expected",
    [(0, "0 B"), (1024, "1.0 KiB"), (1024**2, "1.0 MiB"), (1024**3, "1.0 GiB"), (1024**4, "1.0 TiB"), ("bad", "bad")],
)
def test_format_bytes(value, expected):
    assert process.format_bytes(value) == expected


def test_kill_procs_is_best_effort():
    calls = []

    class Proc:
        def kill(self):
            calls.append("kill")

        def wait(self, timeout):
            calls.append(("wait", timeout))

    process._kill_procs(None, Proc())
    assert calls == ["kill", ("wait", 10)]



def _full_pipe():
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    try:
        while True:
            os.write(write_fd, b"x" * 65536)
    except BlockingIOError:
        pass
    os.set_blocking(write_fd, True)
    return read_fd, write_fd


def test_blocked_receiver_reports_waiting_before_stall_timeout(monkeypatch):
    monkeypatch.setattr(process, "WAIT_HEARTBEAT_INTERVAL", 0.01)
    read_fd, write_fd = _full_pipe()
    waits = []
    try:
        with pytest.raises(process.StallTimeout):
            process._write_all_stalled(write_fd, b"y", 0.05, 0, on_wait=waits.append)
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert waits and waits == sorted(waits)


def test_silent_sender_is_reported_as_waiting_not_hung(monkeypatch):
    recorder = RecordingNotifier()
    monkeypatch.setattr(process, "notifier", recorder)
    monkeypatch.setattr(process, "WAIT_HEARTBEAT_INTERVAL", 0.01)
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd, "rb", buffering=0) as src, tempfile.TemporaryFile() as dst:
            with pytest.raises(process.StallTimeout):
                process.stream_with_progress_stall(src, dst, 100, min_interval=0, stall_timeout=0.05)
    finally:
        os.close(write_fd)
    assert any("waiting" in m and "sending side" in m for m in recorder.messages)


def test_waiting_notice_names_the_blocked_side():
    receiver = process._waiting_notice("Transferring", "receiver", 750, 15 * 1024 * 1024)
    assert "12m 30s" in receiver and "not accepting data" in receiver and "15.0 MiB" in receiver
    assert "sending side" in process._waiting_notice("Transferring", "sender", 45, 0)
