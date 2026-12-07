import json
import os
from types import SimpleNamespace

import notify

from replication import notifications


def test_systemd_notifier_fallback_supports_abstract_socket(monkeypatch):
    sent = []

    class Socket:
        def sendto(self, payload, path):
            sent.append((payload, path))

    monkeypatch.setattr(notify, "_sdnotify_available", False)
    monkeypatch.setattr(notify.socket, "socket", lambda *args: Socket())
    monkeypatch.setenv("NOTIFY_SOCKET", "@houston-test")
    notifier = notify.Notifier()
    notifier.notify("STATUS=Transferring… 50.0% complete")
    assert sent == [("STATUS=Transferring… 50.0% complete".encode("utf-8"), "\0houston-test")]


def test_houston_notification_serializes_payload(monkeypatch, tmp_path):
    calls = []
    real_open = os.open
    monkeypatch.setattr(
        notifications.os,
        "open",
        lambda path, flags, mode=0o777: real_open(str(tmp_path / "notify.log"), flags, mode),
    )
    monkeypatch.setattr(
        notifications.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or SimpleNamespace(returncode=0),
    )
    payload = {"event": "zfs_replication_failed", "errors": "boom"}
    notifications.send_houston_notification(payload)
    assert calls[0][0][:2] == ["python3", "/opt/45drives/houston/houston-notify"]
    assert json.loads(calls[0][0][2]) == payload
    assert calls[0][1]["stdout"].closed


def test_houston_notification_is_sent_when_debug_log_cannot_open(monkeypatch):
    calls = []

    def fail_open(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(
        notifications.os,
        "open",
        fail_open,
    )
    monkeypatch.setattr(
        notifications.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append((cmd, kwargs)) or SimpleNamespace(returncode=0),
    )

    notifications.send_houston_notification({"event": "zfs_replication_failed"})

    assert len(calls) == 1
    assert calls[0][1]["stdout"] == notifications.subprocess.DEVNULL
