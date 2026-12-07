"""Fault-tolerant console and debug logging helpers."""

import datetime
import os
import shlex
import sys

class SafeStream:
    def __init__(self, stream, mirror=None):
        self._stream = stream
        self._mirror = mirror
        self._pending = ""

    def write(self, data):
        if self._mirror is not None:
            self._mirror_lines(data)
        try:
            return self._stream.write(data)
        except Exception:
            return 0

    def _mirror_lines(self, data):
        try:
            text = self._pending + (data.decode(errors="replace") if isinstance(data, bytes) else str(data))
            *lines, self._pending = text.split("\n")
            for line in lines:
                if line.strip():
                    self._mirror(line)
        except Exception:
            self._pending = ""

    def flush(self):
        try:
            return self._stream.flush()
        except Exception:
            return None

    def isatty(self):
        try:
            return self._stream.isatty()
        except Exception:
            return False

    def fileno(self):
        try:
            return self._stream.fileno()
        except Exception:
            return -1

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _mirror_to_debug_log(stream_name):
    """Copy console lines into the debug log, which is often the only log a user can send."""
    def mirror(line):
        global _MIRRORING
        # A failing debug log reports itself through print(), which must not loop back here.
        if _MIRRORING or _DEBUG_WRITE_FAILED or not DEBUG_ENABLED or line.startswith("[debug] "):
            return
        _MIRRORING = True
        try:
            dbg(f"{stream_name}: {line}")
        finally:
            _MIRRORING = False
    return mirror


def configure_standard_streams():
    """Make service output resilient to stdout/stderr being closed."""
    if not isinstance(sys.stdout, SafeStream):
        sys.stdout = SafeStream(sys.stdout, mirror=_mirror_to_debug_log("stdout"))
    if not isinstance(sys.stderr, SafeStream):
        sys.stderr = SafeStream(sys.stderr, mirror=_mirror_to_debug_log("stderr"))

# Strip anything that could escape /tmp or alias another path; this script runs as root.
_DEBUG_TASK_NAME = "".join(
    c for c in os.environ.get("taskName", "").strip() if c.isalnum() or c in "-_"
)[:64]
# An empty ZFS_REP_DEBUG_LOG in the unit's env file would otherwise win over the default.
DEBUG_LOG = os.environ.get("ZFS_REP_DEBUG_LOG", "").strip() or (
    f"/tmp/zfs_rep_debug_{_DEBUG_TASK_NAME}.log" if _DEBUG_TASK_NAME else "/tmp/zfs_rep_debug.log"
)
DEBUG_ENABLED = os.environ.get("ZFS_REP_DEBUG", "1").strip().lower() in ("1", "true", "yes", "on")
DEBUG_MAX_TEXT = int(os.environ.get("ZFS_REP_DEBUG_MAX_TEXT", "4000"))
_DEBUG_WRITE_FAILED = False
_MIRRORING = False

def safe_print(msg: str):
    try:
        print(msg, flush=True)
    except Exception:
        try:
            sys.stderr.write(str(msg) + "\n")
            sys.stderr.flush()
        except Exception:
            pass


def _truncate(s: str, limit: int = DEBUG_MAX_TEXT) -> str:
    if s is None:
        return ""
    s = str(s)
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n...[truncated {len(s) - limit} chars]"


def dbg(msg: str):
    global _DEBUG_WRITE_FAILED
    if not DEBUG_ENABLED:
        return
    try:
        line = f"{datetime.datetime.now().isoformat()} {msg}\n"
        # O_NOFOLLOW + 0o600: refuse symlink traversal in world-writable /tmp and keep verbose SSH output root-only.
        fd = os.open(DEBUG_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as f:
            if os.fstat(f.fileno()).st_uid != os.geteuid():
                raise PermissionError("debug log is owned by another user")
            os.fchmod(f.fileno(), 0o600)
            f.write(line)
    except Exception as e:
        # Without this the debug log simply stays empty with no trace of why.
        if not _DEBUG_WRITE_FAILED:
            _DEBUG_WRITE_FAILED = True
            safe_print(f"WARNING: debug log {DEBUG_LOG} is not writable ({e}); debug output goes to the journal only.")
        safe_print(f"[debug] {msg}")


def dbg_kv(title: str, kv: dict):
    if not DEBUG_ENABLED:
        return
    dbg(f"{title}: " + ", ".join(f"{k}={v}" for k, v in kv.items()))


def dbg_env():
    keys = [
        "taskName",
        "zfsRepConfig_direction",
        "zfsRepConfig_sendOptions_transferMethod",
        "zfsRepConfig_sendOptions_sshCipher",
        "zfsRepConfig_sendOptions_recursive_flag",
        "zfsRepConfig_sendOptions_compressed_flag",
        "zfsRepConfig_sendOptions_raw_flag",
        "zfsRepConfig_sendOptions_allowOverwrite",
        "zfsRepConfig_sendOptions_autoRecover",
        "zfsRepConfig_sendOptions_useExistingDest",
        "zfsRepConfig_sendOptions_includeIntermediateSnapshots",
        "zfsRepConfig_destDataset_user",
        "zfsRepConfig_destDataset_host",
        "zfsRepConfig_destDataset_port",
        "zfsRepConfig_destDataset_sshPort",
        "zfsRepConfig_sourceDataset_pool",
        "zfsRepConfig_sourceDataset_dataset",
        "zfsRepConfig_destDataset_pool",
        "zfsRepConfig_destDataset_dataset",
        "ZFS_REP_SSH_CIPHER",
        "ZFS_REP_CHUNK_SIZE",
        "ZFS_REP_MBUFFER_BLOCK",
        "ZFS_REP_DIRECT_PIPE",
        "ZFS_REP_TCP_TUNING",
        "ZFS_REP_TCP_CC",
        "ZFS_REP_NC_BIND_ADDRESS",
        "HOME",
        "PATH",
    ]
    snap = {}
    for k in keys:
        v = os.environ.get(k)
        if v is None:
            continue
        snap[k] = v
    dbg_kv("env", snap)


def _fmt_cmd(cmd):
    if isinstance(cmd, (list, tuple)):
        return " ".join(shlex.quote(str(c)) for c in cmd)
    return str(cmd)
