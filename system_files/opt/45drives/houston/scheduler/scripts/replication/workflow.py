"""Phase-oriented ZFS replication workflow."""

import datetime
import getpass
import os
import re
import shlex
import subprocess
import sys
import time
import traceback

import task_lastrun
from task_concurrency import acquire_host_slot
from zfs_busy import BUSY_HINT, is_dataset_busy
from transfer_summary import format_duration, print_transfer_summary

from .config import as_bool, clamp_mbuffer, clamp_mbuffer_block, get_dest_ports, join_zfs_path
from .context import notifier
from .logging_utils import dbg, dbg_env, dbg_kv, safe_print
from .models import ReplicationRun
from .notifications import send_houston_notification
from .planner import (
    ExtraArgsError,
    build_zfs_send_args,
    canonical_send_flags,
    check_extra_args_against_task,
    extra_recv_args,
    extra_send_args,
)
from .process import _apply_tcp_tuning, format_bytes, get_transferred_bytes
from .retention import SnapshotDestroyError, destroy_snapshots_with_progress, prune_snapshots_by_retention
from .retry import UNIT_NAME_PREFIX
from .schedules import load_schedule_json, match_current_tier
from .ssh import preflight_ssh
from .snapshots import (
    create_snapshot_local,
    create_snapshot_remote,
    dataset_of_snapshot,
    filter_dataset_snapshots,
    filter_task_snapshots,
    get_local_snapshots,
    get_remote_snapshots,
    get_written_since_snapshot,
    snapshot_exists_on_destination,
    snapshot_suffix,
    tag_received_snapshots,
)
from .state import (
    _clear_one_shot_flags,
    _clear_pending_full_send,
    _read_pending_full_send,
    _write_pending_full_send,
    clear_receive_resume_token,
    get_receive_resume_token,
)
from .ssh import SSH_BASE_OPTS, _SSH_CIPHER, ssh_run_args
from .transfers import (
    resume_receive_pull,
    resume_receive_push,
    send_snapshot_pull,
    send_snapshot_push,
)


def _persist_lastrun(task_name):
    """Persist a last-run marker used by UI fallback status rendering."""
    if not task_name:
        return
    task_lastrun.persist(f'{UNIT_NAME_PREFIX}{task_name}')


def _require_ssh_access(user, host, port):
    """Abort early with an actionable message when SSH is not usable."""
    ok, output = preflight_ssh(user, host, port)
    if ok:
        return
    detail = '\n'.join(
        line for line in (output or '').splitlines()
        if line and not line.startswith('debug')
    ).strip()
    notifier.notify(f'STATUS=SSH connection to {user}@{host} failed.')
    safe_print(f'ERROR: Cannot open a non-interactive SSH session to {user}@{host} (port {port}).')
    if detail:
        safe_print(detail)
    safe_print('Hint: confirm the SSH key for this user is installed on the remote host and that the host and port are reachable.')
    sys.exit(1)


def _initialize_run(ctx: ReplicationRun):
    notifier.notify('STATUS=Starting ZFS replication task…')
    notifier.notify('READY=1')
    if not os.environ.get('HOME'):
        import pwd
        try:
            os.environ['HOME'] = pwd.getpwuid(os.geteuid()).pw_dir
        except KeyError:
            os.environ['HOME'] = '/root'
    dbg('=== task start ===')
    dbg_kv('identity', {'euid': os.geteuid(), 'user': getpass.getuser(), 'cwd': os.getcwd(), 'home': os.environ.get('HOME', ''), 'shell': os.environ.get('SHELL', '')})
    dbg_env()
    _apply_tcp_tuning()
    notifier.notify('STATUS=Planning replication…')
    ctx.taskName = os.environ.get('taskName', '')
    ctx.direction = (os.environ.get('zfsRepConfig_direction', 'push') or 'push').strip().lower()
    if ctx.direction not in ('push', 'pull'):
        ctx.direction = 'push'
    ctx.isRecursiveSnap = as_bool(os.environ.get('zfsRepConfig_sendOptions_recursive_flag'))
    ctx.useCustomName = as_bool(os.environ.get('zfsRepConfig_sendOptions_customName_flag'))
    ctx.customName = os.environ.get('zfsRepConfig_sendOptions_customName', '') if ctx.useCustomName else ''
    ctx.isRaw = as_bool(os.environ.get('zfsRepConfig_sendOptions_raw_flag'))
    ctx.isCompressed = as_bool(os.environ.get('zfsRepConfig_sendOptions_compressed_flag'))
    _include_int_env = os.environ.get('zfsRepConfig_sendOptions_includeIntermediateSnapshots', '').strip().lower()
    if _include_int_env in ('0', 'false', 'no', 'off'):
        ctx.includeIntermediateSnapshots = False
    elif _include_int_env in ('1', 'true', 'yes', 'on'):
        ctx.includeIntermediateSnapshots = True
    else:
        ctx.includeIntermediateSnapshots = None
    ctx.transferMethod = (os.environ.get('zfsRepConfig_sendOptions_transferMethod', '') or '').strip().lower()
    (ctx.sshPort, ctx.dataPort) = get_dest_ports(ctx.transferMethod)
    ctx.allowOverwrite = as_bool(os.environ.get('zfsRepConfig_sendOptions_allowOverwrite'), default=False)
    ctx.autoRecover = as_bool(os.environ.get('zfsRepConfig_sendOptions_autoRecover'), default=True)
    ctx.useExistingDest = as_bool(os.environ.get('zfsRepConfig_sendOptions_useExistingDest'), default=False)
    ctx.forceFullSend = as_bool(os.environ.get('zfsRepConfig_sendOptions_forceFullSend'), default=False)
    ctx.dryRun = as_bool(os.environ.get('zfsRepConfig_sendOptions_dryRun'), default=False)
    ctx.resumeOnly = as_bool(os.environ.get('zfsRepConfig_sendOptions_resumeOnly'), default=False)
    ctx.resumeFailAllowOverwrite = as_bool(os.environ.get('zfsRepConfig_sendOptions_resumeFailAllowOverwrite'), default=False)
    if ctx.taskName and (ctx.forceFullSend or ctx.dryRun or ctx.resumeOnly):
        _clear_one_shot_flags(ctx.taskName)
    try:
        ctx.resumeStallTimeout = int(os.environ.get('zfsRepConfig_sendOptions_resumeStallTimeout', '3600'))
    except (ValueError, TypeError):
        ctx.resumeStallTimeout = 3600
    if ctx.resumeStallTimeout <= 0:
        ctx.resumeStallTimeout = 0
    try:
        _extra_send = extra_send_args()
        _extra_recv = extra_recv_args()
        check_extra_args_against_task(_extra_send, recursive=ctx.isRecursiveSnap, raw=ctx.isRaw, compressed=ctx.isCompressed)
    except ExtraArgsError as e:
        msg = f'Invalid extra zfs arguments in task settings: {e}'
        notifier.notify(f'STATUS={msg}')
        print(msg)
        sys.exit(2)
    if _extra_send or _extra_recv:
        print(f'Extra zfs arguments: send={" ".join(_extra_send) or "(none)"} recv={" ".join(_extra_recv) or "(none)"}')
    ctx.remoteUser = os.environ.get('zfsRepConfig_destDataset_user', 'root')
    ctx.remoteHost = os.environ.get('zfsRepConfig_destDataset_host', '')
    ctx.mBufferSize = os.environ.get('zfsRepConfig_sendOptions_mbufferSize', '1')
    ctx.mBufferUnit = os.environ.get('zfsRepConfig_sendOptions_mbufferUnit', 'G')
    (ctx.mBufferSize, ctx.mBufferUnit) = clamp_mbuffer(ctx.mBufferSize, ctx.mBufferUnit)
    ctx.mBufferBlockSize = os.environ.get('zfsRepConfig_sendOptions_mbufferBlockSize', '256')
    ctx.mBufferBlockUnit = os.environ.get('zfsRepConfig_sendOptions_mbufferBlockUnit', 'k')
    (ctx.mBufferBlockSize, ctx.mBufferBlockUnit) = clamp_mbuffer_block(ctx.mBufferBlockSize, ctx.mBufferBlockUnit)
    ctx.mBufferCallbackHost = os.environ.get('zfsRepConfig_sendOptions_mbufferCallbackHost', '').strip()
    ctx.sourceRetentionTime = os.environ.get('zfsRepConfig_snapshotRetention_source_retentionTime', 0)
    ctx.sourceRetentionUnit = os.environ.get('zfsRepConfig_snapshotRetention_source_retentionUnit', '')
    ctx.destinationRetentionTime = os.environ.get('zfsRepConfig_snapshotRetention_destination_retentionTime', 0)
    ctx.destinationRetentionUnit = os.environ.get('zfsRepConfig_snapshotRetention_destination_retentionUnit', '')
    ctx.tier_idx = None
    schedule_json_path = os.environ.get('scheduleJsonPath', '')
    if not schedule_json_path and ctx.taskName:
        derived_path = f'/etc/systemd/system/houston_scheduler_ZfsReplicationTask_{ctx.taskName}.json'
        if os.path.isfile(derived_path):
            schedule_json_path = derived_path
            dbg(f'scheduleJsonPath not in env; using derived path: {derived_path}')
    ctx.schedule_data = load_schedule_json(schedule_json_path)
    schedule_data = ctx.schedule_data
    if schedule_data and isinstance(schedule_data.get('intervals'), list):
        intervals = schedule_data['intervals']
        if len(intervals) > 1:
            now = datetime.datetime.now()
            ctx.tier_idx = match_current_tier(intervals, now)
            dbg(f'Multi-tier: matched tier {ctx.tier_idx} of {len(intervals)}')
        has_per_interval_retention = any((isinstance(iv.get('retention'), dict) for iv in intervals))
        if has_per_interval_retention:
            interval_to_use = intervals[ctx.tier_idx] if ctx.tier_idx is not None else intervals[0]
            iv_ret = interval_to_use.get('retention', {}) or {}
            src_ret = iv_ret.get('source', {}) or {}
            if src_ret.get('retentionTime', 0) > 0:
                ctx.sourceRetentionTime = src_ret['retentionTime']
                ctx.sourceRetentionUnit = src_ret.get('retentionUnit', ctx.sourceRetentionUnit)
            dst_ret = iv_ret.get('destination', {}) or {}
            if dst_ret.get('retentionTime', 0) > 0:
                ctx.destinationRetentionTime = dst_ret['retentionTime']
                ctx.destinationRetentionUnit = dst_ret.get('retentionUnit', ctx.destinationRetentionUnit)
            dbg_kv('tier_retention', {'tier_idx': ctx.tier_idx, 'sourceRetentionTime': ctx.sourceRetentionTime, 'sourceRetentionUnit': ctx.sourceRetentionUnit, 'destinationRetentionTime': ctx.destinationRetentionTime, 'destinationRetentionUnit': ctx.destinationRetentionUnit})
    manual_marker = f'/run/houston-scheduler-manual/houston_scheduler_ZfsReplicationTask_{ctx.taskName}'
    is_manual_run = os.path.isfile(manual_marker)
    if is_manual_run:
        try:
            os.remove(manual_marker)
        except OSError:
            pass
        dbg('Manual run detected — skipping tier tag')
        ctx.skip_tier_retention = ctx.tier_idx is not None
        ctx.tier_idx = None
    srcPool = os.environ.get('zfsRepConfig_sourceDataset_pool', '')
    srcDs = os.environ.get('zfsRepConfig_sourceDataset_dataset', '')
    dstPool = os.environ.get('zfsRepConfig_destDataset_pool', '')
    dstDs = os.environ.get('zfsRepConfig_destDataset_dataset', '')
    ctx.sourceFilesystem = join_zfs_path(srcPool, srcDs)
    ctx.destFilesystem = join_zfs_path(dstPool, dstDs)
    dbg_kv('config', {'direction': ctx.direction, 'transferMethod': ctx.transferMethod, 'sshPort': ctx.sshPort, 'dataPort': ctx.dataPort, 'remoteUser': ctx.remoteUser, 'remoteHost': ctx.remoteHost, 'sourceFilesystem': ctx.sourceFilesystem, 'destFilesystem': ctx.destFilesystem, 'recursive': ctx.isRecursiveSnap, 'compressed': ctx.isCompressed, 'raw': ctx.isRaw, 'includeIntermediates': ctx.includeIntermediateSnapshots, 'allowOverwrite': ctx.allowOverwrite, 'autoRecover': ctx.autoRecover, 'useExistingDest': ctx.useExistingDest, 'mbuffer': f'{ctx.mBufferSize}{ctx.mBufferUnit}', 'mbuffer_block': f'{ctx.mBufferBlockSize}{ctx.mBufferBlockUnit}', 'mbuffer_callback_host': ctx.mBufferCallbackHost or '(auto)', 'ssh_cipher': _SSH_CIPHER or '(system default)'})
    if not ctx.sourceFilesystem:
        raise RuntimeError('Source dataset is empty (zfsRepConfig_sourceDataset_pool/dataset).')
    if not ctx.destFilesystem:
        raise RuntimeError('Destination dataset is empty (zfsRepConfig_destDataset_pool/dataset).')


def _load_snapshot_inventory(ctx: ReplicationRun):
    if ctx.direction == 'pull':
        if not ctx.remoteHost:
            raise RuntimeError('Pull replication requires Host to be set (remote source).')
        remote_source_fs = ctx.sourceFilesystem
        local_target_fs = ctx.destFilesystem
        if ctx.transferMethod == 'local' or not ctx.transferMethod:
            ctx.transferMethod = 'ssh'
        if ctx.resumeOnly:
            print(f'Checking for resume token on {local_target_fs}…')
            notifier.notify(f'STATUS=Checking for resume token on {local_target_fs}…')
            _resume_token = get_receive_resume_token(local_target_fs)
            if not _resume_token:
                print('RESUME ONLY mode: no resume token found. Nothing to resume.')
                print('The previous transfer either completed successfully or was never started.')
                print('Resume token is only created if a resumable receive was interrupted after data started flowing.')
                notifier.notify('STATUS=Resume failed: no resume token found. The previous transfer likely completed, never started, or was interrupted before receive began.')
                _persist_lastrun(ctx.taskName)
                sys.exit(0)
            print(f'Resume token found on {local_target_fs}. Resuming transfer…')
            notifier.notify(f'STATUS=Resume token found. Resuming transfer to {local_target_fs}…')
            (ok, err, blocked) = _resume_unless_blocked(ctx, local_target_fs, lambda: resume_receive_pull(_resume_token, local_target_fs, remoteHost=ctx.remoteHost, remoteSshPort=ctx.sshPort, remoteUser=ctx.remoteUser, mBufferSize=ctx.mBufferSize, mBufferUnit=ctx.mBufferUnit, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, mbufferCallbackHost=ctx.mBufferCallbackHost))
            if ok:
                print('Resume transfer completed successfully.')
                notifier.notify('STATUS=Resume transfer completed. 100% complete')
                _persist_lastrun(ctx.taskName)
                print_transfer_summary('SUCCESS', ctx.run_start_time, bytes_transferred=get_transferred_bytes(), extra_lines=_resume_only_extra_lines(ctx))
                sys.exit(0)
            else:
                print(f'Resume transfer failed: {err}')
                notifier.notify(f'STATUS=Resume transfer failed: {err}')
                hint = '' if blocked else _explain_generic_recv_error(ctx, local_target_fs, err)
                if hint:
                    print(hint)
                _persist_lastrun(ctx.taskName)
                print_transfer_summary('FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(), extra_lines=_resume_only_extra_lines(ctx))
                sys.exit(2 if blocked else 1)
        dbg(f"EUID={os.geteuid()} USER={getpass.getuser()} HOME={os.environ.get('HOME')}")
        dbg(f'remoteUser={ctx.remoteUser} remoteHost={ctx.remoteHost} sshPort={ctx.sshPort}')
        _require_ssh_access(ctx.remoteUser, ctx.remoteHost, ctx.sshPort)
        print(f'Fetching remote source snapshots from {ctx.remoteUser}@{ctx.remoteHost}:{remote_source_fs}…')
        notifier.notify(f'STATUS=Fetching remote source snapshots from {ctx.remoteUser}@{ctx.remoteHost}:{remote_source_fs}…')
        ctx.sourceSnapshots = get_remote_snapshots(ctx.remoteUser, ctx.remoteHost, ctx.sshPort, remote_source_fs) or []
        ctx.sourceSnapshots.sort(key=lambda x: x.order_key)
        print(f'Fetching local destination snapshots for {local_target_fs}…')
        notifier.notify(f'STATUS=Fetching local destination snapshots for {local_target_fs}…')
        ctx.destinationSnapshots = get_local_snapshots(local_target_fs)
        dbg(f"sourceSnapshots count={(len(ctx.sourceSnapshots) if ctx.sourceSnapshots is not None else 'None')}")
        dbg(f"destSnapshots state={('None' if ctx.destinationSnapshots is None else len(ctx.destinationSnapshots))}")
        if ctx.sourceSnapshots:
            dbg(f'sourceSnapshots newest={ctx.sourceSnapshots[-1].name} oldest={ctx.sourceSnapshots[0].name}')
        if ctx.destinationSnapshots:
            dbg(f'destSnapshots newest={ctx.destinationSnapshots[-1].name} oldest={ctx.destinationSnapshots[0].name}')
    else:
        local_source_fs = ctx.sourceFilesystem
        target_fs = ctx.destFilesystem
        if ctx.transferMethod == 'ssh' and (not ctx.remoteHost):
            ctx.transferMethod = 'local'
        if ctx.resumeOnly:
            if ctx.remoteHost:
                print(f'Checking for resume token on {ctx.remoteUser}@{ctx.remoteHost}:{target_fs}…')
                notifier.notify(f'STATUS=Checking for resume token on {ctx.remoteUser}@{ctx.remoteHost}:{target_fs}…')
                _resume_token = get_receive_resume_token(target_fs, ctx.remoteUser, ctx.remoteHost, ctx.sshPort)
            else:
                print(f'Checking for resume token on {target_fs}…')
                notifier.notify(f'STATUS=Checking for resume token on {target_fs}…')
                _resume_token = get_receive_resume_token(target_fs)
            if not _resume_token:
                print('RESUME ONLY mode: no resume token found. Nothing to resume.')
                print('The previous transfer either completed successfully or was never started.')
                print('Resume token is only created if a resumable receive was interrupted after data started flowing.')
                notifier.notify('STATUS=Resume failed: no resume token found. The previous transfer likely completed, never started, or was interrupted before receive began.')
                _persist_lastrun(ctx.taskName)
                sys.exit(0)
            print(f'Resume token found on {target_fs}. Resuming transfer…')
            notifier.notify(f'STATUS=Resume token found. Resuming transfer to {target_fs}…')
            (ok, err, blocked) = _resume_unless_blocked(ctx, target_fs, lambda: resume_receive_push(_resume_token, target_fs, recvHost=ctx.remoteHost or '', recvSshPort=ctx.sshPort, recvHostUser=ctx.remoteUser, mBufferSize=ctx.mBufferSize, mBufferUnit=ctx.mBufferUnit, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout))
            if ok:
                print('Resume transfer completed successfully.')
                notifier.notify('STATUS=Resume transfer completed. 100% complete')
                _persist_lastrun(ctx.taskName)
                print_transfer_summary('SUCCESS', ctx.run_start_time, bytes_transferred=get_transferred_bytes(), extra_lines=_resume_only_extra_lines(ctx))
                sys.exit(0)
            else:
                print(f'Resume transfer failed: {err}')
                notifier.notify(f'STATUS=Resume transfer failed: {err}')
                hint = '' if blocked else _explain_generic_recv_error(ctx, target_fs, err)
                if hint:
                    print(hint)
                _persist_lastrun(ctx.taskName)
                print_transfer_summary('FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(), extra_lines=_resume_only_extra_lines(ctx))
                sys.exit(2 if blocked else 1)
        if ctx.remoteHost:
            dbg(f"EUID={os.geteuid()} USER={getpass.getuser()} HOME={os.environ.get('HOME')}")
            dbg(f'remoteUser={ctx.remoteUser} remoteHost={ctx.remoteHost} sshPort={ctx.sshPort}')
            _require_ssh_access(ctx.remoteUser, ctx.remoteHost, ctx.sshPort)
        print(f'Fetching local source snapshots for {local_source_fs}…')
        notifier.notify(f'STATUS=Fetching local source snapshots for {local_source_fs}…')
        ctx.sourceSnapshots = get_local_snapshots(local_source_fs) or []
        ctx.sourceSnapshots.sort(key=lambda x: x.order_key)
        if ctx.remoteHost and ctx.remoteUser:
            print(f'Fetching remote destination snapshots from {ctx.remoteUser}@{ctx.remoteHost}:{target_fs}…')
            notifier.notify(f'STATUS=Fetching remote destination snapshots from {ctx.remoteUser}@{ctx.remoteHost}:{target_fs}…')
            ctx.destinationSnapshots = get_remote_snapshots(ctx.remoteUser, ctx.remoteHost, ctx.sshPort, target_fs)
        else:
            print(f'Fetching local destination snapshots for {target_fs}…')
            notifier.notify(f'STATUS=Fetching local destination snapshots for {target_fs}…')
            ctx.destinationSnapshots = get_local_snapshots(target_fs)
    ctx.forceOverwrite = False
    ctx.incrementalSnapName = ''


def _recover_pending_full_send(ctx: ReplicationRun):
    ctx.pending_state = _read_pending_full_send(ctx.taskName)
    if ctx.pending_state:
        pending_snap = ctx.pending_state.get('snapshot', '')
        pending_dest = ctx.pending_state.get('destFilesystem', '')
        pending_src = ctx.pending_state.get('sourceFilesystem', '')
        pending_dir = ctx.pending_state.get('direction', '')
        print(f"Pending full send detected: {pending_snap} → {pending_dest} (started {ctx.pending_state.get('startedAt', '?')})")
        dbg(f'Pending full send state: {ctx.pending_state}')
        config_matches = pending_dest == ctx.destFilesystem and pending_src == ctx.sourceFilesystem and (pending_dir == ctx.direction)
        if not config_matches:
            print(f'Pending full send state does not match current task config (state: {pending_src}→{pending_dest} {pending_dir}, config: {ctx.sourceFilesystem}→{ctx.destFilesystem} {ctx.direction}). Discarding stale state.')
            _clear_pending_full_send(ctx.taskName)
            ctx.pending_state = None
        elif not pending_snap:
            print('Pending full send state has no snapshot name. Discarding.')
            _clear_pending_full_send(ctx.taskName)
            ctx.pending_state = None
    if ctx.pending_state:
        pending_suffix = snapshot_suffix(pending_snap)
        if ctx.direction == 'pull':
            (exists, _) = snapshot_exists_on_destination(pending_dest, pending_suffix, remote_user=None, remote_host=None, remote_port=ctx.sshPort)
        else:
            (exists, _) = snapshot_exists_on_destination(pending_dest, pending_suffix, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
        if exists:
            print(f'Pending full send snapshot {pending_snap} found on destination — full send completed.')
            _clear_pending_full_send(ctx.taskName)
            ctx.pending_state = None
        else:
            print(f'Pending full send snapshot NOT found on destination — full send still incomplete.')
            if ctx.direction == 'pull':
                _token = get_receive_resume_token(ctx.destFilesystem)
            else:
                _token = get_receive_resume_token(ctx.destFilesystem, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
            if _token:
                msg = f'Resume token found for pending full send to {ctx.destFilesystem}. Resuming…'
                notifier.notify(f'STATUS={msg}')
                print(msg)
                if ctx.direction == 'pull':
                    (ok, err, blocked) = _resume_unless_blocked(ctx, ctx.destFilesystem, lambda: resume_receive_pull(resume_token=_token, localRecvFs=ctx.destFilesystem, remoteHost=ctx.remoteHost, remoteSshPort=ctx.sshPort, remoteUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, mbufferCallbackHost=ctx.mBufferCallbackHost))
                else:
                    (ok, err, blocked) = _resume_unless_blocked(ctx, ctx.destFilesystem, lambda: resume_receive_push(resume_token=_token, recvName=ctx.destFilesystem, recvHost=ctx.remoteHost, recvSshPort=ctx.sshPort, recvHostUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, transferMethod=ctx.transferMethod if ctx.transferMethod else 'ssh', recvDataPort=ctx.dataPort, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout))
                if ok:
                    if ctx.direction == 'pull':
                        (exists2, _) = snapshot_exists_on_destination(pending_dest, pending_suffix, remote_user=None, remote_host=None, remote_port=ctx.sshPort)
                    else:
                        (exists2, _) = snapshot_exists_on_destination(pending_dest, pending_suffix, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
                    if exists2:
                        print(f'Resume completed and snapshot {pending_snap} verified on destination.')
                        _clear_pending_full_send(ctx.taskName)
                        ctx.pending_state = None
                        # The inventory was captured before the resumed receive committed its
                        # snapshot. Refresh both sides so the normal planner can select that
                        # snapshot as its incremental base instead of mistaking the populated
                        # destination for an existing dataset with no snapshots.
                        _load_snapshot_inventory(ctx)
                    else:
                        print(f'Resume completed but snapshot still missing — resume token was stale/partial.')
                        print('Will redo full send with the original snapshot.')
                        if ctx.direction == 'pull':
                            clear_receive_resume_token(ctx.destFilesystem)
                        else:
                            clear_receive_resume_token(ctx.destFilesystem, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
                else:
                    if not (ctx.resumeFailAllowOverwrite or ctx.forceFullSend):
                        # Clearing a full send's token discards everything received so far.
                        keep_msg = (
                            f'Resume of the interrupted full send to {ctx.destFilesystem} failed: {err}. '
                            'The resume token was kept, so the next run will resume from where it stopped. '
                            "Enable 'On resume failure, clear token and continue' to restart the full send instead."
                        )
                        notifier.notify(f'STATUS={keep_msg}')
                        print(keep_msg)
                        send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_resume_failed', 'subject': 'ZFS Replication Resume Failed', 'email_message': keep_msg, 'fileSystem': ctx.destFilesystem, 'snapShot': pending_snap, 'replicationDestination': ctx.destFilesystem, 'severity': 'warning', 'errors': f'{_token} | {err}'})
                        print_transfer_summary(
                            'FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
                            extra_lines=_resume_only_extra_lines(ctx),
                        )
                        sys.exit(1 if _is_transient_resume_failure(err) else 2)
                    print(f'Resume failed: {err}. Will redo full send.')
                    if ctx.direction == 'pull':
                        clear_receive_resume_token(ctx.destFilesystem)
                    else:
                        clear_receive_resume_token(ctx.destFilesystem, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
            else:
                print('No resume token found. Will redo full send with the original snapshot.')
            if ctx.pending_state:
                if ctx.direction == 'pull':
                    src_snaps = get_remote_snapshots(ctx.remoteUser, ctx.remoteHost, ctx.sshPort, pending_src) or []
                else:
                    src_snaps = get_local_snapshots(pending_src) or []
                src_snap_names = {s.name for s in src_snaps}
                if pending_snap in src_snap_names:
                    print(f'Original source snapshot {pending_snap} still exists. Resending full…')
                    notifier.notify(f'STATUS=Resending full: {pending_snap} → {ctx.destFilesystem}…')
                    if ctx.direction == 'pull':
                        dest_snaps_now = get_local_snapshots(ctx.destFilesystem)
                    elif ctx.remoteHost:
                        dest_snaps_now = get_remote_snapshots(ctx.remoteUser, ctx.remoteHost, ctx.sshPort, ctx.destFilesystem)
                    else:
                        dest_snaps_now = get_local_snapshots(ctx.destFilesystem)
                    if dest_snaps_now:
                        if not (ctx.allowOverwrite or ctx.forceFullSend):
                            print(f'Resending the interrupted full send would destroy {len(dest_snaps_now)} existing snapshot(s) on {ctx.destFilesystem}.')
                            print('Enable Allow Overwrite or Force Full Resync to authorise that, or clear the destination manually.')
                            sys.exit(2)
                        if ctx.direction == 'pull' or not ctx.remoteHost:
                            destroy_snapshots_with_progress(dest_snaps_now, ctx.destFilesystem, reason='for full resend')
                        else:
                            destroy_snapshots_with_progress(dest_snaps_now, ctx.destFilesystem, remote_user=ctx.remoteUser, remote_host=ctx.remoteHost, ssh_port=ctx.sshPort, reason='for full resend')
                    if ctx.direction == 'pull':
                        send_snapshot_pull(remoteSnapName=pending_snap, localRecvFs=ctx.destFilesystem, remoteBaseSnapName='', compressed=ctx.isCompressed, raw=ctx.isRaw, remoteHost=ctx.remoteHost, remoteSshPort=ctx.sshPort, remoteUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, forceOverwrite=True, recursive=ctx.isRecursiveSnap, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, include_intermediates=ctx.includeIntermediateSnapshots)
                    else:
                        send_snapshot_push(pending_snap, ctx.destFilesystem, '', ctx.isCompressed, ctx.isRaw, ctx.remoteHost, ctx.sshPort, ctx.remoteUser, str(ctx.mBufferSize), ctx.mBufferUnit, True, ctx.transferMethod, recursive=ctx.isRecursiveSnap, recvDataPort=ctx.dataPort, include_intermediates=ctx.includeIntermediateSnapshots)
                    _clear_pending_full_send(ctx.taskName)
                    notifier.notify('STATUS=ZFS replication task completed (full resend). 100% complete')
                    _persist_lastrun(ctx.taskName)
                    ctx.newSnap = pending_snap
                    print_transfer_summary(
                        'SUCCESS', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
                        extra_lines=_wait_extra_line(ctx) + [
                            'Send Type: Full (resend after interrupted full send)',
                            f'Direction: {"Pull" if ctx.direction == "pull" else "Push"}',
                            f'Snapshot: {snapshot_suffix(pending_snap)}',
                        ],
                    )
                    return True
                else:
                    print(f'Original source snapshot {pending_snap} no longer exists.')
                    print('Cannot resume the interrupted full send. Clearing state and starting fresh.')
                    _clear_pending_full_send(ctx.taskName)
                    ctx.pending_state = None
    return False


def _is_transient_resume_failure(error):
    error_text = str(error).lower()
    transient_markers = (
        'stalled',
        'timed out',
        'timeout',
        'did not finish within',
        'did not exit within',
        'did not drain within',
        'connection reset',
        'connection refused',
        'connection aborted',
        'connection closed',
        'broken pipe',
        'network is unreachable',
        'no route to host',
        'temporary failure',
    )
    return any(marker in error_text for marker in transient_markers)


def _finish_successful_resume(ctx: ReplicationRun):
    """Return True to end the run, False to fall through to the normal send path."""
    _persist_lastrun(ctx.taskName)
    if ctx.resumeOnly:
        notifier.notify('STATUS=Resume transfer completed. 100% complete')
        print('Resume transfer completed successfully.')
        print_transfer_summary('SUCCESS', ctx.run_start_time, bytes_transferred=get_transferred_bytes(), extra_lines=_resume_only_extra_lines(ctx))
        return True
    msg = 'Resume completed; continuing with the rest of this replication run.'
    notifier.notify(f'STATUS={msg}')
    print(msg)
    ctx.resumed_mid_run = True
    # The inventory was read before the resume committed its snapshot, so it is now stale.
    _load_snapshot_inventory(ctx)
    return False


def _dest_remote_kwargs(ctx: ReplicationRun):
    """Remote connection kwargs for resume-token helpers; empty when the destination is local (pull)."""
    if ctx.direction == 'pull':
        return {}
    return {'remote_user': ctx.remoteUser if ctx.remoteHost else None, 'remote_host': ctx.remoteHost if ctx.remoteHost else None, 'remote_port': ctx.sshPort}


def _handle_failed_interrupted_resume(ctx: ReplicationRun, resume_token, err, explained=False):
    """Clear the token and let the run continue, or stop it; a kept token makes a normal send fail anyway."""
    dest_remote = _dest_remote_kwargs(ctx)
    err_lower = (err or '').lower()
    needs_overwrite = 'destination exists' in err_lower or 'must specify -f' in err_lower
    if needs_overwrite and (not ctx.allowOverwrite):
        hard_msg = f'Resume failed for {ctx.destFilesystem}: destination requires rollback (-F) but Allow Overwrite is not enabled. Enable Allow Overwrite or manually clear the destination state.'
        notifier.notify(f'STATUS={hard_msg}')
        print(hard_msg)
        sys.exit(2)
    if ctx.resumeFailAllowOverwrite or needs_overwrite:
        msg = f'Resume attempt failed for {ctx.destFilesystem}; clearing resume token and continuing with normal replication.'
        notifier.notify(f'STATUS={msg}')
        print(msg)
        (cleared, clear_err) = clear_receive_resume_token(ctx.destFilesystem, **dest_remote)
        if not cleared:
            fail_msg = f'Failed to clear resume token for {ctx.destFilesystem}: {clear_err}'
            notifier.notify(f'STATUS={fail_msg}')
            print(fail_msg)
            # Transient (busy dataset / network); exit 1 keeps the bounded retry budget.
            sys.exit(1)
        if needs_overwrite:
            ctx.forceOverwrite = True
        warn_msg = f'Resume attempt failed for {ctx.destFilesystem}. Continuing with normal replication.'
        send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_resume_failed', 'subject': 'ZFS Replication Resume Failed', 'email_message': f'{warn_msg} Token: {resume_token}. Error: {err}', 'fileSystem': ctx.destFilesystem, 'snapShot': '', 'replicationDestination': ctx.destFilesystem, 'severity': 'warning', 'errors': f'{resume_token} | {err}'})
        return
    if 'modified since' in err_lower or 'has been modified' in err_lower:
        hard_msg = 'Resume failed because destination was modified since the most recent snapshot. Refusing to continue with normal replication.'
        notifier.notify(f'STATUS={hard_msg}')
        print(hard_msg)
        sys.exit(2)
    # While the token exists ZFS refuses any other receive into the dataset, so a normal send would only fail
    # with "contains partially-complete state" and spend a retry.
    detail = (err or 'unknown error').strip().rstrip('.')
    hint = '' if explained else _explain_generic_recv_error(ctx, ctx.destFilesystem, err)
    keep_msg = (
        f'Could not resume the interrupted transfer to {ctx.destFilesystem}: {detail}. '
        + (f'{hint} ' if hint else '')
        + 'The resume token was kept, so the next run will try to resume again.'
    )
    # Clearing the token cannot help while foreign destination snapshots remain: the planner refuses them next.
    if not explained:
        keep_msg += " Enable 'On resume failure, clear token and continue' to discard the partial transfer and send again instead."
    notifier.notify(f'STATUS={keep_msg}')
    print(keep_msg)
    send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_resume_failed', 'subject': 'ZFS Replication Resume Failed', 'email_message': f'{keep_msg} Token: {resume_token}', 'fileSystem': ctx.destFilesystem, 'snapShot': '', 'replicationDestination': ctx.destFilesystem, 'severity': 'warning', 'errors': f'{resume_token} | {err}'})
    print_transfer_summary(
        'FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
        extra_lines=_resume_only_extra_lines(ctx),
    )
    retryable = (not explained) and (_is_transient_resume_failure(err) or is_dataset_busy(err))
    sys.exit(1 if retryable else 2)


def _resume_interrupted_receive(ctx: ReplicationRun):
    if not ctx.pending_state:
        resume_token = get_receive_resume_token(ctx.destFilesystem, **_dest_remote_kwargs(ctx))
        if resume_token:
            msg = f'Found resume token on destination {ctx.destFilesystem}. Attempting to resume receive.'
            notifier.notify(f'STATUS={msg}')
            print(msg)
            if ctx.direction == 'pull':
                resume = lambda: resume_receive_pull(resume_token=resume_token, localRecvFs=ctx.destFilesystem, remoteHost=ctx.remoteHost, remoteSshPort=ctx.sshPort, remoteUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, mbufferCallbackHost=ctx.mBufferCallbackHost)
            else:
                resume = lambda: resume_receive_push(resume_token=resume_token, recvName=ctx.destFilesystem, recvHost=ctx.remoteHost, recvSshPort=ctx.sshPort, recvHostUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, transferMethod=ctx.transferMethod if ctx.transferMethod else 'ssh', recvDataPort=ctx.dataPort, forceOverwrite=True, stall_timeout=ctx.resumeStallTimeout)
            (ok, err, blocked) = _resume_unless_blocked(ctx, ctx.destFilesystem, resume)
            if ok:
                return _finish_successful_resume(ctx)
            _handle_failed_interrupted_resume(ctx, resume_token, err, explained=blocked)
    if ctx.resumeOnly:
        print('RESUME ONLY mode: resume was attempted but did not complete successfully.')
        print('Run a normal replication (Run Now) to continue, or try Resume Transfer again.')
        sys.exit(1)
    return False


def _announce_dry_run(ctx: ReplicationRun):
    if ctx.dryRun:
        print('\n=== DRY RUN MODE ===')
        print('No snapshots will be created and no data will be transferred.\n')


def _group_snaps_by_relative_dataset(snaps, root):
    """Key snapshots by dataset path relative to root so source and destination trees line up."""
    grouped = {}
    prefix = f'{root}/'
    for snap in snaps or []:
        dataset = dataset_of_snapshot(snap.name)
        if dataset == root:
            rel = ''
        elif dataset.startswith(prefix):
            rel = dataset[len(prefix):]
        else:
            continue
        grouped.setdefault(rel, []).append(snap)
    return grouped


def _dataset_missing_base(src_groups, dst_groups, base_suffix):
    """Return the first replicated dataset whose destination cannot use base_suffix as an incremental base."""
    for rel, src_snaps in (src_groups or {}).items():
        if not any(snapshot_suffix(s.name) == base_suffix for s in src_snaps):
            # Created after the base snapshot, so the stream carries this dataset in full.
            continue
        dst_snaps = dst_groups.get(rel)
        if not dst_snaps or not any(snapshot_suffix(s.name) == base_suffix for s in dst_snaps):
            return rel or '(root)'
    return None


def _datasets_ahead_of_base(src_groups, dst_groups, base_suffix):
    """Return replicated datasets holding snapshots newer than the incremental base."""
    ahead = []
    for rel, dst_snaps in dst_groups.items():
        if rel not in src_groups:
            continue
        ordered = sorted(dst_snaps, key=lambda s: s.order_key)
        idx = next((i for (i, s) in enumerate(ordered) if snapshot_suffix(s.name) == base_suffix), -1)
        if 0 <= idx < len(ordered) - 1:
            ahead.append(rel or '(root)')
    return sorted(ahead)


def _snaps_ahead_of_base(src_groups, dst_groups, base_suffix):
    """Destination snapshots newer than the incremental base, keyed by relative dataset."""
    ahead = {}
    for rel, dst_snaps in dst_groups.items():
        if rel not in src_groups:
            continue
        ordered = sorted(dst_snaps, key=lambda s: s.order_key)
        idx = next((i for (i, s) in enumerate(ordered) if snapshot_suffix(s.name) == base_suffix), -1)
        if 0 <= idx < len(ordered) - 1:
            ahead[rel] = ordered[idx + 1:]
    return ahead


def _relative_dataset_names(names, root):
    """Dataset paths below root, relative to it; the root itself is dropped."""
    prefix = f'{root}/'
    return {n[len(prefix):] for n in (names or []) if n.startswith(prefix)}


def _destination_only_datasets(ctx: ReplicationRun):
    """Datasets living under the destination root but not the source root, or None if unreadable.

    Listed from zfs rather than derived from the snapshot inventory: a child whose snapshots
    have all been pruned still exists, and a destination child that never had one is exactly
    the case a recursive `zfs receive -F` would destroy.
    """
    src = _side_list(ctx, 'source', ctx.sourceFilesystem, 'filesystem,volume')
    dst = _side_list(ctx, 'dest', ctx.destFilesystem, 'filesystem,volume')
    if src is None or dst is None:
        return None
    return sorted(_relative_dataset_names(dst, ctx.destFilesystem) - _relative_dataset_names(src, ctx.sourceFilesystem))


def _dest_mount_layout(ctx: ReplicationRun):
    """Map each filesystem in the destination tree to its mountpoint and canmount, or None if unreadable."""
    args = ['zfs', 'get', '-H', '-r', '-t', 'filesystem', '-o', 'name,property,value', 'mountpoint,canmount', ctx.destFilesystem]
    try:
        p = _dest_run(ctx, args, timeout=120)
    except Exception as e:
        dbg(f'could not read mountpoints under {ctx.destFilesystem}: {e}')
        return None
    if p.returncode != 0:
        dbg(f'zfs get mountpoint,canmount {ctx.destFilesystem} rc={p.returncode}')
        return None
    out = p.stdout.decode(errors='replace') if isinstance(p.stdout, bytes) else (p.stdout or '')
    layout = {}
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) == 3:
            layout.setdefault(parts[0], {})[parts[1]] = parts[2]
    return layout


def _mounts_inside_replicated_tree(ctx: ReplicationRun):
    """Destination-only datasets whose mount folder lives inside a replicated dataset, or None if unreadable.

    Each receive replaces the replicated dataset's contents with the source's, which has no folder
    for them, and mounting them again (after a reboot, for instance) recreates it. ZFS counts that as
    a change, so the next incremental receive into that dataset is refused.
    Returns [(dataset, mountpoint, host_dataset, suggested_mountpoint)].
    """
    extra = _destination_only_datasets(ctx)
    if not extra:
        return extra
    layout = _dest_mount_layout(ctx)
    if layout is None:
        return None
    root = ctx.destFilesystem
    extra_names = {f'{root}/{rel}' for rel in extra}

    def mounted_at(name):
        props = layout.get(name, {})
        mountpoint = props.get('mountpoint', '')
        if props.get('canmount') == 'off' or not mountpoint.startswith('/'):
            return None
        return mountpoint.rstrip('/') or '/'

    root_mp = mounted_at(root)
    local_base = f'{root_mp}-local' if root_mp and root_mp != '/' else '/' + root.replace('/', '-') + '-local'
    hazards = []
    for name in sorted(extra_names):
        mountpoint = mounted_at(name)
        if not mountpoint:
            continue
        host, host_mp = None, ''
        for other in layout:
            if other == name or other.startswith(f'{name}/'):
                continue
            other_mp = mounted_at(other)
            if not other_mp:
                continue
            prefix = '/' if other_mp == '/' else f'{other_mp}/'
            if mountpoint.startswith(prefix) and len(other_mp) > len(host_mp):
                host, host_mp = other, other_mp
        # A destination-only parent keeps its children's folders out of the replicated data.
        if host and host not in extra_names:
            hazards.append((name, mountpoint, host, f'{local_base}/{name[len(root) + 1:]}'))
    return hazards


def _warn_mounts_inside_replicated_tree(ctx: ReplicationRun):
    """Point out destination-only datasets that will break incremental receives once they are remounted."""
    if not ctx.isRecursiveSnap:
        return
    try:
        hazards = _mounts_inside_replicated_tree(ctx)
    except Exception as e:
        dbg(f'mount layout check failed: {e}')
        return
    if not hazards:
        return
    lines = [f'WARNING: {len(hazards)} dataset(s) that exist only on the destination are mounted inside replicated datasets:']
    lines += [f'  {name} at {mountpoint} (its folder lives in {host})' for name, mountpoint, host, _ in hazards[:10]]
    if len(hazards) > 10:
        lines.append(f'  … and {len(hazards) - 10} more')
    lines.append('Each receive removes those folders, and mounting the datasets again (for example after a reboot) recreates '
                 'them. ZFS counts that as a change and refuses incremental receives until it is undone.')
    lines.append('Move them outside the replicated tree, for example:')
    lines += [f'  zfs set mountpoint={suggested} {name}' for name, _, _, suggested in hazards[:10]]
    lines.append(f'Setting readonly=on on {ctx.destFilesystem} also stops anything else from changing the backup; receives still work.')
    print('\n'.join(lines))
    notifier.notify(f'STATUS=Warning: {len(hazards)} destination-only dataset(s) are mounted inside the replicated tree; see the task log.')


def _replicated_dest_changes(ctx: ReplicationRun):
    """Replicated destination datasets changed after their newest snapshot, or None if unreadable.

    ZFS refuses an incremental receive without -F into any of them, so retrying cannot succeed.
    Returns [(dataset, bytes_written, newest_snapshot)].
    """
    args = ['zfs', 'get', '-H', '-p', '-o', 'name,value']
    if ctx.isRecursiveSnap:
        args += ['-r', '-t', 'filesystem,volume']
    args += ['written', ctx.destFilesystem]
    try:
        p = _dest_run(ctx, args, timeout=120)
    except Exception as e:
        dbg(f'could not read written under {ctx.destFilesystem}: {e}')
        return None
    if p.returncode != 0:
        dbg(f'zfs get written {ctx.destFilesystem} rc={p.returncode}')
        return None
    out = p.stdout.decode(errors='replace') if isinstance(p.stdout, bytes) else (p.stdout or '')
    root = ctx.destFilesystem
    src_groups = _group_snaps_by_relative_dataset(ctx.sourceSnapshots, ctx.sourceFilesystem)
    dst_groups = _group_snaps_by_relative_dataset(ctx.destinationSnapshots, root)
    changed = []
    for line in out.splitlines():
        name, _, value = line.partition('\t')
        name = name.strip()
        try:
            amount = int(value.strip())
        except ValueError:
            continue
        if amount <= 0 or '%' in name:
            continue
        if name == root:
            rel = ''
        elif name.startswith(f'{root}/'):
            rel = name[len(root) + 1:]
        else:
            continue
        # Datasets the source lacks are never received into, and ones without a snapshot here get a full stream.
        if rel not in src_groups or not dst_groups.get(rel):
            continue
        newest = max(dst_groups[rel], key=lambda s: s.order_key).name
        changed.append((name, amount, newest))
    dbg(f'replicated destination datasets changed since their newest snapshot: {[(n, a) for n, a, _ in changed[:20]]}')
    return changed


def _retry_would_handle_dest_changes(ctx: ReplicationRun):
    """True when the planner's next attempt rolls these destination changes back on its own (metadata only, Auto-Recover on)."""
    if not ctx.autoRecover:
        return False
    dest_root = sorted(filter_dataset_snapshots(ctx.destinationSnapshots or [], ctx.destFilesystem), key=lambda s: s.order_key)
    return bool(dest_root) and _dest_changes_are_metadata_only(ctx, dest_root[-1].name)


def _modified_destination_lines(ctx: ReplicationRun, changed, during_receive):
    """Explain a destination that changed outside the task, with the commands that fix it."""
    shown = ', '.join(f'{name} ({format_bytes(amount)})' for name, amount, _ in changed[:5])
    if len(changed) > 5:
        shown += f' (+{len(changed) - 5} more)'
    lines = [f'{len(changed)} replicated dataset(s) on the destination changed after their newest snapshot: {shown}.']
    if during_receive:
        lines.append('ZFS refuses an incremental receive into a changed dataset, so retrying cannot succeed until '
                     'those changes are undone. This run will not be retried automatically.')
    hazards = None
    if ctx.isRecursiveSnap:
        try:
            hazards = _mounts_inside_replicated_tree(ctx)
        except Exception as e:
            dbg(f'mount layout check failed: {e}')
    changed_names = {name for name, _, _ in changed}
    related = [h for h in (hazards or []) if h[2] in changed_names]
    if related:
        lines.append('Likely cause: these datasets exist only on the destination and are mounted inside a changed dataset, '
                     'so mounting them (for example after a reboot) recreated their folders there: '
                     + ', '.join(f'{name} at {mountpoint}' for name, mountpoint, _, _ in related[:5]) + '.')
        lines.append('Move them out of the replicated tree first:')
        lines += [f'  zfs set mountpoint={suggested} {name}' for name, _, _, suggested in related[:10]]
    lines.append('Review what changed, and if nothing there is needed, discard it:')
    for name, _, newest in changed[:5]:
        lines.append(f'  zfs diff {newest} {name}')
        lines.append(f'  zfs rollback {newest}')
    lines.append(f'To keep the backup from changing again, make sure nothing writes to it; zfs set readonly=on {ctx.destFilesystem} '
                 'blocks local changes while receives still work.')
    return lines


def _ahead_is_self_inflicted(ctx: ReplicationRun, src_groups, dst_groups, base_suffix):
    """Decide whether rolling the destination back can only cost this task's own copies.

    The destination getting "ahead" is normally self-inflicted: source retention pruned a
    snapshot that had already been replicated, so the backup keeps a state the source no
    longer has. Rolling that back loses nothing the source did not deliberately discard.
    It stops being safe the moment anything on the destination came from somewhere else,
    so an unattributable snapshot, a dataset the source does not have, or any local write
    blocks recovery, and anything that cannot be verified is treated as unsafe.

    Returns (safe, blocking_reason).
    """
    ahead = _snaps_ahead_of_base(src_groups, dst_groups, base_suffix)
    if not ahead:
        return (False, 'there is nothing newer than the shared starting point to roll back')

    for rel, snaps in sorted(ahead.items()):
        owned = {s.guid for s in filter_task_snapshots(snaps, ctx.taskName, custom_name=ctx.customName)}
        foreign = [s.name for s in snaps if s.guid not in owned]
        if foreign:
            return (False, f'{len(foreign)} snapshot(s) there were not created by this task (for example {foreign[0]})')

    if ctx.isRecursiveSnap:
        # A recursive rollback receives a -R stream, which destroys datasets the source lacks.
        extra = _destination_only_datasets(ctx)
        if extra is None:
            return (False, 'the destination layout could not be compared with the source')
        if extra:
            return (False, f'the destination has {len(extra)} dataset(s) that do not exist on the source (for example {extra[0]})')

    dest_root = sorted(dst_groups.get('', []), key=lambda s: s.order_key)
    if not dest_root:
        return (False, 'the destination has no snapshot to measure later changes against')

    latest = dest_root[-1]
    if ctx.direction == 'pull':
        written = get_written_since_snapshot(ctx.destFilesystem, latest.name, recursive=ctx.isRecursiveSnap)
    else:
        written = get_written_since_snapshot(
            ctx.destFilesystem,
            latest.name,
            remote_user=ctx.remoteUser if ctx.remoteHost else None,
            remote_host=ctx.remoteHost if ctx.remoteHost else None,
            remote_port=ctx.sshPort,
            recursive=ctx.isRecursiveSnap,
        )
    if written is None:
        return (False, 'the destination could not be checked for changes made outside this task')
    if written > 0 and not _dest_changes_are_metadata_only(ctx, latest.name):
        return (False, f'the destination holds {format_bytes(written)} of changes written outside this task')

    return (True, '')


def _dest_changes_are_metadata_only(ctx: ReplicationRun, latest_snapshot):
    """True when no file changed on any destination dataset written since latest_snapshot.

    Mounting a dataset received non-raw into encrypted storage makes ZFS build its user/group
    space accounting, which counts as written but changes no file; rolling it back loses nothing.
    Anything that cannot be proven (volumes, unreadable diffs) counts as a real change.
    """
    suffix = snapshot_suffix(latest_snapshot)
    if ctx.isRecursiveSnap:
        args = ['zfs', 'get', '-H', '-p', '-r', '-t', 'filesystem,volume', '-o', 'name,value', f'written@{suffix}', ctx.destFilesystem]
    else:
        args = ['zfs', 'get', '-H', '-p', '-o', 'name,value', f'written@{latest_snapshot}', ctx.destFilesystem]
    try:
        p = _dest_run(ctx, args)
    except Exception as e:
        dbg(f'could not read written@{suffix} under {ctx.destFilesystem}: {e}')
        return False
    if p.returncode != 0:
        return False
    out = p.stdout.decode(errors='replace') if isinstance(p.stdout, bytes) else (p.stdout or '')

    for line in out.splitlines():
        name, _, value = line.partition('\t')
        try:
            if int(value.strip()) <= 0:
                continue
        except ValueError:
            continue
        try:
            d = _dest_run(ctx, ['zfs', 'diff', '-H', f'{name.strip()}@{suffix}'], timeout=300)
        except Exception as e:
            dbg(f'zfs diff {name}@{suffix} failed: {e}')
            return False
        diff = d.stdout.decode(errors='replace') if isinstance(d.stdout, bytes) else (d.stdout or '')
        if d.returncode != 0 or diff.strip():
            dbg(f'{name} changed since {suffix}: rc={d.returncode} first={diff.strip().splitlines()[:1]}')
            return False
    return True


def _handle_unsnapshotted_destination_writes(ctx: ReplicationRun, latest_snapshot, written):
    """Decide how to receive over writes made since the destination's newest snapshot (Allow Overwrite off)."""
    dest = ctx.destFilesystem
    since = snapshot_suffix(latest_snapshot)
    if not _dest_changes_are_metadata_only(ctx, latest_snapshot):
        print(f'{dest} holds {format_bytes(written)} written since {since} that did not come from this task, '
              'and it could not be shown to be ZFS metadata only.')
        print('ZFS refuses an incremental receive into a modified dataset. Undo those changes on the destination, or choose "Always roll back" to discard them.')
        try:
            changed = _replicated_dest_changes(ctx)
        except Exception as e:
            dbg(f'could not list changed destination datasets: {e}')
            changed = None
        if changed:
            print('\n'.join(_modified_destination_lines(ctx, changed, during_receive=False)))
        sys.exit(2)

    explanation = (f'{dest} shows {format_bytes(written)} written since {since}, but no file changed: ZFS recorded its own '
                   'space-accounting metadata when the dataset was mounted (normal for encrypted destinations).')
    if not ctx.autoRecover:
        print(explanation)
        print('"Stop and report" never touches the destination, and ZFS refuses an incremental receive over this metadata.')
        print('Choose "Roll back only what this task created", which discards only that metadata, or add -u to the extra receive arguments so the destination is not mounted.')
        sys.exit(2)
    if ctx.isRecursiveSnap:
        # A recursive rollback receives a -R stream, which destroys datasets the source lacks.
        extra = _destination_only_datasets(ctx)
        if extra is None or extra:
            print(explanation)
            reason = 'could not be compared with the source' if extra is None else f'has {len(extra)} dataset(s) the source lacks (for example {extra[0]})'
            print(f'Rolling it back would also be unsafe because the destination {reason}. Not receiving.')
            sys.exit(2)
    print(explanation)
    print('Receiving with -F, which discards only that metadata.')
    ctx.forceOverwrite = True


def _side_is_remote(ctx: ReplicationRun, side):
    """On a pull the source is the remote host; on a push it is the destination."""
    if not (ctx.remoteHost and ctx.remoteUser):
        return False
    return (ctx.direction == 'pull') == (side == 'source')


def _side_run(ctx: ReplicationRun, side, args, timeout=30):
    """Run a read-only command wherever the given side lives."""
    if not _side_is_remote(ctx, side):
        return subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
        )
    return ssh_run_args(ctx.remoteUser, ctx.remoteHost, ctx.sshPort, args, text=True, timeout=timeout)


def _side_list(ctx: ReplicationRun, side, dataset, list_type):
    """Names of the given zfs type at or below dataset on that side, or None if unreadable."""
    args = ['zfs', 'list', '-H', '-o', 'name', '-t', list_type, '-r', dataset]
    try:
        p = _side_run(ctx, side, args)
    except Exception as e:
        dbg(f'could not list {list_type} under {dataset}: {e}')
        return None
    if p.returncode != 0:
        dbg(f'zfs list -t {list_type} {dataset} rc={p.returncode}')
        return None
    out = p.stdout
    if isinstance(out, bytes):
        out = out.decode(errors='replace')
    return [line.strip() for line in (out or '').splitlines() if line.strip()]


def _dest_run(ctx: ReplicationRun, args, timeout=30):
    """Run a read-only command wherever the destination lives."""
    return _side_run(ctx, 'dest', args, timeout)


def _dataset_property(ctx: ReplicationRun, dataset, prop, timeout=30):
    """Read one zfs property from the destination, wherever the destination lives."""
    args = ['zfs', 'get', '-H', '-p', '-o', 'value', prop, dataset]
    try:
        p = _dest_run(ctx, args, timeout)
    except Exception as e:
        dbg(f'could not read {prop} of {dataset}: {e}')
        return None
    if p.returncode != 0:
        dbg(f'zfs get {prop} {dataset} rc={p.returncode}')
        return None
    out = p.stdout
    if isinstance(out, bytes):
        out = out.decode(errors='replace')
    return (out or '').strip()


def _dest_list(ctx: ReplicationRun, dataset, list_type):
    """Names of the given zfs type at or below the destination, or None if unreadable."""
    return _side_list(ctx, 'dest', dataset, list_type)


# libzfs prints this for any EINVAL from a resumable (-s) receive, not only for real version mismatches.
GENERIC_RECV_EINVAL_MARKER = 'kernel modules must be upgraded'
GENERIC_RECV_EINVAL_HINT = (
    'Despite its wording, this ZFS error does not mean the ZFS versions are incompatible: ZFS reports it '
    'whenever it rejects a resumable receive. A common cause is a snapshot taken on the destination while '
    'a transfer into it was in progress.'
)


def _snapshots_blocking_receive(ctx: ReplicationRun, dest_fs):
    """Destination snapshots taken after a partial receive began, or None if there are none or it cannot be told.

    An incremental receive builds a hidden <dest>/%recv clone of the destination's newest snapshot,
    and ZFS refuses to commit it once the destination has a newer one unless it may roll back (-F).
    The refusal is an EINVAL, which libzfs reports as "kernel modules must be upgraded".
    """
    origin = _dataset_property(ctx, f'{dest_fs}/%recv', 'origin')
    if not origin or '@' not in origin:
        return None
    args = ['zfs', 'list', '-H', '-p', '-o', 'name,createtxg', '-t', 'snapshot', '-d', '1', dest_fs]
    try:
        p = _dest_run(ctx, args)
    except Exception as e:
        dbg(f'could not list snapshots of {dest_fs}: {e}')
        return None
    if p.returncode != 0:
        dbg(f'zfs list snapshots of {dest_fs} rc={p.returncode}')
        return None
    out = p.stdout
    if isinstance(out, bytes):
        out = out.decode(errors='replace')
    snaps = []
    for line in (out or '').splitlines():
        parts = line.strip().split('\t')
        if len(parts) == 2 and parts[1].isdigit():
            snaps.append((int(parts[1]), parts[0]))
    origin_txg = next((txg for (txg, name) in snaps if name == origin), None)
    if origin_txg is None:
        return None
    return [name for (txg, name) in sorted(snaps) if txg > origin_txg] or None


def _blocked_receive_message(dest_fs, blocking):
    shown = ', '.join(blocking[:3])
    if len(blocking) > 3:
        shown += f' (+{len(blocking) - 3} more)'
    return (
        f'{dest_fs} gained {len(blocking)} snapshot(s) while a transfer into it was in progress: {shown}. '
        'ZFS cannot finish a receive once the destination is snapshotted mid-transfer, and reports this as '
        '"kernel modules must be upgraded" even though no upgrade is needed. Stop whatever creates snapshots '
        'on the destination (for example an auto-snapshot tool), then destroy the listed snapshot(s) so the '
        f'next run can resume, or discard the partial transfer with "zfs receive -A {dest_fs}". '
        'With Allow Overwrite enabled, the resume destroys those snapshots itself.'
    )


def _explain_generic_recv_error(ctx: ReplicationRun, dest_fs, err):
    """Actionable explanation for the misleading "kernel modules must be upgraded" receive error, else ''."""
    if GENERIC_RECV_EINVAL_MARKER not in str(err or '').lower():
        return ''
    blocking = _snapshots_blocking_receive(ctx, dest_fs)
    return _blocked_receive_message(dest_fs, blocking) if blocking else GENERIC_RECV_EINVAL_HINT


def _resume_unless_blocked(ctx: ReplicationRun, dest_fs, resume):
    """Run resume() unless destination snapshots guarantee ZFS will reject it after resending everything.

    Token streams use -F to continue an already-started receive; this never grants
    overwrite permission to the normal/full-send planner.
    Returns (ok, err, blocked).
    """
    blocking = None if ctx.allowOverwrite else _snapshots_blocking_receive(ctx, dest_fs)
    if blocking:
        return (False, _blocked_receive_message(dest_fs, blocking), True)
    (ok, err) = resume()
    return (ok, err, False)


def _destination_encrypted(ctx: ReplicationRun):
    """Whether the destination tree, or the dataset it will be created under, is encrypted; None if unreadable."""
    candidate = ctx.destFilesystem
    recursive = True
    while candidate:
        args = ['zfs', 'get', '-H', '-o', 'value', 'encryption'] + (['-r'] if recursive else []) + [candidate]
        try:
            p = _dest_run(ctx, args)
        except Exception as e:
            dbg(f'could not read encryption of {candidate}: {e}')
            return None
        if p.returncode == 0:
            out = p.stdout.decode(errors='replace') if isinstance(p.stdout, bytes) else (p.stdout or '')
            values = {v.strip() for v in out.splitlines() if v.strip()}
            return not values <= {'off', '-'}
        # Missing dataset: a new one inherits encryption from its nearest existing parent.
        candidate = candidate.rpartition('/')[0]
        recursive = False
    return None


def _refuse_embed_into_encrypted_destination(ctx: ReplicationRun):
    if '-e' not in canonical_send_flags(extra_send_args()):
        return
    encrypted = _destination_encrypted(ctx)
    if encrypted is False:
        return
    if encrypted is None:
        msg = f'Could not check whether {ctx.destFilesystem} is encrypted, which -e requires. Not sending.'
        notifier.notify(f'STATUS={msg}')
        print(msg)
        sys.exit(1)
    msg = (f'Extra send argument -e can\'t be used: {ctx.destFilesystem} is encrypted, and ZFS rejects '
           'embedded-data blocks from a non-raw stream into an encrypted dataset. Remove -e from the task.')
    notifier.notify(f'STATUS={msg}')
    print(msg)
    sys.exit(2)


# A dataset that has only just been created still carries a little metadata, so "empty"
# cannot mean literally zero bytes.
EMPTY_DEST_MAX_BYTES = 1024 * 1024


def _destination_is_empty(ctx: ReplicationRun):
    """True only when the destination provably holds nothing worth keeping.

    The caller uses this to decide whether receiving with -F is safe, so every check has to
    pass and anything that cannot be verified counts as occupied. The caller has already
    established that the destination has no snapshots.
    """
    dest = ctx.destFilesystem

    children = _dest_list(ctx, dest, 'filesystem,volume')
    if children is None:
        return False
    children = [name for name in children if name != dest]
    if children:
        dbg(f'{dest} has child datasets ({len(children)}): not empty')
        return False

    # Bookmarks outlive the snapshots they were made from, so they are real state to lose.
    bookmarks = _dest_list(ctx, dest, 'bookmark')
    if bookmarks is None:
        return False
    if bookmarks:
        dbg(f'{dest} has bookmarks ({len(bookmarks)}): not empty')
        return False

    token = _dataset_property(ctx, dest, 'receive_resume_token')
    partial = bool(token) and token != '-'
    if partial:
        dbg(f'{dest} carries a receive_resume_token: an interrupted receive of ours')

    written = _dataset_property(ctx, dest, 'usedbydataset')
    if written is None:
        return False
    try:
        used = int(written)
    except (TypeError, ValueError):
        dbg(f'unexpected usedbydataset value: {written}')
        return False
    if not partial:
        # A partial receive parks its data in a hidden child clone, so children only count
        # towards "occupied" when there is no receive in flight.
        child_bytes = _dataset_property(ctx, dest, 'usedbychildren')
        if child_bytes is None:
            return False
        try:
            used += int(child_bytes)
        except (TypeError, ValueError):
            dbg(f'unexpected usedbychildren value: {child_bytes}')
            return False
    dbg(f'{dest} holds {used} bytes (threshold {EMPTY_DEST_MAX_BYTES})')
    if used > EMPTY_DEST_MAX_BYTES:
        return False

    # Byte counts alone cannot rule out a pile of tiny files, so when the dataset is mounted
    # the directory listing is the authority.
    mounted = _dataset_property(ctx, dest, 'mounted')
    mountpoint = _dataset_property(ctx, dest, 'mountpoint')
    if mounted == 'yes' and mountpoint and mountpoint.startswith('/'):
        try:
            p = _dest_run(ctx, ['ls', '-A', '--', mountpoint])
        except Exception as e:
            dbg(f'could not list {mountpoint}: {e}')
            return False
        if p.returncode != 0:
            dbg(f'ls {mountpoint} rc={p.returncode}')
            return False
        out = p.stdout
        if isinstance(out, bytes):
            out = out.decode(errors='replace')
        entries = [line.strip() for line in (out or '').splitlines() if line.strip()]
        if entries:
            dbg(f'{mountpoint} contains {len(entries)} entries: not empty')
            return False
        dbg(f'{mountpoint} is an empty directory')
    return True


def _plan_send(ctx: ReplicationRun):
    if ctx.destinationSnapshots is None:
        print('Destination dataset does not exist. Will create it via full receive (no -F).')
        ctx.forceOverwrite = False
    elif not ctx.destinationSnapshots:
        print(f'Destination {ctx.destFilesystem} exists but has no snapshots.')
        if ctx.useExistingDest and (ctx.allowOverwrite or ctx.forceFullSend):
            print('Using existing destination with overwrite: full send with -F into existing dataset.')
            ctx.forceOverwrite = True
        elif _destination_is_empty(ctx):
            # A full receive into any existing dataset needs -F, but -F only rolls back to the
            # most recent snapshot. With no snapshots and nothing stored, there is nothing to
            # roll back or lose, so requiring "Allow Overwrite" protects nothing and dead-ends
            # a destination the setup wizard just created.
            print(f'{ctx.destFilesystem} exists but is verifiably empty: full send with -F into existing dataset.')
            ctx.forceOverwrite = True
        elif ctx.useExistingDest:
            print(f'Destination dataset {ctx.destFilesystem} already exists, has no snapshots, and is not empty.\nZFS requires -F for a full send into an existing dataset, which discards its current contents.\nAllow the destination to be rolled back, or point to a new/empty destination.')
            sys.exit(2)
        else:
            print(f'Destination path {ctx.destFilesystem} already exists and holds data.\nA full send into it requires -F, which would discard those contents.\nAllow the destination to be rolled back, or choose a destination path that does not exist yet.')
            sys.exit(2)
    elif ctx.forceFullSend:
        print('FORCE FULL SEND enabled: ignoring common snapshots and performing full send.')
        ctx.forceOverwrite = True
        ctx.incrementalSnapName = ''
    else:
        # Any snapshot shared by both sides is a valid incremental base, task-owned or not.
        # Ownership only breaks ties between candidates created at the same time, so a task
        # whose own chain has diverged still avoids a full resend when a shared base exists.
        src_root_snaps = filter_dataset_snapshots(ctx.sourceSnapshots, ctx.sourceFilesystem)
        dst_root_snaps = filter_dataset_snapshots(ctx.destinationSnapshots, ctx.destFilesystem)

        task_base_guids = {
            s.guid
            for s in filter_task_snapshots(src_root_snaps, ctx.taskName, custom_name=ctx.customName)
        }

        src_guids = {s.guid for s in src_root_snaps}
        common_candidates = [d for d in dst_root_snaps if d.guid in src_guids]
        if not common_candidates:
            print('No common snapshots found on the destination (root dataset).')
            if ctx.allowOverwrite:
                print('ALLOW OVERWRITE enabled: proceeding with full send and -F (will roll back dest).')
                ctx.forceOverwrite = True
                ctx.incrementalSnapName = ''
            else:
                # Auto-Recover deliberately stops here: with no shared snapshot the only repair is
                # resending everything, which is a bandwidth and downtime decision the operator owns.
                print('Refusing to overwrite destination without a common base. Enable allowOverwrite or choose a new destination.')
                print('The source and the backup no longer share any snapshot, so re-syncing means sending the whole dataset again. Turn on Force Full Resync for one run to do that, or point the task at a new destination.')
                sys.exit(2)
        else:
            # Order by the destination's own createtxg, not by creation time: two snapshots
            # taken in the same second tie on the timestamp, and picking the wrong one makes
            # a perfectly valid destination look "ahead of the base" and aborts the run.
            common_candidates.sort(key=lambda s: (s.order_key, s.creation_epoch, s.guid in task_base_guids), reverse=True)
            src_guid_to_name = {s.guid: s.name for s in src_root_snaps}
            src_groups = _group_snaps_by_relative_dataset(ctx.sourceSnapshots, ctx.sourceFilesystem)
            dst_groups = _group_snaps_by_relative_dataset(ctx.destinationSnapshots, ctx.destFilesystem)

            mostRecentCommonSnap = None
            blocking_ds = None
            for candidate in common_candidates:
                if not ctx.isRecursiveSnap:
                    mostRecentCommonSnap = candidate
                    break
                # A recursive stream is rejected unless every dataset it carries shares the base.
                blocking_ds = _dataset_missing_base(src_groups, dst_groups, snapshot_suffix(candidate.name))
                if blocking_ds is None:
                    mostRecentCommonSnap = candidate
                    break

            if mostRecentCommonSnap is None:
                print(f"No incremental base is shared by every replicated dataset: '{blocking_ds}' is missing or out of sync on the destination.")
                print('This usually means an earlier run failed part-way and left that dataset behind.')
                print('Enable Force Full Resync for one run to reseed the hierarchy, or repair that dataset manually.')
                sys.exit(2)

            ctx.incrementalSnapName = src_guid_to_name[mostRecentCommonSnap.guid]
            if mostRecentCommonSnap.guid not in task_base_guids:
                print('Incremental base is shared with the destination but not owned by this task.')
            print(f'Most recent common snapshot: {ctx.incrementalSnapName}')

            if ctx.isRecursiveSnap:
                ahead_src_groups, ahead_dst_groups = src_groups, dst_groups
            else:
                # Any newer snapshot breaks an incremental receive, task-owned or not.
                ahead_src_groups = {'': filter_dataset_snapshots(ctx.sourceSnapshots, ctx.sourceFilesystem)}
                ahead_dst_groups = {'': filter_dataset_snapshots(ctx.destinationSnapshots, ctx.destFilesystem)}
            base_suffix = snapshot_suffix(ctx.incrementalSnapName)
            ahead_datasets = _datasets_ahead_of_base(ahead_src_groups, ahead_dst_groups, base_suffix)
            destAhead = bool(ahead_datasets)
            if destAhead:
                print('Destination datasets holding snapshots newer than the base: ' + ', '.join(ahead_datasets))

            if destAhead and (not ctx.allowOverwrite):
                if ctx.autoRecover:
                    (safe, blocker) = _ahead_is_self_inflicted(ctx, ahead_src_groups, ahead_dst_groups, base_suffix)
                    if safe:
                        print('The backup is out of step with the source: it still holds snapshots from this task that the source no longer keeps.')
                        print('Auto-Recover is on and everything extra on the destination came from this task, so those snapshots will be rolled back (-F) and the backup brought back in sync.')
                        ctx.forceOverwrite = True
                        return
                    print(f'Auto-Recover cannot repair this safely because {blocker}.')
                print('Destination has newer snapshots than the common base. Enable Allow Overwrite (-F) or choose a different destination.')
                sys.exit(2)
            if destAhead:
                print('Destination is ahead; Allow Overwrite enabled: will roll back with -F.')
                ctx.forceOverwrite = True
                return

            ctx.forceOverwrite = False
            dest_root_snaps = sorted(dst_root_snaps, key=lambda s: s.order_key)
            written_dest = None
            if dest_root_snaps:
                dest_latest = dest_root_snaps[-1]
                if ctx.direction == 'pull':
                    written_dest = get_written_since_snapshot(ctx.destFilesystem, dest_latest.name, recursive=ctx.isRecursiveSnap)
                else:
                    written_dest = get_written_since_snapshot(ctx.destFilesystem, dest_latest.name, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort, recursive=ctx.isRecursiveSnap)
                dbg(f'destination change check since {dest_latest.name}: written={written_dest}')
                if written_dest is None and not ctx.allowOverwrite:
                    print(f'Note: could not measure changes on {ctx.destFilesystem} since {snapshot_suffix(dest_latest.name)}; '
                          'continuing. If it was modified, ZFS refuses the receive and this task reports what changed.')
            if not ctx.allowOverwrite:
                if written_dest:
                    _handle_unsnapshotted_destination_writes(ctx, dest_latest.name, written_dest)
                return

            if written_dest is None:
                print('Note: Could not determine written@SNAP; using -F as a safety measure since Allow Overwrite is enabled.')
                ctx.forceOverwrite = True
            elif written_dest > 0:
                print('Destination modified since latest snapshot; Allow Overwrite enabled: will receive with -F (rollback).')
                ctx.forceOverwrite = True
            else:
                print('Destination appears clean; will attempt incremental receive without -F.')


def _written_since_source(ctx: ReplicationRun, snapshot_name: str):
    """Bytes written on the source since snapshot_name; a real run snapshots these before sending."""
    if ctx.direction == 'pull':
        return get_written_since_snapshot(ctx.sourceFilesystem, snapshot_name, remote_user=ctx.remoteUser, remote_host=ctx.remoteHost, remote_port=ctx.sshPort, recursive=ctx.isRecursiveSnap)
    return get_written_since_snapshot(ctx.sourceFilesystem, snapshot_name, recursive=ctx.isRecursiveSnap)


def _report_dry_run(ctx: ReplicationRun):
    if ctx.dryRun:
        print('\n--- Dry Run Summary ---')
        print(f'  Direction:        {ctx.direction}')
        print(f'  Source:           {ctx.sourceFilesystem}')
        print(f'  Destination:      {ctx.destFilesystem}')
        print(f"  Transfer method:  {ctx.transferMethod or 'local'}")
        print(f'  Recursive:        {ctx.isRecursiveSnap}')
        print(f'  Compressed:       {ctx.isCompressed}')
        print(f'  Raw:              {ctx.isRaw}')
        print(f'  Force overwrite:  {ctx.forceOverwrite}')
        print(f'  Source snapshots: {(len(ctx.sourceSnapshots) if ctx.sourceSnapshots else 0)}')
        print(f'  Dest snapshots:   {(len(ctx.destinationSnapshots) if ctx.destinationSnapshots else 0)}')
        if ctx.incrementalSnapName:
            print(f'  Incremental from: {ctx.incrementalSnapName}')
            print(f'  Mode:             Incremental send')
        else:
            print(f'  Mode:             Full send (no common base)')
        if ctx.direction == 'pull':
            token = get_receive_resume_token(ctx.destFilesystem)
        else:
            token = get_receive_resume_token(ctx.destFilesystem, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
        if token:
            print(f'  Resume token:     YES (interrupted transfer can be resumed)')
        else:
            print(f'  Resume token:     None')
        if ctx.sourceSnapshots:
            task_source_snaps = filter_task_snapshots(ctx.sourceSnapshots, ctx.taskName, custom_name=ctx.customName)
            dry_run_snaps = filter_dataset_snapshots(task_source_snaps, ctx.sourceFilesystem)
            dry_run_snaps.sort(key=lambda s: s.creation_epoch)
            if not dry_run_snaps:
                dry_run_snaps = filter_dataset_snapshots(ctx.sourceSnapshots, ctx.sourceFilesystem)
                dry_run_snaps.sort(key=lambda s: s.creation_epoch)
                if dry_run_snaps:
                    print('\n  No task-owned snapshots yet — previewing against the newest existing source snapshot.')
            if not dry_run_snaps:
                print('\n  No snapshots found on root dataset — cannot preview send command.')
                print('\n--- End Dry Run (no changes made) ---')
                sys.exit(0)
            latest_src = dry_run_snaps[-1].name
            pending_bytes = _written_since_source(ctx, latest_src)
            if ctx.incrementalSnapName and latest_src == ctx.incrementalSnapName:
                print(f'\n  Latest source snapshot: {latest_src}')
                print('  Source and destination already share the newest snapshot.')
                if pending_bytes is None:
                    print('  Could not read written@ on the source, so pending changes are unknown.')
                elif pending_bytes > 0:
                    print(f'  A real run would snapshot {format_bytes(pending_bytes)} written since then and send that.')
                else:
                    print('  Nothing written since then; a real run would transfer an empty delta.')
                print('\n--- End Dry Run (no changes made) ---')
                sys.exit(0)
            send_cmd = build_zfs_send_args(latest_src, ctx.incrementalSnapName, recursive=ctx.isRecursiveSnap, compressed=ctx.isCompressed, raw=ctx.isRaw, include_intermediates=ctx.includeIntermediateSnapshots)
            verbose_cmd = list(send_cmd)
            verbose_cmd.insert(2, '-nvP')
            print(f'\n  Latest source snapshot: {latest_src}')
            print(f"  Send command: {' '.join((shlex.quote(str(a)) for a in verbose_cmd))}")
            print(f'\n--- zfs send -nvP output ---', flush=True)
            if ctx.direction == 'pull':
                ssh_cmd = ['ssh'] + SSH_BASE_OPTS
                if str(ctx.sshPort) != '22':
                    ssh_cmd += ['-p', str(ctx.sshPort)]
                ssh_cmd.append(f'{ctx.remoteUser}@{ctx.remoteHost}')
                ssh_cmd.append(' '.join((shlex.quote(str(a)) for a in verbose_cmd)))
                run_cmd = ssh_cmd
            else:
                run_cmd = verbose_cmd
            total = 0
            returncode = -1
            try:
                proc = subprocess.Popen(run_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
                proc_stdout = proc.stdout
                if proc_stdout is None:
                    raise RuntimeError("zfs send preview stdout pipe was not created")
                for line in proc_stdout:
                    line = line.rstrip('\n')
                    print(f'  {line}', flush=True)
                    stripped = line.strip()
                    if 'size' in stripped.lower():
                        m = re.search('\\bsize\\b\\s*=?\\s*(\\d+)', stripped, re.IGNORECASE)
                        if m:
                            total = int(m.group(1))
                    elif stripped.startswith('full') or stripped.startswith('incremental'):
                        parts = stripped.split('\t')
                        if parts:
                            try:
                                total += int(parts[-1])
                            except (ValueError, IndexError):
                                pass
                proc.wait(timeout=120)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                print('\n  WARNING: zfs send -nvP timed out after 120s')
            if returncode != 0:
                print(f'\n  WARNING: zfs send -nvP exited with code {returncode}')
            if total > 0:
                print(f'\n  Estimated size of existing snapshots: {format_bytes(total)} ({total} bytes)')
            if pending_bytes is None:
                print('  Could not read written@ on the source; this excludes changes made since the newest snapshot.')
            elif pending_bytes > 0:
                print(f'  Written since {latest_src}: {format_bytes(pending_bytes)} (a real run snapshots this first)')
                print(f'  Estimated total transfer: {format_bytes(total + pending_bytes)} ({total + pending_bytes} bytes)')
        else:
            print('  WARNING: No source snapshots found — nothing to send.')
        print('\n--- End Dry Run (no changes made) ---')
        sys.exit(0)


def _warn_destination_only_datasets(ctx: ReplicationRun):
    """A recursive receive with -F destroys destination datasets the source does not have."""
    if not (ctx.forceOverwrite and ctx.isRecursiveSnap):
        return
    # Listed from zfs rather than from the snapshot inventory: a destination child whose
    # snapshots were pruned, or that never had one, is invisible there but -F still destroys it.
    orphans = _destination_only_datasets(ctx)
    if orphans is None:
        msg = 'WARNING: could not compare the destination layout with the source; a recursive receive with -F may destroy destination datasets the source does not have.'
    elif orphans:
        msg = 'WARNING: recursive receive with -F will destroy destination datasets absent from the source: ' + ', '.join(orphans)
    else:
        return
    print(msg)
    notifier.notify(f'STATUS={msg}')


def _run_transfer(ctx: ReplicationRun, send):
    """Run send(); if the destination itself guarantees the receive fails, explain it and stop retrying."""
    try:
        send()
    except SystemExit as exit_request:
        if exit_request.code not in (0, None) and ctx.incrementalSnapName and not ctx.forceOverwrite:
            blocking = _snapshots_blocking_receive(ctx, ctx.destFilesystem)
            if blocking:
                msg = _blocked_receive_message(ctx.destFilesystem, blocking)
                notifier.notify(f'STATUS=ZFS replication task failed: {msg}')
                safe_print(f'ERROR: {msg}')
                send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_failed', 'subject': 'ZFS Replication Failed', 'email_message': f'ZFS replication from {ctx.sourceFilesystem} to {ctx.destFilesystem} failed: {msg}', 'fileSystem': ctx.sourceFilesystem, 'snapShot': ctx.newSnap, 'replicationDestination': ctx.destFilesystem, 'severity': 'warning', 'errors': msg})
                # A retry would resend the remaining data only for ZFS to reject it again.
                sys.exit(2)
            changed = _replicated_dest_changes(ctx)
            if changed and _retry_would_handle_dest_changes(ctx):
                dbg('destination changed during the receive, but only in ZFS metadata Auto-Recover discards on retry')
                changed = None
            if changed:
                lines = _modified_destination_lines(ctx, changed, during_receive=True)
                notifier.notify(f'STATUS=ZFS replication task failed: the destination changed outside this task. {lines[0]} See the task log for how to fix it.')
                safe_print('ERROR: ' + '\n'.join(lines))
                send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_failed', 'subject': 'ZFS Replication Failed', 'email_message': f'ZFS replication from {ctx.sourceFilesystem} to {ctx.destFilesystem} failed because the destination changed outside this task.\n\n' + '\n'.join(lines), 'fileSystem': ctx.sourceFilesystem, 'snapShot': ctx.newSnap, 'replicationDestination': ctx.destFilesystem, 'severity': 'warning', 'errors': lines[0]})
                sys.exit(2)
        raise


def _create_and_transfer_snapshot(ctx: ReplicationRun):
    notifier.notify('STATUS=Creating source snapshot…')
    _warn_destination_only_datasets(ctx)
    if ctx.direction == 'pull':
        ctx.newSnap = create_snapshot_remote(ctx.sourceFilesystem, ctx.isRecursiveSnap, ctx.taskName, ctx.customName, ctx.remoteUser, ctx.remoteHost, ctx.sshPort, tier_idx=ctx.tier_idx)
        (exists, dest_snap_name) = snapshot_exists_on_destination(ctx.destFilesystem, snapshot_suffix(ctx.newSnap), remote_user=None, remote_host=None, remote_port=ctx.sshPort)
        if exists:
            msg = f'Destination already has snapshot {dest_snap_name}. This typically means a prior receive completed or a timestamp reused. Refusing to overwrite an existing snapshot name.'
            notifier.notify(f'STATUS={msg}')
            print(msg)
            # Snapshot names carry a second-resolution timestamp, so a retry gets a fresh name.
            sys.exit(1)
        notifier.notify('STATUS=Pulling snapshot from remote source to local target…')
        if ctx.forceFullSend and (not ctx.incrementalSnapName) and ctx.destinationSnapshots:
            destroy_snapshots_with_progress(ctx.destinationSnapshots, ctx.destFilesystem)
        if not ctx.incrementalSnapName:
            _write_pending_full_send(ctx.taskName, ctx.newSnap, ctx.destFilesystem, ctx.direction, ctx.sourceFilesystem)
        _run_transfer(ctx, lambda: send_snapshot_pull(remoteSnapName=ctx.newSnap, localRecvFs=ctx.destFilesystem, remoteBaseSnapName=ctx.incrementalSnapName, compressed=ctx.isCompressed, raw=ctx.isRaw, remoteHost=ctx.remoteHost, remoteSshPort=ctx.sshPort, remoteUser=ctx.remoteUser, mBufferSize=str(ctx.mBufferSize), mBufferUnit=ctx.mBufferUnit, forceOverwrite=ctx.forceOverwrite, recursive=ctx.isRecursiveSnap, transferMethod=ctx.transferMethod, recvDataPort=ctx.dataPort, include_intermediates=ctx.includeIntermediateSnapshots, mbufferCallbackHost=ctx.mBufferCallbackHost))
    else:
        ctx.newSnap = create_snapshot_local(ctx.sourceFilesystem, ctx.isRecursiveSnap, ctx.taskName, ctx.customName, tier_idx=ctx.tier_idx)
        (exists, dest_snap_name) = snapshot_exists_on_destination(ctx.destFilesystem, snapshot_suffix(ctx.newSnap), remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort)
        if exists:
            msg = f'Destination already has snapshot {dest_snap_name}. This typically means a prior receive completed or a timestamp reused. Refusing to overwrite an existing snapshot name.'
            notifier.notify(f'STATUS={msg}')
            print(msg)
            # Snapshot names carry a second-resolution timestamp, so a retry gets a fresh name.
            sys.exit(1)
        notifier.notify('STATUS=Sending snapshot to destination…')
        dbg(f"baseSnap={ctx.incrementalSnapName} baseDs={(dataset_of_snapshot(ctx.incrementalSnapName) if ctx.incrementalSnapName else '')} newSnap={ctx.newSnap} newDs={dataset_of_snapshot(ctx.newSnap)} recursive={ctx.isRecursiveSnap}")
        if (not ctx.remoteHost) and ctx.isRecursiveSnap and (not ctx.incrementalSnapName):
            src_pool = (ctx.sourceFilesystem or '').split('/', 1)[0]
            dst_pool = (ctx.destFilesystem or '').split('/', 1)[0]
            if src_pool and dst_pool and src_pool == dst_pool:
                msg = (
                    f"Local recursive full send within pool '{src_pool}' can be slow and bursty "
                    "because send and receive contend for the same disks and transaction-group syncs."
                )
                notifier.notify(f'STATUS={msg}')
                print(msg)
        if ctx.forceFullSend and (not ctx.incrementalSnapName) and ctx.destinationSnapshots:
            if ctx.remoteHost and ctx.remoteUser:
                destroy_snapshots_with_progress(ctx.destinationSnapshots, ctx.destFilesystem, remote_user=ctx.remoteUser, remote_host=ctx.remoteHost, ssh_port=ctx.sshPort)
            else:
                destroy_snapshots_with_progress(ctx.destinationSnapshots, ctx.destFilesystem)
        if not ctx.incrementalSnapName:
            _write_pending_full_send(ctx.taskName, ctx.newSnap, ctx.destFilesystem, ctx.direction, ctx.sourceFilesystem)
        _run_transfer(ctx, lambda: send_snapshot_push(ctx.newSnap, ctx.destFilesystem, ctx.incrementalSnapName, ctx.isCompressed, ctx.isRaw, ctx.remoteHost, ctx.sshPort, ctx.remoteUser, str(ctx.mBufferSize), ctx.mBufferUnit, ctx.forceOverwrite, ctx.transferMethod, recursive=ctx.isRecursiveSnap, recvDataPort=ctx.dataPort, include_intermediates=ctx.includeIntermediateSnapshots))
    safe_print('Snapshot transfer completed; applying snapshot tags and retention policy.')
    dbg('snapshot transfer completed; starting post-transfer processing')


def _tag_received_snapshot(ctx: ReplicationRun):
    snap_suf = snapshot_suffix(ctx.newSnap)
    if ctx.direction == 'pull':
        tag_received_snapshots(ctx.destFilesystem, snap_suf, ctx.taskName, tier_idx=ctx.tier_idx, recursive=ctx.isRecursiveSnap)
    else:
        tag_received_snapshots(ctx.destFilesystem, snap_suf, ctx.taskName, tier_idx=ctx.tier_idx, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost if ctx.remoteHost else None, remote_port=ctx.sshPort, recursive=ctx.isRecursiveSnap)
    notifier.notify('STATUS=Pruning old snapshots on source/destination…')
    ctx.current_pct = 0


def _send_type_label(ctx: ReplicationRun) -> str:
    base = 'Incremental' if ctx.incrementalSnapName else 'Full'
    return f'{base} (Resumed)' if ctx.resumed_mid_run else base


def _wait_extra_line(ctx: ReplicationRun) -> list:
    waited = getattr(ctx, 'waited_seconds', 0) or 0
    if waited < 1:
        return []
    return [f'Waited: {format_duration(waited)}']


def _replication_extra_lines(ctx: ReplicationRun) -> list:
    lines = _wait_extra_line(ctx) + [
        f'Send Type: {_send_type_label(ctx)}',
        f'Direction: {"Pull" if ctx.direction == "pull" else "Push"}',
    ]
    if ctx.newSnap and ctx.newSnap != 'unknown':
        lines.append(f'Snapshot: {snapshot_suffix(ctx.newSnap)}')
    return lines


def _resume_only_extra_lines(ctx: ReplicationRun) -> list:
    # An explicit "Resume Transfer" run exits before a new snapshot is planned, so there is
    # no full/incremental distinction or snapshot name to report yet.
    return _wait_extra_line(ctx) + [
        'Send Type: Resumed Transfer',
        f'Direction: {"Pull" if ctx.direction == "pull" else "Push"}',
    ]


def _print_success_summary(ctx: ReplicationRun):
    print_transfer_summary(
        'SUCCESS', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
        extra_lines=_replication_extra_lines(ctx),
    )


def _apply_retention(ctx: ReplicationRun):
    def _retention_disabled(ret_time, ret_unit):
        try:
            val = int(ret_time)
        except (TypeError, ValueError):
            val = 0
        return val == 0 and (not ret_unit)

    source_retention_disabled = _retention_disabled(ctx.sourceRetentionTime, ctx.sourceRetentionUnit)
    destination_retention_disabled = _retention_disabled(ctx.destinationRetentionTime, ctx.destinationRetentionUnit)
    if ctx.skip_tier_retention:
        skip_msg = 'Manual run of a multi-interval task; skipping retention pruning (scheduled runs prune each interval).'
    elif source_retention_disabled and destination_retention_disabled:
        skip_msg = 'Retention not configured on source or destination. Skipping pruning.'
    else:
        skip_msg = ''
    if skip_msg:
        safe_print(skip_msg)
        notifier.notify(f'STATUS={skip_msg} 100% complete')
        ctx.current_pct = 100
        schedule_intervals = ctx.schedule_data.get('intervals') if ctx.schedule_data else None
        if ctx.tier_idx is not None and isinstance(schedule_intervals, list):
            dbg('Retention disabled for active tier run; skipping legacy untagged retention sweep as well.')
        notifier.notify('STATUS=ZFS replication task completed. 100% complete')
        _clear_pending_full_send(ctx.taskName)
        _persist_lastrun(ctx.taskName)
        safe_print(f'ZFS replication task completed successfully: {ctx.sourceFilesystem} -> {ctx.destFilesystem}')
        _print_success_summary(ctx)
        dbg('=== task completed successfully ===')
        return

    if ctx.direction == 'pull':
        ctx.current_pct = prune_snapshots_by_retention(ctx.sourceFilesystem, ctx.taskName, ctx.sourceRetentionTime, ctx.sourceRetentionUnit, ctx.newSnap, ctx.remoteUser, ctx.remoteHost, ctx.sshPort, ctx.transferMethod, progress_base=ctx.current_pct, progress_span=50, tier_idx=ctx.tier_idx, custom_name=ctx.customName)
        ctx.current_pct = prune_snapshots_by_retention(ctx.destFilesystem, ctx.taskName, ctx.destinationRetentionTime, ctx.destinationRetentionUnit, ctx.newSnap, progress_base=ctx.current_pct, progress_span=50, tier_idx=ctx.tier_idx, custom_name=ctx.customName)
    else:
        ctx.current_pct = prune_snapshots_by_retention(ctx.sourceFilesystem, ctx.taskName, ctx.sourceRetentionTime, ctx.sourceRetentionUnit, ctx.newSnap, progress_base=ctx.current_pct, progress_span=50, tier_idx=ctx.tier_idx, custom_name=ctx.customName)
        ctx.current_pct = prune_snapshots_by_retention(ctx.destFilesystem, ctx.taskName, ctx.destinationRetentionTime, ctx.destinationRetentionUnit, ctx.newSnap, ctx.remoteUser if ctx.remoteHost else None, ctx.remoteHost if ctx.remoteHost else None, ctx.sshPort, ctx.transferMethod, progress_base=ctx.current_pct, progress_span=50, tier_idx=ctx.tier_idx, custom_name=ctx.customName)
    final_pct = min(100, int(ctx.current_pct))
    schedule_intervals = ctx.schedule_data.get('intervals') if ctx.schedule_data else None
    if ctx.tier_idx is not None and isinstance(schedule_intervals, list):
        _unit_secs = {'minutes': 60, 'hours': 3600, 'days': 86400, 'weeks': 604800, 'months': 2592000, 'years': 31536000}
        max_src_secs = 0
        max_src_time = 0
        max_src_unit = ''
        max_dst_secs = 0
        max_dst_time = 0
        max_dst_unit = ''
        for iv in schedule_intervals:
            iv_ret = iv.get('retention') or {}
            sr = iv_ret.get('source') or {}
            dr = iv_ret.get('destination') or {}
            st = sr.get('retentionTime', 0) or 0
            su = sr.get('retentionUnit', '')
            dt_val = dr.get('retentionTime', 0) or 0
            du = dr.get('retentionUnit', '')
            s_secs = int(st) * _unit_secs.get(su, 0)
            d_secs = int(dt_val) * _unit_secs.get(du, 0)
            if s_secs > max_src_secs:
                max_src_secs = s_secs
                max_src_time = st
                max_src_unit = su
            if d_secs > max_dst_secs:
                max_dst_secs = d_secs
                max_dst_time = dt_val
                max_dst_unit = du
        if max_src_secs > 0:
            if ctx.direction == 'pull':
                prune_snapshots_by_retention(ctx.sourceFilesystem, ctx.taskName, max_src_time, max_src_unit, ctx.newSnap, ctx.remoteUser, ctx.remoteHost, ctx.sshPort, ctx.transferMethod, progress_base=0, progress_span=0, tier_idx=None, custom_name=ctx.customName)
            else:
                prune_snapshots_by_retention(ctx.sourceFilesystem, ctx.taskName, max_src_time, max_src_unit, ctx.newSnap, progress_base=0, progress_span=0, tier_idx=None, custom_name=ctx.customName)
        if max_dst_secs > 0:
            if ctx.direction == 'pull':
                prune_snapshots_by_retention(ctx.destFilesystem, ctx.taskName, max_dst_time, max_dst_unit, ctx.newSnap, progress_base=0, progress_span=0, tier_idx=None, custom_name=ctx.customName)
            else:
                prune_snapshots_by_retention(ctx.destFilesystem, ctx.taskName, max_dst_time, max_dst_unit, ctx.newSnap, ctx.remoteUser if ctx.remoteHost else None, ctx.remoteHost if ctx.remoteHost else None, ctx.sshPort, ctx.transferMethod, progress_base=0, progress_span=0, tier_idx=None, custom_name=ctx.customName)
    notifier.notify('STATUS=ZFS replication task completed. 100% complete')
    _clear_pending_full_send(ctx.taskName)
    _persist_lastrun(ctx.taskName)
    safe_print(f'ZFS replication task completed successfully: {ctx.sourceFilesystem} -> {ctx.destFilesystem}')
    _print_success_summary(ctx)
    dbg('=== task completed successfully ===')


def run_replication(ctx: ReplicationRun):
    _initialize_run(ctx)
    # Gate the SSH-connected portion so a burst of same-time tasks doesn't overrun the remote host.
    with acquire_host_slot(ctx.remoteHost, notify=notifier.notify) as slot_info:
        ctx.waited_seconds = (slot_info or {}).get('waited_seconds', 0.0)
        _load_snapshot_inventory(ctx)
        _refuse_embed_into_encrypted_destination(ctx)
        if _recover_pending_full_send(ctx):
            return
        if _resume_interrupted_receive(ctx):
            return
        _announce_dry_run(ctx)
        _warn_mounts_inside_replicated_tree(ctx)
        _plan_send(ctx)
        _report_dry_run(ctx)
        _create_and_transfer_snapshot(ctx)
        _tag_received_snapshot(ctx)
        _apply_retention(ctx)


def _missing_command(error):
    """Name of the executable a subprocess launch could not find, else None."""
    name = getattr(error, 'filename', None)
    if isinstance(error, FileNotFoundError) and isinstance(name, str) and name and '/' not in name:
        return name
    return None


def handle_failure(ctx: ReplicationRun, error):
    srcPool = os.environ.get('zfsRepConfig_sourceDataset_pool', '')
    srcDs = os.environ.get('zfsRepConfig_sourceDataset_dataset', '')
    dstPool = os.environ.get('zfsRepConfig_destDataset_pool', '')
    dstDs = os.environ.get('zfsRepConfig_destDataset_dataset', '')
    ctx.sourceFilesystem = join_zfs_path(srcPool, srcDs)
    receivingFilesystem = join_zfs_path(dstPool, dstDs)
    try:
        resume_token = get_receive_resume_token(receivingFilesystem, remote_user=ctx.remoteUser if ctx.remoteHost else None, remote_host=ctx.remoteHost or None, remote_port=ctx.sshPort)
        print(f"receive_resume_token for {receivingFilesystem}: {resume_token or '-'}")
    except Exception:
        print(f'receive_resume_token for {receivingFilesystem}: <error fetching token>')
    missing = _missing_command(error)
    if missing:
        msg = (
            f"Required command '{missing}' is not installed on this host. "
            f"Install the '{missing}' package and run the task again."
        )
        safe_print(f'ERROR: {msg}')
        notifier.notify(f'STATUS=ZFS replication task failed: {msg}')
        send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_failed', 'subject': 'ZFS Replication Failed', 'email_message': f'ZFS replication from {ctx.sourceFilesystem} to {receivingFilesystem} failed: {msg}', 'fileSystem': ctx.sourceFilesystem, 'snapShot': ctx.newSnap, 'replicationDestination': receivingFilesystem, 'severity': 'warning', 'errors': msg})
        print_transfer_summary(
            'FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
            extra_lines=_replication_extra_lines(ctx),
        )
        # Retrying cannot help until the package is installed.
        sys.exit(2)
    # The destroy step already printed a full explanation; a traceback adds nothing.
    tb = '' if isinstance(error, SnapshotDestroyError) else traceback.format_exc()
    if tb:
        safe_print(tb)
    # A held snapshot also reads as "dataset is busy", but the destroy error already names the hold.
    busy = not getattr(error, 'held', False) and is_dataset_busy(f'{error}\n{tb}')
    if busy:
        safe_print(f'Dataset busy: {BUSY_HINT}')
        notifier.notify(f'STATUS=ZFS replication task failed: dataset busy. {BUSY_HINT}')
    elif isinstance(error, SnapshotDestroyError):
        notifier.notify(f'STATUS=ZFS replication task failed: {error}')
    else:
        notifier.notify('STATUS=ZFS replication task failed.')
    email_error_message = f'ZFS replication failed while sending snapshot {ctx.newSnap} from {ctx.sourceFilesystem} to {receivingFilesystem}Error: {str(error)}'
    if busy:
        email_error_message = f'{email_error_message}\n\n{BUSY_HINT}'
    send_houston_notification({'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'event': 'zfs_replication_failed', 'subject': 'ZFS Replication Failed', 'email_message': email_error_message, 'fileSystem': ctx.sourceFilesystem, 'snapShot': ctx.newSnap, 'replicationDestination': receivingFilesystem, 'severity': 'warning', 'errors': str(error)})
    print(f'Exception: {error}')
    print_transfer_summary(
        'FAILED', ctx.run_start_time, bytes_transferred=get_transferred_bytes(),
        extra_lines=_replication_extra_lines(ctx),
    )
    sys.exit(1)
