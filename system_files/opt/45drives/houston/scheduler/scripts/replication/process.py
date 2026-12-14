"""Local process execution and stream-copy helpers."""

import errno
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from collections import deque

from .config import as_bool
from .constants import MAX_PLAUSIBLE_SEND_SIZE, MBUFFER_BLOCK_SIZE, PIPELINE_FINALIZE_TIMEOUT
from .context import notifier
from .logging_utils import _fmt_cmd, _truncate, dbg, safe_print
from transfer_summary import parse_size_to_bytes

# Process-global running total of bytes actually moved this task invocation. Each
# scheduled run is a fresh python process, so a module-level counter is safe and
# lets `stream_with_progress_stall` and the direct-pipe (pv) path both contribute
# to a single final "Data Transferred" figure for the end-of-run summary.
_transfer_bytes_total = 0


def reset_transfer_byte_count():
    global _transfer_bytes_total
    _transfer_bytes_total = 0


def add_transferred_bytes(n):
    global _transfer_bytes_total
    if n:
        _transfer_bytes_total += int(n)


def get_transferred_bytes():
    return _transfer_bytes_total


# pv's leading "-b" field, e.g. "3.14GiB" or "512KiB" or "845B".
_PV_SIZE_RE = re.compile(r'^\s*([\d.]+)\s*([KMGTPE]?i?B)\b')
_PV_RATE_RE = re.compile(r'\[\s*([\d.]+)\s*([KMGTPE]?i?B)/s\s*\]')


def _close_pipe(pipe):
    """Close an optional subprocess pipe when it was configured."""
    if pipe is not None:
        try:
            pipe.close()
        except (OSError, ValueError):
            pass  # Already closed


def _drop_closed_pipes(proc):
    """Detach already-closed pipes from a Popen, preserving anything they buffered.

    communicate() registers proc.stdin/stdout/stderr with a selector, and on
    Python 3.6 (Rocky/RHEL 8) a closed pipe left attached to the Popen raises
    "ValueError: Invalid file object: <_io.BufferedReader name=N>". Pipes end up
    closed both when we hand a stdout to a downstream process and close our copy,
    and when a previous communicate() reached EOF before timing out.
    """
    saved = getattr(proc, "_zfsrep_saved_output", None)
    if saved is None:
        saved = {}
        setattr(proc, "_zfsrep_saved_output", saved)

    buffered = getattr(proc, "_fileobj2output", None) or {}
    for name in ("stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is None or not getattr(stream, "closed", False):
            continue
        chunks = buffered.get(stream)
        if chunks:
            joined = b"".join(chunks) if isinstance(chunks[0], bytes) else "".join(chunks)
            previous = saved.get(name)
            saved[name] = joined if previous is None else previous + joined
        setattr(proc, name, None)

    stdin = getattr(proc, "stdin", None)
    if stdin is not None and getattr(stdin, "closed", False):
        proc.stdin = None
    return saved


def safe_communicate(proc, timeout=None):
    """communicate() that tolerates pipes we closed ourselves or already drained."""
    saved = _drop_closed_pipes(proc)
    stdout, stderr = proc.communicate(timeout=timeout)
    if saved.get("stdout") is not None:
        stdout = saved["stdout"] + stdout if stdout else saved["stdout"]
    if saved.get("stderr") is not None:
        stderr = saved["stderr"] + stderr if stderr else saved["stderr"]
    capture = getattr(proc, "_zfsrep_stderr_capture", None)
    if capture is not None:
        stderr = capture.text()
        if not getattr(proc, "text_mode", False):
            stderr = stderr.encode()
    return stdout, stderr


def _build_pv_cmd(total_bytes):
    """Build the pv progress stage.

    -f is required because pv stays silent when stderr is not a terminal, and -p
    matters just as much: naming any display flag disables pv's defaults, so
    without it pv never prints the percentage _pv_monitor_thread parses.
    """
    cmd = ["pv", "-f", "-i", "1", "-b", "-r", "-t"]
    if total_bytes:
        cmd.extend(["-p", "-e", "-s", str(total_bytes)])
    return cmd


class StreamCapture:
    def __init__(self, stream, max_lines=200, *, owns_stream=False):
        self._lines = deque(maxlen=max_lines)
        self._stream = stream
        self._owns_stream = owns_stream
        self._thread = None
        if stream is not None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def _run(self):
        try:
            while True:
                chunk = self._stream.read(4096)
                if not chunk:
                    break
                self._lines.append(chunk.encode() if isinstance(chunk, str) else chunk)
        except (OSError, ValueError):
            pass
        finally:
            if self._owns_stream:
                _close_pipe(self._stream)

    def text(self) -> str:
        if self._thread:
            self._thread.join(timeout=1)
        if not self._lines:
            return ""
        return b"".join(tuple(self._lines)).decode(errors="replace")


def _capture_stderr(proc):
    """Give stderr one bounded background reader, including during communicate()."""
    capture = StreamCapture(proc.stderr, owns_stream=True)
    proc._zfsrep_stderr_capture = capture
    proc.stderr = None
    return capture


def _pipeline_failure(recv_proc, *others, reason="downstream pipe broken"):
    """Keep receive and buffer diagnostics before tearing down the pipeline."""
    try:
        recv_proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    _kill_procs(*others, recv_proc)
    details = []
    for label, proc in [("Receiver", recv_proc)] + [("Pipeline", p) for p in others if p is not None]:
        capture = getattr(proc, "_zfsrep_stderr_capture", None)
        try:
            text = capture.text() if capture is not None else (proc.stderr.read() if proc.stderr else "")
            if isinstance(text, bytes):
                text = text.decode(errors="replace")
            if text.strip():
                details.append(f"[{label}] {text.strip()}")
        except (OSError, ValueError):
            pass
    return f"ERROR: Transfer failed — {reason}." + ("\n" + "\n".join(details) if details else "")


class StallTimeout(Exception):
    """Raised when no data flows for longer than the stall timeout."""
    pass


def _validated_send_size(total):
    """Return the estimate, or None when zfs reported an implausible/wrapped value."""
    if total is None or total <= 0:
        return None
    if total >= MAX_PLAUSIBLE_SEND_SIZE:
        dbg(
            f"Ignoring implausible send size estimate {total} "
            f"(likely a wrapped negative value from a resume token); progress will be indeterminate."
        )
        return None
    return total


def _parse_send_size_output(raw: bytes):
    """Parse zfs send -nP output and return total estimated bytes.

    For non-recursive sends, looks for a 'size' summary line.
    For recursive (-R) sends, sums the last numeric field of each
    'full' or 'incremental' line.
    """
    total = 0
    found_size_line = False
    for raw_line in raw.split(b"\n"):
        line = raw_line.decode(errors="replace").strip()
        if not line:
            continue
        # Prefer explicit "size" summary line (non-recursive sends)
        if "size" in line.lower():
            m = re.search(r"\bsize\b\s*=?\s*(\d+)", line, re.IGNORECASE)
            if m:
                return _validated_send_size(int(m.group(1)))
        # Sum per-stream sizes for recursive sends
        if line.startswith("full") or line.startswith("incremental"):
            parts = line.split("\t")
            if parts:
                try:
                    total += int(parts[-1])
                    found_size_line = True
                except (ValueError, IndexError):
                    pass
    if not found_size_line or total <= 0:
        return None
    return _validated_send_size(total)


def run_logged(cmd, *, check=False, text=True, timeout=None, env=None):
    """
    Local subprocess.run with debug logging.
    """
    dbg(f"RUN local: {_fmt_cmd(cmd)}")
    start = time.time()
    p = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=text,
        check=False,
        timeout=timeout,
        env=env,
    )
    dur = time.time() - start
    out = p.stdout if p.stdout is not None else ""
    err = p.stderr if p.stderr is not None else ""
    dbg(f"RC local={p.returncode} dur={dur:.2f}s stdout:\n{_truncate(out)}")
    dbg(f"RC local={p.returncode} dur={dur:.2f}s stderr:\n{_truncate(err)}")
    if check and p.returncode != 0:
        raise subprocess.CalledProcessError(p.returncode, cmd, output=p.stdout, stderr=p.stderr)
    return p


def _effective_mbuffer_block():
    """Resolve mbuffer block size for this run.

    Block-size overrides are only applied when transfer method is standalone
    mbuffer. SSH/netcat methods keep the repository default block size unless
    overridden globally via ZFS_REP_MBUFFER_BLOCK.
    """
    transfer_method = (os.environ.get("zfsRepConfig_sendOptions_transferMethod", "") or "").strip().lower()
    if transfer_method != "mbuffer":
        return MBUFFER_BLOCK_SIZE

    size_raw = (os.environ.get("zfsRepConfig_sendOptions_mbufferBlockSize", "") or "").strip()
    unit_raw = (os.environ.get("zfsRepConfig_sendOptions_mbufferBlockUnit", "") or "").strip()

    try:
        size = int(size_raw or "0")
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return MBUFFER_BLOCK_SIZE

    unit_map = {
        "b": "b",
        "B": "b",
        "k": "k",
        "K": "k",
        "m": "M",
        "M": "M",
        "g": "G",
        "G": "G",
    }
    unit = unit_map.get(unit_raw)
    if not unit:
        return MBUFFER_BLOCK_SIZE

    return f"{size}{unit}"


def _available_memory_bytes():
    try:
        with open("/proc/meminfo") as stream:
            memory = {
                fields[0].rstrip(":"): int(fields[1]) * 1024
                for fields in (line.split() for line in stream) if len(fields) >= 2
            }
        if "MemAvailable" in memory:
            return memory["MemAvailable"]
        if "MemFree" in memory:
            # Older kernels lack MemAvailable; free pages are a conservative bound.
            return memory["MemFree"]
    except (OSError, ValueError):
        pass
    try:
        pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages >= 0 and page_size > 0:
            return pages * page_size
    except (OSError, ValueError):
        pass
    raise RuntimeError("mbuffer: cannot determine available memory on this endpoint")


def _mbuffer_sizes(buf_size, buf_unit):
    units = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
    try:
        requested = int(buf_size) * units[str(buf_unit).lower()]
        block_text = _effective_mbuffer_block()
        match = re.fullmatch(r"([1-9][0-9]*)([bBkKmMgG]?)", block_text)
        block = int(match[1]) * units.get(match[2].lower(), 1)
        if requested <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("mbuffer: invalid buffer or block size")
    return requested, block


def _build_mbuffer_cmd(buf_size, buf_unit):
    """Limit each endpoint's buffer to one eighth of currently available RAM."""
    requested, block = _mbuffer_sizes(buf_size, buf_unit)
    available = _available_memory_bytes()
    size = min(requested, available // 8) // block * block
    if size < 2 * block:
        raise RuntimeError(
            f"mbuffer: insufficient available memory ({available} bytes) "
            f"for two {block}-byte blocks"
        )
    dbg(f"mbuffer memory: requested={requested} available={available} effective={size}")
    # -q: the twice-a-second status line fills undrained stderr pipes on long runs.
    return ["mbuffer", "-s", _effective_mbuffer_block(), "-m", str(size), "-q"]


def _mbuffer_shell_stage(buf_size, buf_unit):
    """Probe RAM in the executing shell, not on the scheduler's local endpoint."""
    requested, block = _mbuffer_sizes(buf_size, buf_unit)
    script = (
        "available=$(awk '/^MemAvailable:/ {a=$2; found=1} /^MemFree:/ {f=$2} "
        "END {if(found) printf \"%.0f\", a*1024; else if(f) printf \"%.0f\", f*1024}' "
        "/proc/meminfo 2>/dev/null); "
        'case "$available" in ""|*[!0-9]*) '
        "pages=$(getconf _AVPHYS_PAGES 2>/dev/null); page=$(getconf PAGESIZE 2>/dev/null); "
        'case "$pages:$page" in *[!0-9:]*|:*|*:) '
        "echo 'mbuffer: cannot determine available memory on this endpoint' >&2; exit 1;; "
        'esac; available=$((pages * page));; esac; '
        f"size=$((available / 8 / {block} * {block})); "
        f"if [ \"$size\" -gt {requested} ]; then size=$(({requested} / {block} * {block})); fi; "
        f"if [ \"$size\" -lt {2 * block} ]; then "
        "echo \"mbuffer: insufficient available memory ($available bytes)\" >&2; exit 1; fi; "
        f'exec mbuffer -s {shlex.quote(_effective_mbuffer_block())} -m "$size" -q "$@"'
    )
    return "sh -c " + shlex.quote(script) + " mbuffer"


def _wait_for_port(host, port, timeout=30, interval=0.5):
    """Poll a TCP port until it accepts connections or timeout expires.
    Returns True if connected, False on timeout.
    Used to replace sleep(2) for netcat listener readiness.
    
    IMPORTANT: For remote netcat listeners, use _wait_for_port_remote() instead.
    A local TCP connect probe will CONSUME a single-accept nc -l listener."""
    deadline = time.time() + timeout
    port_int = int(port)
    while time.time() < deadline:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(min(interval, deadline - time.time()))
            s.connect((host, port_int))
            s.close()
            dbg(f"_wait_for_port: {host}:{port} ready")
            return True
        except (ConnectionRefusedError, socket.timeout, OSError):
            time.sleep(interval)
        finally:
            try:
                s.close()
            except Exception:
                pass
    dbg(f"_wait_for_port: {host}:{port} timeout after {timeout}s")
    return False


def _apply_tcp_tuning():
    """Apply TCP tuning sysctl values if ZFS_REP_TCP_TUNING=1.
    Only takes effect as root. Logs but does not fail if sysctls cannot be set.
    These are non-destructive runtime changes that revert on reboot."""
    if not as_bool(os.environ.get("ZFS_REP_TCP_TUNING")):
        return

    tunings = {
        "net.core.rmem_max": "67108864",
        "net.core.wmem_max": "67108864",
        "net.ipv4.tcp_rmem": "4096 87380 33554432",
        "net.ipv4.tcp_wmem": "4096 87380 33554432",
    }
    # Optional: set congestion control if specified
    cc = os.environ.get("ZFS_REP_TCP_CC", "").strip()
    if cc:
        tunings["net.ipv4.tcp_congestion_control"] = cc

    for key, val in tunings.items():
        try:
            subprocess.run(
                ["sysctl", "-w", f"{key}={val}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=5,
            )
            dbg(f"tcp_tuning: {key}={val}")
        except Exception as e:
            dbg(f"tcp_tuning: failed to set {key}: {e}")


def _has_pv():
    """Check if pv (pipe viewer) is installed."""
    return shutil.which("pv") is not None


def _pv_monitor_thread(pv_stderr, total_bytes, label, notifier_ref, last_activity=None, size_holder=None):
    """Read pv stderr output and emit progress notifications.

    pv redraws a single status line terminated by carriage returns rather than
    newlines, so readline() would block until the process exits. Read bytes and
    split on both \\r and \\n instead.
    If last_activity is provided (a single-element list), update it with time.time()
    only when bytes advance or the measured rate is positive. A positive rate
    accounts for transfers whose displayed byte totals have been rounded.
    If size_holder is provided (a single-element list), update it with the latest
    bytes transferred (parsed from pv's leading `-b` field) for the run summary."""
    last_pct = -1.0
    last_emit = 0.0
    last_dbg = 0.0
    last_bytes = 0
    buf = bytearray()
    try:
        while True:
            try:
                ch = pv_stderr.read(1)
            except (OSError, ValueError) as e:
                # File descriptor closed - process died or was killed
                dbg(f"pv monitor: file descriptor closed: {e}")
                break
            if not ch:
                break
            if ch not in (b"\r", b"\n"):
                buf.extend(ch)
                continue

            line = buf.decode(errors="replace").strip()
            buf.clear()
            if not line:
                continue
            now = time.time()
            size_m = _PV_SIZE_RE.match(line)
            if size_m:
                parsed = parse_size_to_bytes(size_m.group(1), size_m.group(2))
                if parsed is not None:
                    if last_activity is not None and parsed > last_bytes:
                        last_activity[0] = now
                    last_bytes = max(last_bytes, parsed)
                    if size_holder is not None:
                        size_holder[0] = parsed
            if last_activity is not None:
                rate_m = _PV_RATE_RE.search(line)
                if rate_m:
                    rate = parse_size_to_bytes(rate_m.group(1), rate_m.group(2))
                    if rate is not None and rate > 0:
                        last_activity[0] = now
            # pv outputs percentage in the form " 12%" or "100%"
            m = re.search(r'(\d+)%', line)
            if m:
                pct = float(m.group(1))
                if pct > last_pct and (now - last_emit) >= 1.0:
                    notifier_ref.notify(f"STATUS={label}… {pct:.0f}% complete")
                    last_pct = pct
                    last_emit = now
            # Also log rate info from pv
            if (now - last_dbg) >= 10.0:
                dbg(f"pv {label}: {line}")
                last_dbg = now
    except Exception:
        pass


def _direct_pipe_transfer(src_process, mbuffer_cmd, recv_cmd, total_bytes, label,
                          stderr_captures=None, stall_timeout=3600):
    """Wire src_process.stdout -> pv -> mbuffer -> recv using OS pipes (no Python copy).

    Returns (success: bool, error_msg: str).
    stderr_captures is an optional dict to store StreamCapture objects for the caller.
    stall_timeout: seconds with no pv progress before killing the pipeline (0 to disable).
    """
    if stderr_captures is None:
        stderr_captures = {}

    procs = []
    try:
        pv_cmd = _build_pv_cmd(total_bytes)

        # Shared mutable timestamp for stall detection (single-element list for thread safety)
        last_activity = [time.time()]
        # Shared mutable holder for the latest bytes transferred, read by pv's own counter
        size_holder = [0]

        # Pipeline: src_stdout -> pv -> mbuffer -> recv
        # bufsize=0 disables buffering on stderr so progress lines appear immediately
        process_pv = subprocess.Popen(
            pv_cmd,
            stdin=src_process.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        procs.append(("pv", process_pv))
        # Close parent's copy so EOF propagates
        _close_pipe(src_process.stdout)

        process_mbuffer = subprocess.Popen(
            mbuffer_cmd,
            stdin=process_pv.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        procs.append(("mbuffer", process_mbuffer))
        stderr_captures["mbuffer"] = StreamCapture(process_mbuffer.stderr)
        _close_pipe(process_pv.stdout)

        process_recv = subprocess.Popen(
            recv_cmd,
            stdin=process_mbuffer.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        procs.append(("recv", process_recv))
        _close_pipe(process_mbuffer.stdout)

        # Monitor pv stderr in a thread for progress + stall tracking
        pv_thread = threading.Thread(
            target=_pv_monitor_thread,
            args=(process_pv.stderr, total_bytes, label, notifier, last_activity, size_holder),
            daemon=True,
        )
        pv_thread.start()

        notifier.notify(f"STATUS={label}… pipeline running (direct pipe)")
        dbg(f"direct_pipe {label}: pv pid={process_pv.pid} mbuffer pid={process_mbuffer.pid} recv pid={process_recv.pid}")

        # Wait for recv to finish, with stall detection watchdog
        stall_enabled = bool(stall_timeout and stall_timeout > 0)
        poll_interval = min(30.0, stall_timeout) if stall_enabled else None

        while True:
            try:
                recv_stdout, recv_stderr = safe_communicate(
                    process_recv, timeout=poll_interval
                )
                break  # recv finished
            except subprocess.TimeoutExpired:
                if not stall_enabled:
                    continue
                idle = time.time() - last_activity[0]
                if idle >= stall_timeout:
                    dbg(f"direct_pipe {label}: STALL detected — no pv activity for {int(idle)}s, killing pipeline")
                    notifier.notify(f"STATUS={label} stalled — no data flow for {int(idle)}s, aborting.")
                    for name, p in procs:
                        try:
                            p.kill()
                        except Exception:
                            pass
                    try:
                        src_process.kill()
                    except Exception:
                        pass
                    add_transferred_bytes(size_holder[0])
                    return False, (
                        f"Pipeline stalled: no data transferred for {int(idle)}s "
                        f"(stall timeout: {stall_timeout}s). The transfer may be resumable — "
                        f"check for a resume token with the Resume Transfer button."
                    )
                else:
                    dbg(f"direct_pipe {label}: watchdog check — last activity {int(idle)}s ago (timeout {stall_timeout}s)")
                    continue
        recv_stderr = recv_stderr.decode(errors="replace") if isinstance(recv_stderr, bytes) else (recv_stderr or "")
        recv_stdout = recv_stdout.decode(errors="replace") if isinstance(recv_stdout, bytes) else (recv_stdout or "")

        notifier.notify("STATUS=Finalizing receive… waiting for pipeline to complete.")
        _wait_with_finalize_heartbeat(process_mbuffer, "mbuffer flush", PIPELINE_FINALIZE_TIMEOUT)
        _wait_with_finalize_heartbeat(process_pv, "pv monitor", PIPELINE_FINALIZE_TIMEOUT)
        _wait_with_finalize_heartbeat(src_process, "zfs send", PIPELINE_FINALIZE_TIMEOUT)
        pv_thread.join(timeout=5)
        add_transferred_bytes(size_holder[0])

        # Check return codes in pipeline order
        src_rc = src_process.returncode
        pv_rc = process_pv.returncode
        mbuf_rc = process_mbuffer.returncode
        recv_rc = process_recv.returncode

        dbg(f"direct_pipe {label}: src_rc={src_rc} pv_rc={pv_rc} mbuf_rc={mbuf_rc} recv_rc={recv_rc}")

        src_stderr = ""
        if src_process.stderr:
            try:
                src_stderr = src_process.stderr.read().decode(errors="replace")
            except Exception:
                pass

        if src_rc != 0:
            return False, f"Source process failed (rc={src_rc}): {src_stderr}"
        if recv_rc != 0:
            return False, f"Receive failed (rc={recv_rc}): {recv_stderr}"
        if mbuf_rc != 0:
            mbuf_err = stderr_captures.get("mbuffer")
            return False, f"mBuffer failed (rc={mbuf_rc}): {mbuf_err.text() if mbuf_err else ''}"
        # pv non-zero is not critical (e.g. SIGPIPE after recv closes)

        notifier.notify(f"STATUS={label} completed (direct pipe).")
        if recv_stdout:
            print(recv_stdout)
        return True, ""

    except Exception as e:
        # Kill everything on unexpected error
        for name, p in procs:
            try:
                p.kill()
            except Exception:
                pass
        try:
            src_process.kill()
        except Exception:
            pass
        return False, f"Direct pipe error: {e}"


def estimate_send_size(send_cmd):
    try:
        cmd = list(send_cmd)
        if len(cmd) < 2 or cmd[0] != "zfs" or cmd[1] != "send":
            return None
        cmd.insert(2, "-nP")
        p = run_logged(cmd, text=False)

        if p.returncode != 0:
            return None
        raw = (p.stdout or b"") + (p.stderr or b"")
        return _parse_send_size_output(raw)
    except Exception:
        return None


WAIT_HEARTBEAT_INTERVAL = 30.0


def _write_all_stalled(fd, data, stall_timeout, bytes_sent, on_wait=None):
    """Write all of data to fd, raising StallTimeout if the pipe stays unwritable.

    The watchdog has to cover the write side too: when the copy loop sits downstream
    of mbuffer, a stalled network blocks in write(), not read(). on_wait(seconds) is
    called while the pipe stays unwritable so a slow receiver is not mistaken for a hang.
    """
    import select as _select

    view = memoryview(data)
    sent = 0
    while sent < len(view):
        if stall_timeout or on_wait:
            waited = 0.0
            poll_interval = min(WAIT_HEARTBEAT_INTERVAL, stall_timeout) if stall_timeout else WAIT_HEARTBEAT_INTERVAL
            while True:
                _, writable, _ = _select.select([], [fd], [], poll_interval)
                if writable:
                    break
                waited += poll_interval
                if stall_timeout and waited >= stall_timeout:
                    raise StallTimeout(
                        "Downstream pipe not writable for {0}s (stall timeout: {1}s). "
                        "Transferred {2:.1f} MiB before stall.".format(
                            int(waited), stall_timeout, bytes_sent / (1024 * 1024)
                        )
                    )
                if on_wait:
                    on_wait(waited)
        sent += os.write(fd, view[sent:])
    return sent


def _waiting_notice(label, side, waited, bytes_sent):
    """Status for a copy loop that is alive but blocked on one side of the pipeline."""
    minutes = int(waited // 60)
    elapsed = f"{minutes}m {int(waited % 60)}s" if minutes else f"{int(waited)}s"
    if side == "receiver":
        reason = ("the receiving zfs is not accepting data yet; on a large recursive receive it first "
                  "checks every existing dataset and snapshot, which can take tens of minutes")
    else:
        reason = ("no data from the sending side yet; zfs send may still be preparing a large "
                  "recursive stream, or the network may be stalled")
    return f"{label}… waiting {elapsed} ({reason}; {bytes_sent / (1024 * 1024):.1f} MiB sent so far)"


def stream_with_progress_stall(src, dst, total_bytes, label="Resuming", min_interval=1.0, stall_timeout=3600, progress_note_getter=None):
    """Copy src to dst with progress, raising StallTimeout if no data moves for stall_timeout seconds.
    If stall_timeout is 0 or None, stall detection is disabled.
    Returns (bytes_sent, pipe_broken) tuple."""
    import select as _select

    bytes_sent = 0
    pipe_broken = False
    last_pct = -1.0
    last_emit = 0.0
    last_dbg = 0.0
    last_pct_change = 0.0
    last_liveness_notice = 0.0
    liveness_notice_interval = 45.0
    estimate_exceeded = False
    last_data_time = time.time()
    start_time = last_data_time
    window_bytes = 0
    window_start = start_time
    stall_enabled = bool(stall_timeout and stall_timeout > 0)

    read_size = int(os.environ.get("ZFS_REP_CHUNK_SIZE", str(1024 * 1024)))

    if total_bytes:
        notifier.notify(f"STATUS={label}… 0.0% complete")
        dbg(f"{label} start: estimated_total={total_bytes} ({format_bytes(total_bytes)}) chunk_size={read_size}")
        last_pct_change = start_time
    else:
        notifier.notify(f"STATUS={label}…")
        dbg(f"{label} start: estimated_total=unknown chunk_size={read_size}")

    fd = src.fileno()
    dst_fd = dst.fileno()
    # read1 returns whatever is buffered instead of blocking for a full chunk,
    # which keeps the stall watchdog and the progress bar responsive.
    _read = getattr(src, "read1", None) or src.read

    def report_wait(side, waited):
        notice = _waiting_notice(label, side, waited, bytes_sent)
        dbg(f"heartbeat {label}: blocked waiting on the {side} for {int(waited)}s, bytes_sent={bytes_sent}")
        notifier.notify(f"STATUS={notice}")

    while True:
        if stall_enabled:
            # Wait for data with a timeout chunk (check every 30s)
            poll_interval = min(WAIT_HEARTBEAT_INTERVAL, stall_timeout)
            ready, _, _ = _select.select([fd], [], [], poll_interval)
            if not ready:
                elapsed = time.time() - last_data_time
                if elapsed >= stall_timeout:
                    mib = bytes_sent / (1024 * 1024)
                    raise StallTimeout(
                        f"No data received for {int(elapsed)}s (stall timeout: {stall_timeout}s). "
                        f"Transferred {mib:.1f} MiB before stall."
                    )
                report_wait("sender", elapsed)
                continue

        chunk = _read(read_size)
        if not chunk:
            break
        last_data_time = time.time()
        try:
            _write_all_stalled(
                dst_fd, chunk, stall_timeout if stall_enabled else None, bytes_sent,
                on_wait=lambda waited: report_wait("receiver", waited),
            )
        except (BrokenPipeError, ValueError, OSError) as e:
            if isinstance(e, OSError) and not isinstance(e, BrokenPipeError) and e.errno not in (errno.EPIPE, errno.ECONNRESET):
                raise
            safe_print(f"WARNING: {label} pipe broken after {bytes_sent/(1024*1024):.1f} MiB — downstream process likely exited.")
            dbg(f"{label} BrokenPipeError after bytes_sent={bytes_sent}")
            pipe_broken = True
            break
        bytes_sent += len(chunk)
        window_bytes += len(chunk)
        now = time.time()

        if total_bytes and bytes_sent > total_bytes:
            # `zfs send -nP` underestimates streams carrying thousands of snapshot
            # records, and a percentage pinned at 99.9 for the remaining hour reads
            # as a hang. Report bytes instead so the UI falls back to indeterminate.
            if not estimate_exceeded:
                estimate_exceeded = True
                dbg(
                    f"{label}: estimate of {total_bytes} bytes exceeded at {bytes_sent}; "
                    f"switching to indeterminate progress for the rest of the stream."
                )
            if (now - last_emit) >= max(5.0, min_interval):
                mib = bytes_sent / (1024 * 1024)
                notifier.notify(
                    f"STATUS={label}… {mib:.1f} MiB sent (replaying snapshot deltas; "
                    f"stream is larger than zfs estimated)"
                )
                last_emit = now
        elif total_bytes:
            # Hold at 99.9% if we overrun the estimate; only EOF means 100%.
            pct = min(round(bytes_sent * 100.0 / total_bytes, 1), 99.9)
            if pct > last_pct and (now - last_emit) >= min_interval:
                notifier.notify(f"STATUS={label}… {pct:.1f}% complete")
                last_pct = pct
                last_emit = now
                last_pct_change = now
            elif pct <= last_pct and (now - last_pct_change) >= liveness_notice_interval and (now - last_liveness_notice) >= liveness_notice_interval:
                # Reassure users during long recursive replay phases where bytes move but rounded % appears unchanged.
                mib = bytes_sent / (1024 * 1024)
                progress_note = ""
                if progress_note_getter:
                    try:
                        progress_note = progress_note_getter() or ""
                    except Exception:
                        progress_note = ""
                if last_pct >= 99.9:
                    notifier.notify(
                        f"STATUS={label}… {last_pct:.1f}% complete (still active; near stream completion, waiting for receive-side finalization, {mib:.1f} MiB sent{progress_note})"
                    )
                else:
                    notifier.notify(
                        f"STATUS={label}… {last_pct:.1f}% complete (still active; replaying many small snapshot deltas, {mib:.1f} MiB sent{progress_note})"
                    )
                last_liveness_notice = now
        else:
            if (now - last_emit) >= max(5.0, min_interval):
                mib = bytes_sent / (1024 * 1024)
                notifier.notify(f"STATUS={label}… {mib:.1f} MiB sent")
                safe_print(f"{label}… {mib:.1f} MiB sent")
                last_emit = now

        if (now - last_dbg) >= 10.0:
            elapsed = now - start_time
            avg_rate = bytes_sent / elapsed if elapsed > 0 else 0
            window_elapsed = now - window_start
            current_rate = window_bytes / window_elapsed if window_elapsed > 0 else 0
            eta_str = ""
            if total_bytes and avg_rate > 0 and bytes_sent < total_bytes:
                remaining = total_bytes - bytes_sent
                eta_secs = remaining / avg_rate
                eta_str = f" ETA={int(eta_secs)}s"
            elif estimate_exceeded:
                eta_str = " ETA=unknown (estimate exceeded)"
            dbg(
                f"heartbeat {label}: bytes_sent={bytes_sent} ({bytes_sent/(1024*1024):.1f} MiB) "
                f"current_rate={current_rate/(1024*1024):.1f} MiB/s "
                f"avg_rate={avg_rate/(1024*1024):.1f} MiB/s{eta_str}"
            )
            last_dbg = now
            window_bytes = 0
            window_start = now

    try:
        dst.flush()
    except Exception:
        pass

    elapsed = time.time() - start_time
    avg_rate = bytes_sent / elapsed if elapsed > 0 else 0
    if not pipe_broken:
        notifier.notify(f"STATUS={label}… 100.0% complete")
    est_note = ""
    if total_bytes:
        est_note = f" estimated_total={total_bytes} accuracy={bytes_sent * 100.0 / total_bytes:.1f}%"
    dbg(
        f"{label} finished: bytes_sent={bytes_sent} ({format_bytes(bytes_sent)}) "
        f"elapsed={elapsed:.1f}s avg_rate={avg_rate/(1024*1024):.1f} MiB/s pipe_broken={pipe_broken}{est_note}"
    )
    add_transferred_bytes(bytes_sent)
    return bytes_sent, pipe_broken


def _wait_with_finalize_heartbeat(proc, wait_on, timeout, heartbeat_interval=15):
    """Wait for a process with periodic finalize heartbeat updates."""
    start = time.time()
    interval = max(1.0, float(heartbeat_interval or 15))
    while True:
        elapsed = time.time() - start
        remaining = timeout - elapsed
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return proc.wait(timeout=min(interval, remaining))
        except subprocess.TimeoutExpired:
            elapsed_i = int(time.time() - start)
            remaining_i = max(0, int(timeout - elapsed_i))
            dbg(f"finalize heartbeat: waiting_on={wait_on} pid={getattr(proc, 'pid', '?')} elapsed={elapsed_i}s remaining={remaining_i}s")
            notifier.notify(f"STATUS=Finalizing receive… waiting on {wait_on} ({elapsed_i}s elapsed)")


def _communicate_with_finalize_heartbeat(proc, wait_on, timeout, heartbeat_interval=15):
    """communicate() with periodic finalize heartbeat updates."""
    start = time.time()
    interval = max(1.0, float(heartbeat_interval or 15))
    while True:
        elapsed = time.time() - start
        remaining = timeout - elapsed
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return safe_communicate(proc, timeout=min(interval, remaining))
        except subprocess.TimeoutExpired:
            elapsed_i = int(time.time() - start)
            remaining_i = max(0, int(timeout - elapsed_i))
            dbg(f"finalize heartbeat: waiting_on={wait_on} pid={getattr(proc, 'pid', '?')} elapsed={elapsed_i}s remaining={remaining_i}s")
            notifier.notify(f"STATUS=Finalizing receive… waiting on {wait_on} ({elapsed_i}s elapsed)")


def format_bytes(n):
    try:
        n = int(n)
    except Exception:
        return str(n)
    if n < 1024:
        return f"{n} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KiB"
    if n < 1024**3:
        return f"{n / (1024**2):.1f} MiB"
    if n < 1024**4:
        return f"{n / (1024**3):.1f} GiB"
    return f"{n / (1024**4):.1f} TiB"


def _kill_procs(*procs):
    """Terminate and wait on a list of subprocesses (best effort)."""
    for p in procs:
        if p is None:
            continue
        try:
            p.kill()
        except Exception:
            pass
    for p in procs:
        if p is None:
            continue
        try:
            p.wait(timeout=10)
        except Exception:
            pass
