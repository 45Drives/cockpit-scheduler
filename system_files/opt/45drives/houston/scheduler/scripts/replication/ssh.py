"""SSH command construction and execution."""

import os
import re
import shlex
import subprocess
import time

from .constants import MAX_PLAUSIBLE_SEND_SIZE
from .logging_utils import _fmt_cmd, _truncate, dbg, DEBUG_ENABLED

SSH_BASE_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "Compression=no",
]

# The task-scoped setting from the scheduler UI wins; ZFS_REP_SSH_CIPHER stays as a
# host-wide override for installs that were tuned before the UI option existed.
_SSH_CIPHER = (
    os.environ.get("zfsRepConfig_sendOptions_sshCipher", "").strip()
    or os.environ.get("ZFS_REP_SSH_CIPHER", "").strip()
)
if _SSH_CIPHER:
    SSH_BASE_OPTS.extend(["-o", f"Ciphers={_SSH_CIPHER}"])
    dbg(f"SSH cipher override: {_SSH_CIPHER}")

_SAFE_SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")


def _validate_ssh_endpoint(user, host, port):
    user_str = str(user or "").strip()
    host_str = str(host or "").strip()
    port_str = str(port if port is not None else "22").strip()
    if not _SAFE_SSH_USER_RE.fullmatch(user_str) or user_str.startswith("-"):
        raise ValueError(f"Invalid SSH user: {user_str!r}")
    if not _SAFE_SSH_HOST_RE.fullmatch(host_str) or host_str.startswith("-"):
        raise ValueError(f"Invalid SSH host: {host_str!r}")
    if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
        raise ValueError(f"Invalid SSH port: {port_str!r}")
    return user_str, host_str, port_str


def ssh_base_args(user, host, port):
    """Build a base SSH argv list (for Popen). Used by netcat listener setup."""
    user_str, host_str, port_str = _validate_ssh_endpoint(user, host, port)
    args = ["ssh"] + SSH_BASE_OPTS
    if port_str != "22":
        args.extend(["-p", port_str])
    args.extend(["--", f"{user_str}@{host_str}"])
    return args


_REMOTE_COMMAND_CACHE = {}


def preflight_ssh(user, host, port, timeout=30):
    """Verify non-interactive SSH access before starting a transfer.

    Returns (ok, output). -vv is only requested when debug logging is on, because
    its output goes to the debug log and nowhere else.
    """
    cmd = ssh_base_args(user, host, port)
    if DEBUG_ENABLED:
        cmd.insert(1, "-vv")
    cmd.append("true")
    dbg(f"RUN ssh (preflight): {_fmt_cmd(cmd)}")
    try:
        p = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"SSH connection to {user}@{host} (port {port}) timed out after {timeout}s."
    except OSError as e:
        return False, f"Could not run ssh: {e}"
    dbg(f"ssh preflight rc={p.returncode} output:\n{p.stdout}")
    return p.returncode == 0, (p.stdout or "")


def remote_has_command(user, host, port, command_name, timeout=10):
    """Return True when command_name exists on the remote host via SSH."""
    if not user or not host or not command_name:
        return False

    key = (str(user), str(host), str(port), str(command_name))
    if key in _REMOTE_COMMAND_CACHE:
        return _REMOTE_COMMAND_CACHE[key]

    check = f"command -v {shlex.quote(str(command_name))} >/dev/null 2>&1"
    try:
        p = ssh_run_args(
            user,
            host,
            port,
            ["sh", "-lc", check],
            capture_output=False,
            check=False,
            timeout=timeout,
        )
        ok = p.returncode == 0
    except Exception:
        ok = False

    _REMOTE_COMMAND_CACHE[key] = ok
    return ok


def ssh_run_args(user, host, port, args, *, capture_output=True, check=False, text=False, timeout=None):
    ssh_cmd = ssh_base_args(user, host, port)

    remote_cmd = " ".join(shlex.quote(str(a)) for a in args)
    ssh_cmd.append(remote_cmd)

    dbg(f"RUN ssh: {_fmt_cmd(ssh_cmd)}")
    start = time.time()
    p = subprocess.run(
        ssh_cmd,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
        universal_newlines=text,
        check=False,
        timeout=timeout,
    )
    dur = time.time() - start

    out = p.stdout if capture_output else ""
    err = p.stderr if capture_output else ""
    if isinstance(out, bytes):
        out = out.decode(errors="replace")
    if isinstance(err, bytes):
        err = err.decode(errors="replace")

    dbg(f"RC ssh={p.returncode} dur={dur:.2f}s stdout:\n{_truncate(out)}")
    dbg(f"RC ssh={p.returncode} dur={dur:.2f}s stderr:\n{_truncate(err)}")

    if check and p.returncode != 0:
        raise subprocess.CalledProcessError(p.returncode, ssh_cmd, output=p.stdout, stderr=p.stderr)
    return p


def ssh_popen_args(user, host, port, args, *, stdin=None, stdout=None, stderr=None, universal_newlines=False):
    ssh_cmd = ssh_base_args(user, host, port)

    remote_cmd = " ".join(shlex.quote(str(a)) for a in args)
    ssh_cmd.append(remote_cmd)

    dbg(f"POPEN ssh: {_fmt_cmd(ssh_cmd)}")
    p = subprocess.Popen(
        ssh_cmd,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        universal_newlines=universal_newlines,
    )
    dbg(f"POPEN ssh pid={p.pid}")
    return p


def estimate_send_size_remote(remote_user, remote_host, remote_port, send_cmd):
    """Estimate total send size by running a dry-run via SSH.

    Uses Popen to stream output line-by-line, avoiding unbounded memory
    usage for large recursive sends with many child datasets.
    """
    try:
        cmd = list(send_cmd)
        if len(cmd) < 2 or cmd[0] != "zfs" or cmd[1] != "send":
            return None
        cmd.insert(2, "-nP")

        ssh_cmd = ssh_base_args(remote_user, remote_host, remote_port)
        ssh_cmd.append(" ".join(shlex.quote(str(a)) for a in cmd))

        dbg(f"RUN ssh (estimate): {_fmt_cmd(ssh_cmd)}")
        start = time.time()
        p = subprocess.Popen(
            ssh_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        total = 0
        found_size_line = False
        found_summary = False

        # Read stdout line-by-line to avoid buffering hundreds of MB
        for raw_line in p.stdout:
            line = raw_line.decode(errors="replace").strip()
            if not line:
                continue
            # Prefer explicit "size" summary line (non-recursive sends)
            if not found_summary and "size" in line.lower():
                m = re.search(r"\bsize\b\s*=?\s*(\d+)", line, re.IGNORECASE)
                if m:
                    total = int(m.group(1))
                    found_summary = True
                    continue
            # Sum per-stream sizes for recursive sends
            if line.startswith("full") or line.startswith("incremental"):
                parts = line.split("\t")
                if parts:
                    try:
                        total += int(parts[-1])
                        found_size_line = True
                    except (ValueError, IndexError):
                        pass

        p.wait()
        dur = time.time() - start
        dbg(f"RC ssh (estimate)={p.returncode} dur={dur:.2f}s total_bytes={total}")

        if p.returncode != 0:
            return None
        if not found_summary and (not found_size_line or total <= 0):
            return None
        if total <= 0 or total >= MAX_PLAUSIBLE_SEND_SIZE:
            dbg(
                f"Ignoring implausible send size estimate {total} "
                f"(likely a wrapped negative value from a resume token); progress will be indeterminate."
            )
            return None
        return total
    except Exception:
        return None
