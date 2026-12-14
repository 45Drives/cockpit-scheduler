"""Houston notification integration."""

import json
import os
import subprocess

def send_houston_notification(payload):
    log_fh = None
    fd = None
    try:
        debug_log = "/tmp/zfs_replication_debug.log"
        fd = os.open(debug_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        if os.fstat(fd).st_uid != os.geteuid():
            raise PermissionError("notification debug log is owned by another user")
        os.fchmod(fd, 0o600)
        log_fh = os.fdopen(fd, "a")
        fd = None
    except OSError as log_error:
        if fd is not None:
            os.close(fd)
        print(f"WARNING: Cannot open notification debug log: {log_error}")

    try:
        subprocess.run(
            [
                "python3",
                "/opt/45drives/houston/houston-notify",
                json.dumps(payload),
            ],
            stdout=log_fh if log_fh is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    except Exception as notify_error:
        print(f"Failed to send D-Bus notification: {notify_error}")
    finally:
        if log_fh is not None:
            log_fh.close()

