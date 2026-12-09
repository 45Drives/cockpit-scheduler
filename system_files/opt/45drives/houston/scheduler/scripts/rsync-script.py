import subprocess
import sys
import os
import re
import shlex
import traceback
import datetime as dt
from notify import get_notifier
from task_concurrency import acquire_host_slot
from task_retry import run_with_retry_policy
from transfer_summary import format_duration, print_transfer_summary


class SafeStream:
    """Wrap stdout/stderr so broken pipes don't crash the script."""
    def __init__(self, stream):
        self._stream = stream
    def write(self, data):
        try:
            return self._stream.write(data)
        except Exception:
            return 0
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

sys.stdout = SafeStream(sys.stdout)
sys.stderr = SafeStream(sys.stderr)

notifier = get_notifier()

# Strip anything that could escape /tmp or alias another path; this script runs as root.
_DEBUG_TASK_NAME = "".join(
    c for c in os.environ.get("taskName", "").strip() if c.isalnum() or c in "-_"
)[:64]
# An empty RSYNC_DEBUG_LOG in the unit's env file would otherwise win over the default.
DEBUG_LOG = os.environ.get("RSYNC_DEBUG_LOG", "").strip() or (
    f"/tmp/rsync_task_debug_{_DEBUG_TASK_NAME}.log" if _DEBUG_TASK_NAME else "/tmp/rsync_task_debug.log"
)
DEBUG_ENABLED = os.environ.get("RSYNC_DEBUG", "1").strip().lower() in ("1", "true", "yes", "on")

def dbg(msg: str):
    if not DEBUG_ENABLED:
        return
    try:
        # O_NOFOLLOW: refuse to append through a symlink planted in world-writable /tmp.
        fd = os.open(DEBUG_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as f:
            if os.fstat(f.fileno()).st_uid != os.geteuid():
                raise PermissionError("debug log is owned by another user")
            os.fchmod(f.fileno(), 0o600)
            f.write(f"{dt.datetime.now().isoformat()} {msg}\n")
    except Exception:
        pass
PROGRESS_RE = re.compile(r'(\d+)%')

def shlex_join(argv):
    import shlex
    return " ".join(shlex.quote(str(a)) for a in argv)

def normalize_local_source_path(p):
    # If user/UI supplied a trailing slash but it's actually a file, strip it.
    if p and p.endswith('/'):
        probe = p.rstrip('/')
        try:
            if os.path.isfile(probe):
                return probe
        except OSError:
            pass
    return p

def normalize_dest_path_for_file_copy(dest_path):
    # Usually fine as-is; only sanitize accidental "file/" if it's a file on local filesystem.
    if dest_path and dest_path.endswith('/'):
        probe = dest_path.rstrip('/')
        try:
            if os.path.isfile(probe):
                return probe
        except OSError:
            pass
    return dest_path

_DISALLOWED_RSYNC_LONG_FLAGS = {
    '--rsh',
    '--rsync-path',
    '--daemon',
    '--config',
    '--log-file',
    '--write-batch',
    '--only-write-batch',
}


# Short options that consume a value (attached, e.g. -fRULE, or as the next token).
_RSYNC_SHORT_OPTS_WITH_VALUE = set('eBfTM@')

# Long options that consume the next token as their value when written without '='.
_RSYNC_LONG_OPTS_WITH_VALUE = {
    '--address', '--backup-dir', '--block-size', '--bwlimit', '--cc', '--checksum-choice',
    '--checksum-seed', '--chmod', '--chown', '--compare-dest', '--compress-choice',
    '--compress-level', '--config', '--contimeout', '--copy-as', '--copy-dest', '--debug',
    '--dparam', '--early-input', '--exclude', '--exclude-from', '--files-from', '--filter',
    '--groupmap', '--iconv', '--include', '--include-from', '--info', '--link-dest',
    '--log-file', '--log-file-format', '--log-format', '--max-alloc', '--max-delete',
    '--max-size', '--min-size', '--modify-window', '--only-write-batch', '--out-format',
    '--outbuf', '--partial-dir', '--password-file', '--port', '--protocol', '--read-batch',
    '--remote-option', '--rsh', '--rsync-path', '--skip-compress', '--sockopts', '--stderr',
    '--stop-after', '--stop-at', '--suffix', '--temp-dir', '--time-limit', '--timeout',
    '--usermap', '--write-batch', '--zc', '--zl',
}


def validate_custom_rsync_args(custom_parts):
    """Reject custom rsync flags that execute arbitrary commands or hijack files/configs as root."""
    for token in custom_parts:
        if any(c in token for c in ("\r", "\n", "\x00")):
            raise ValueError("Invalid control character in custom rsync arguments.")

    expect_value = False
    for token in custom_parts:
        if expect_value:
            # Option values (e.g. the '- *.cache' in -f '- *.cache') are not option names.
            expect_value = False
            continue
        if token == "--":
            break
        if token.startswith("--"):
            flag = token.split("=", 1)[0].strip().lower()
            if flag in _DISALLOWED_RSYNC_LONG_FLAGS:
                raise ValueError(f"Disallowed custom rsync flag: {flag}")
            expect_value = "=" not in token and flag in _RSYNC_LONG_OPTS_WITH_VALUE
        elif token.startswith("-") and len(token) > 1:
            cluster = token[1:]
            for i, ch in enumerate(cluster):
                if ch == "e":
                    # -e / clustered -avze sets the remote shell command
                    raise ValueError(f"Disallowed custom rsync flag: {token}")
                if ch in _RSYNC_SHORT_OPTS_WITH_VALUE:
                    # Remainder of the cluster is the value; otherwise the next token is.
                    expect_value = i == len(cluster) - 1
                    break
    return custom_parts


def build_rsync_command(options):
    # Base rsync options: human-readable with progress
    command = ['rsync', '-h', '--protect-args', '--progress', '--info=progress2', '--stats']

    custom = options.get('customArgs') or ''
    custom_parts = []

    if isinstance(custom, str):
        if custom.strip():
            for chunk in custom.split(','):
                chunk = chunk.strip()
                if not chunk:
                    continue
                custom_parts.extend(shlex.split(chunk))
    elif isinstance(custom, (list, tuple)):
        for arg in custom:
            if arg:
                custom_parts.append(str(arg))

    validate_custom_rsync_args(custom_parts)

    # ---- Detect if the user already controls verbosity ----
    def is_verbosity_flag(arg: str) -> bool:
        if arg in ('-q', '-v', '-vv', '-vvv', '--quiet', '--verbose'):
            return True
        if arg.startswith('--info='):
            # rsync's --info controls how chatty it is, including progress detail
            return True
        return False

    user_has_verbosity = any(is_verbosity_flag(a) for a in custom_parts)

    # ---- Decide quiet vs verbose default ----
    is_quiet = options.get('isQuiet')
    if is_quiet:
        # User explicitly chose quiet mode via the UI/env flag
        command.append('-q')
    elif not user_has_verbosity:
        # Default to verbose + itemize for detailed debug-level logging
        command.append('-v')
        command.append('-i')

    option_flags = {
        'isArchive': '-a',
        'isRecursive': '-r',
        'isCompressed': '-z',
        'isDelete': '--delete',
        'preserveTimes': '-t',
        'preserveHardLinks': '-H',
        'preservePerms': '-p',
        'preserveXattrs': '-X',
    }

    for key, flag in option_flags.items():
        if options.get(key):
            command.append(flag)

    if int(options['bandwidthLimit']) > 0:
        command.append(f'--bwlimit={options["bandwidthLimit"]}')

    if options['includePattern']:
        include_patterns = options['includePattern'].split(',')
        for pattern in include_patterns:
            command.append(f'--include={pattern.strip()}')

    if options['excludePattern']:
        exclude_patterns = options['excludePattern'].split(',')
        for pattern in exclude_patterns:
            command.append(f'--exclude={pattern.strip()}')

    if options['targetHost']:
        if options['targetPort'] and int(options['targetPort']) != 22:
            target_port = int(options['targetPort'])
            if not (1 <= target_port <= 65535):
                raise ValueError(f"Invalid target SSH port: {target_port}")
            remote_command = f"ssh -p {target_port}"
            command.extend(['-e', remote_command])
        else:
            command.extend(['-e', 'ssh'])

    if options['targetHost'] and options['direction'] == 'push':
        remote_parent = os.path.dirname(options['targetPath'].rstrip('/'))
        rsync_path_cmd = f"mkdir -p {shlex.quote(remote_parent)} && rsync"
        command.append(f"--rsync-path={rsync_path_cmd}")

    command.extend(custom_parts)

    return command


def construct_paths(localPath, direction, targetPath, targetHost, targetUser):
    if targetHost:
        if direction == 'push':
            src = localPath
            dest = f'{targetUser}@{targetHost}:{targetPath}'
        elif direction == 'pull':
            src = f'{targetUser}@{targetHost}:{targetPath}'
            dest = localPath
    else:
        if direction == 'push':
            src = localPath
            dest = targetPath
        elif direction == 'pull':
            src = targetPath
            dest = localPath
    return src, dest


STATS_TRANSFERRED_RE = re.compile(r'^Total transferred file size:\s*([\d,]+)\s*bytes')
STATS_FILES_RE = re.compile(r'^Number of (?:regular files|files) transferred:\s*(\d+)')


def execute_command(command, src, dest, isParallel=False, parallelThreads=0, log_file_path=None, waited_seconds=0.0):
    """
    Run rsync, stream its output, send progress updates to systemd
    and optionally tee all output into a user-specified log file.
    """
    notifier.notify("STATUS=Starting transfer…")
    run_started_at = dt.datetime.now()
    bytes_transferred = None
    files_transferred = None

    log_fh = None
    if log_file_path:
        try:
            d = os.path.dirname(log_file_path)
            if d:
                os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        try:
            # O_NOFOLLOW + 0o600: refuse symlink traversal as root when appending user log file.
            log_fd = os.open(log_file_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            log_fh = os.fdopen(log_fd, 'a', buffering=1)
        except Exception as e:
            print(f"WARNING: Failed to open log file {log_file_path}: {e}")
            log_fh = None

    if isParallel and int(parallelThreads) > 0:
        # Parallel mode only supports local directory sources
        if ':' in src:
            print("Error: Parallel mode is not supported for remote sources.")
            sys.exit(2)
        if not os.path.isdir(src.rstrip('/')):
            print("Error: Parallel mode requires the source to be a directory.")
            sys.exit(2)
        if '--delete' in command:
            print("Error: Parallel mode is not compatible with --delete.")
            sys.exit(2)
            
        print(f'Transferring using {parallelThreads} parallel threads from {src} to {dest}')

        src_root = src.rstrip('/')
        threads = int(parallelThreads)
        rsync_command = shlex_join(command)
        parallel_command = (
            f'find {shlex.quote(src_root)} -mindepth 1 -maxdepth 1 -print0 | '
            f'xargs -0 -I {{}} -P {threads} -n 1 {rsync_command} -- "{{}}" {shlex.quote(dest)}'
        )

        print(f'Executing command: {parallel_command}')

        process = subprocess.Popen(
            parallel_command,
            shell=True,
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
        )
    else:
        command.extend(['--', src, dest])

        
        print("Executing rsync command:")
        print("  " + shlex_join(command))

        process = subprocess.Popen(
            command,
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
        )

    # Regex to detect rsync itemized-changes lines (e.g. ">f+++++++++ path/to/file")
    ITEMIZE_RE = re.compile(r'^[<>ch.*][fdLDS][c.+?][s.+?][t.+?][p.+?][o.+?][g.+?][u.+?][a.+?][x.+?] ')

    last_percent = None

    try:
        assert process.stdout is not None
        for line in process.stdout:
            is_itemized = bool(ITEMIZE_RE.match(line))

            # Always write to debug log (detailed)
            dbg(line.rstrip('\n'))

            # User log file: skip noisy itemized lines
            if log_fh and not is_itemized:
                try:
                    log_fh.write(line)
                except Exception as e:
                    print(f"WARNING: Failed to write to log file {log_file_path}: {e}")
                    log_fh = None

            # Journal/stdout: skip noisy itemized lines
            if not is_itemized:
                sys.stdout.write(line)
                sys.stdout.flush()

            m = PROGRESS_RE.search(line)
            if m:
                pct = int(m.group(1))
                if pct != last_percent:
                    last_percent = pct
                    notifier.notify(f"STATUS=Transferring… {pct:.1f}% complete")

            stripped = line.strip()
            stats_m = STATS_TRANSFERRED_RE.match(stripped)
            if stats_m:
                bytes_transferred = int(stats_m.group(1).replace(',', ''))
            files_m = STATS_FILES_RE.match(stripped)
            if files_m:
                files_transferred = int(files_m.group(1))

        process.wait()
    finally:
        if log_fh:
            try:
                log_fh.close()
            except Exception:
                pass

        if process.returncode == 0:
            notifier.notify("STATUS=Finishing up…")
        else:
            notifier.notify("STATUS=Transfer failed")

    extra_lines = []
    if waited_seconds and waited_seconds >= 1:
        extra_lines.append(f"Waited: {format_duration(waited_seconds)}")
    if files_transferred is not None:
        extra_lines.append(f"Files Transferred: {files_transferred}")
    print_transfer_summary(
        'SUCCESS' if process.returncode == 0 else 'FAILED',
        run_started_at,
        bytes_transferred=bytes_transferred,
        extra_lines=extra_lines,
    )

    if process.returncode != 0:
        print(f"Error: rsync exited with code {process.returncode}")
        sys.exit(process.returncode)
    else:
        print("Rsync task execution completed.")


def execute_rsync(options):
    try:
        command = build_rsync_command(options)
        src, dest = construct_paths(
            options['localPath'],
            options['direction'],
            options['targetPath'],
            options['targetHost'],
            options['targetUser'],
        )
        log_path = options.get('logFilePath') or None

        # Gate on the same per-host slot pool replication uses so a burst of
        # same-time tasks to one destination doesn't overrun its SSH connections.
        with acquire_host_slot(options['targetHost'], notify=notifier.notify) as slot_info:
            waited_seconds = (slot_info or {}).get('waited_seconds', 0.0)
            if options['isParallel']:
                execute_command(
                    command,
                    src,
                    dest,
                    isParallel=True,
                    parallelThreads=options['parallelThreads'],
                    log_file_path=log_path,
                    waited_seconds=waited_seconds,
                )
            else:
                execute_command(
                    command,
                    src,
                    dest,
                    isParallel=False,
                    parallelThreads=0,
                    log_file_path=log_path,
                    waited_seconds=waited_seconds,
                )
    except Exception as e:
        print(f"send error: {e}")
        sys.exit(1)


def str_to_bool(value):
    return str(value).lower() in ('true', '1', 't', 'yes', 'y')


def parse_arguments():
    return {
        'localPath': os.environ.get('rsyncConfig_local_path', ''),
        'direction': os.environ.get('rsyncConfig_direction', 'push'),
        'targetHost': os.environ.get('rsyncConfig_target_info_host', ''),
        'targetPort': int(os.environ.get('rsyncConfig_target_info_port', 22)),
        'targetUser': os.environ.get('rsyncConfig_target_info_user', 'root'),
        'targetPath': os.environ.get('rsyncConfig_target_info_path', ''),
        'isArchive': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_archive_flag', 'True')),
        'isRecursive': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_recursive_flag', 'False')),
        'isCompressed': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_compressed_flag', 'False')),
        'isDelete': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_delete_flag', 'False')),
        'isQuiet': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_quiet_flag', 'False')),
        'preserveTimes': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_times_flag', 'False')),
        'preserveHardLinks': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_hardLinks_flag', 'False')),
        'preservePerms': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_permissions_flag', 'False')),
        'preserveXattrs': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_xattr_flag', 'False')),
        'bandwidthLimit': int(os.environ.get('rsyncConfig_rsyncOptions_bandwidth_limit_kbps', 0)),
        'includePattern': os.environ.get('rsyncConfig_rsyncOptions_include_pattern', ''),
        'excludePattern': os.environ.get('rsyncConfig_rsyncOptions_exclude_pattern', ''),
        'isParallel': str_to_bool(os.environ.get('rsyncConfig_rsyncOptions_parallel_flag', 'False')),
        'parallelThreads': int(os.environ.get('rsyncConfig_rsyncOptions_parallel_threads', 0)),
        'customArgs': os.environ.get('rsyncConfig_rsyncOptions_custom_args', ''),
        'logFilePath': os.environ.get('rsyncConfig_rsyncOptions_log_file_path', ''),
    }


def main():
    try:
        dbg("=== rsync task start ===")
        notifier.notify("STATUS=Starting task…")
        notifier.notify("READY=1")
        notifier.notify("STATUS=Running task…")
        print("Starting rsync script...")
        options = parse_arguments()
        dbg(f"direction={options['direction']} host={options['targetHost']} src={options['localPath']} dest={options['targetPath']}")
        options['localPath'] = normalize_local_source_path(options.get('localPath', ''))
        if not options.get('targetHost'):
            options['targetPath'] = normalize_dest_path_for_file_copy(options.get('targetPath', ''))
            
        execute_rsync(options)
        notifier.notify("STATUS=Finishing up…")
        dbg("=== rsync task completed ===")
    except SystemExit:
        raise
    except Exception as e:
        tb = traceback.format_exc()
        dbg(f"FATAL: {tb}")
        print(f"FATAL: {e}", file=sys.stderr)
        print(tb, file=sys.stderr)
        notifier.notify(f"STATUS=Rsync task failed: {e}")
        sys.exit(1)


if __name__ == '__main__':
    # Exit 2 marks unsupported parallel-mode configurations, which retrying cannot fix.
    run_with_retry_policy(main, permanent_exit_codes=(2,), unit_prefix="houston_scheduler_RsyncTask_")
