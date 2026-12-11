import io
from types import SimpleNamespace

import pytest

from replication import main as replication_main
from replication import workflow
from replication.models import ReplicationRun, Snapshot


def snap(name, guid, epoch):
    return Snapshot(name, guid, None, creation_epoch=epoch, order_key=epoch)


def test_initialize_run_parses_environment_and_tier_retention(monkeypatch):
    env = {
        "taskName": "job-a",
        "zfsRepConfig_direction": "PUSH",
        "zfsRepConfig_sendOptions_recursive_flag": "true",
        "zfsRepConfig_sendOptions_customName_flag": "yes",
        "zfsRepConfig_sendOptions_customName": "daily",
        "zfsRepConfig_sendOptions_raw_flag": "1",
        "zfsRepConfig_sendOptions_compressed_flag": "on",
        "zfsRepConfig_sendOptions_includeIntermediateSnapshots": "false",
        "zfsRepConfig_sendOptions_transferMethod": "netcat",
        "zfsRepConfig_destDataset_port": "31337",
        "zfsRepConfig_destDataset_sshPort": "2222",
        "zfsRepConfig_sendOptions_mbufferSize": "0",
        "zfsRepConfig_sendOptions_mbufferUnit": "bad",
        "zfsRepConfig_sourceDataset_pool": "tank",
        "zfsRepConfig_sourceDataset_dataset": "tank/source",
        "zfsRepConfig_destDataset_pool": "backup",
        "zfsRepConfig_destDataset_dataset": "target",
    }
    for key in list(workflow.os.environ):
        if key.startswith("zfsRepConfig_") or key in ("taskName", "scheduleJsonPath"):
            monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(workflow, "_apply_tcp_tuning", lambda: None)
    monkeypatch.setattr(workflow.os, "remove", lambda path: None)
    monkeypatch.setattr(workflow.os.path, "isfile", lambda path: False)
    monkeypatch.setattr(
        workflow,
        "load_schedule_json",
        lambda path: {
            "intervals": [
                {"retention": {"source": {"retentionTime": 1, "retentionUnit": "days"}}},
                {"retention": {"source": {"retentionTime": 7, "retentionUnit": "days"}, "destination": {"retentionTime": 14, "retentionUnit": "days"}}},
            ]
        },
    )
    monkeypatch.setattr(workflow, "match_current_tier", lambda intervals, now: 1)
    ctx = ReplicationRun()
    workflow._initialize_run(ctx)
    assert (ctx.sourceFilesystem, ctx.destFilesystem) == ("tank/source", "backup/target")
    assert (ctx.direction, ctx.transferMethod) == ("push", "netcat")
    assert (ctx.sshPort, ctx.dataPort) == ("2222", "31337")
    assert (ctx.mBufferSize, ctx.mBufferUnit) == ("1", "G")
    assert ctx.includeIntermediateSnapshots is False
    assert ctx.tier_idx == 1
    assert (ctx.sourceRetentionTime, ctx.destinationRetentionTime) == (7, 14)


def test_initialize_rejects_empty_source(monkeypatch):
    for key in list(workflow.os.environ):
        if key.startswith("zfsRepConfig_") or key in ("taskName", "scheduleJsonPath"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("zfsRepConfig_destDataset_pool", "backup")
    monkeypatch.setattr(workflow, "_apply_tcp_tuning", lambda: None)
    monkeypatch.setattr(workflow, "load_schedule_json", lambda path: None)
    with pytest.raises(RuntimeError, match="Source dataset is empty"):
        workflow._initialize_run(ReplicationRun())


def test_pull_mode_allows_standalone_mbuffer_transfer(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "pull"
    ctx.remoteHost = "host"
    ctx.remoteUser = "root"
    ctx.sshPort = "2222"
    ctx.transferMethod = "mbuffer"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.resumeOnly = False

    monkeypatch.setattr(
        workflow.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
    )
    monkeypatch.setattr(workflow, "get_remote_snapshots", lambda *args, **kwargs: [snap("tank/source@s1", "g1", 1)])
    monkeypatch.setattr(workflow, "get_local_snapshots", lambda *args, **kwargs: [])

    workflow._load_snapshot_inventory(ctx)

    assert ctx.transferMethod == "mbuffer"


def test_plan_new_destination_uses_full_send_without_force():
    ctx = ReplicationRun()
    ctx.destinationSnapshots = None
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == ""
    assert ctx.forceOverwrite is False


def _stub_destination_probe(
    monkeypatch,
    *,
    children=(),
    bookmarks=(),
    token="-",
    used=0,
    child_used=0,
    mounted="no",
    mountpoint="-",
    entries=(),
    readable=True,
):
    responses = {
        "filesystem,volume": "\n".join(["tank/dest", *children]),
        "bookmark": "\n".join(bookmarks),
        "receive_resume_token": token,
        "usedbydataset": str(used),
        "usedbychildren": str(child_used),
        "mounted": mounted,
        "mountpoint": mountpoint,
    }

    def run(ctx, side, args, timeout=30):
        if not readable:
            return SimpleNamespace(returncode=1, stdout="")
        if args[0] == "ls":
            return SimpleNamespace(returncode=0, stdout="\n".join(entries))
        for key, out in responses.items():
            if key in args:
                return SimpleNamespace(returncode=0, stdout=out)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(workflow, "_side_run", run)


def _dest_ctx():
    ctx = ReplicationRun()
    ctx.destFilesystem = "tank/dest"
    ctx.destinationSnapshots = []
    return ctx


def test_destination_is_empty_accepts_freshly_created_dataset(monkeypatch):
    _stub_destination_probe(monkeypatch, used=24576, mounted="yes", mountpoint="/tank/dest")
    assert workflow._destination_is_empty(_dest_ctx()) is True


def test_destination_is_empty_rejects_child_datasets(monkeypatch):
    _stub_destination_probe(monkeypatch, children=["tank/dest/child"])
    assert workflow._destination_is_empty(_dest_ctx()) is False


def test_destination_is_empty_rejects_bookmarks(monkeypatch):
    _stub_destination_probe(monkeypatch, bookmarks=["tank/dest#keep"])
    assert workflow._destination_is_empty(_dest_ctx()) is False


def test_destination_is_empty_rejects_stored_data(monkeypatch):
    _stub_destination_probe(monkeypatch, used=8 * 1024 * 1024)
    assert workflow._destination_is_empty(_dest_ctx()) is False


def test_destination_is_empty_rejects_small_files(monkeypatch):
    _stub_destination_probe(
        monkeypatch,
        used=4096,
        mounted="yes",
        mountpoint="/tank/dest",
        entries=["notes.txt"],
    )
    assert workflow._destination_is_empty(_dest_ctx()) is False


def test_destination_is_empty_allows_interrupted_receive(monkeypatch):
    _stub_destination_probe(
        monkeypatch,
        token="1-abc-def",
        child_used=32 * 1024 * 1024 * 1024,
        mounted="yes",
        mountpoint="/tank/dest",
    )
    assert workflow._destination_is_empty(_dest_ctx()) is True


def test_destination_is_empty_refuses_when_unverifiable(monkeypatch):
    _stub_destination_probe(monkeypatch, readable=False)
    assert workflow._destination_is_empty(_dest_ctx()) is False


def test_plan_existing_empty_destination_requires_explicit_overwrite(monkeypatch):
    monkeypatch.setattr(workflow, "_destination_is_empty", lambda ctx: False)
    ctx = ReplicationRun()
    ctx.destinationSnapshots = []
    ctx.useExistingDest = True
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    ctx.allowOverwrite = True
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_plan_occupied_destination_accepts_force_full_send(monkeypatch):
    """A forced resync is already an instruction to discard the destination."""
    monkeypatch.setattr(workflow, "_destination_is_empty", lambda ctx: False)
    ctx = ReplicationRun()
    ctx.destinationSnapshots = []
    ctx.useExistingDest = True
    ctx.forceFullSend = True
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_plan_verified_empty_destination_forces_overwrite(monkeypatch):
    monkeypatch.setattr(workflow, "_destination_is_empty", lambda ctx: True)
    for use_existing in (True, False):
        ctx = ReplicationRun()
        ctx.destinationSnapshots = []
        ctx.useExistingDest = use_existing
        workflow._plan_send(ctx)
        assert ctx.forceOverwrite is True


def test_plan_occupied_destination_aborts_without_use_existing_dest(monkeypatch):
    monkeypatch.setattr(workflow, "_destination_is_empty", lambda ctx: False)
    ctx = ReplicationRun()
    ctx.destinationSnapshots = []
    ctx.useExistingDest = False
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def test_plan_new_task_reuses_untagged_common_snapshot(monkeypatch):
    ctx = ReplicationRun()
    ctx.taskName = "new-task"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    old = snap("tank/source@old-task-2026-01-01", "g1", 1)
    old.task_tag = "old-task"
    dest_old = snap("backup/target@old-task-2026-01-01", "g1", 1)
    dest_old.task_tag = "old-task"
    ctx.sourceSnapshots = [old]
    ctx.destinationSnapshots = [dest_old]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank/source@old-task-2026-01-01"
    assert ctx.forceOverwrite is False


def test_plan_prefers_newest_by_txg_when_creation_times_tie(monkeypatch):
    """A manual snapshot taken in the same second as the task's own must still win as the base."""
    ctx = ReplicationRun()
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    task_snap = Snapshot("tank/source@job-a-2026-01-01_00.00.00", "g-task", None, creation_epoch=100, order_key=10)
    manual = Snapshot("tank/source@resumeseed", "g-manual", None, creation_epoch=100, order_key=11)
    dest_task = Snapshot("backup/target@job-a-2026-01-01_00.00.00", "g-task", None, creation_epoch=100, order_key=40)
    dest_manual = Snapshot("backup/target@resumeseed", "g-manual", None, creation_epoch=100, order_key=41)
    ctx.sourceSnapshots = [task_snap, manual]
    ctx.destinationSnapshots = [dest_task, dest_manual]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank/source@resumeseed"
    assert ctx.forceOverwrite is False


def test_plan_falls_back_to_untagged_base_when_task_chain_diverged(monkeypatch):
    ctx = ReplicationRun()
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    src_task = snap("tank/source@job-a-2026-01-03_00.00.00", "g-src", 3)
    src_task.task_tag = "job-a"
    # An orphaned task snapshot predating the shared base: the two task chains share no GUID.
    dst_task = snap("backup/target@job-a-2026-01-01_00.00.00", "g-dst", 0)
    dst_task.task_tag = "job-a"
    ctx.sourceSnapshots = [snap("tank/source@manual", "gm", 1), src_task]
    ctx.destinationSnapshots = [dst_task, snap("backup/target@manual", "gm", 1)]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank/source@manual"
    assert ctx.forceOverwrite is False


def test_plan_prefers_task_owned_base_on_creation_tie(monkeypatch):
    ctx = ReplicationRun()
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    src_task = snap("tank/source@job-a-2026-01-01_00.00.00", "g-task", 5)
    src_task.task_tag = "job-a"
    dst_task = snap("backup/target@job-a-2026-01-01_00.00.00", "g-task", 5)
    dst_task.task_tag = "job-a"
    ctx.sourceSnapshots = [snap("tank/source@manual", "gm", 5), src_task]
    ctx.destinationSnapshots = [snap("backup/target@manual", "gm", 5), dst_task]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank/source@job-a-2026-01-01_00.00.00"


def test_plan_selects_newest_common_snapshot_and_detects_written_data(monkeypatch):
    ctx = ReplicationRun()
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [snap("tank/source@s1", "g1", 1), snap("tank/source@s2", "g2", 2)]
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1), snap("backup/target@s2", "g2", 2)]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 4096)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank/source@s2"
    assert ctx.forceOverwrite is True


def test_plan_refuses_destination_ahead_without_overwrite():
    ctx = ReplicationRun()
    ctx.sourceSnapshots = [snap("tank/source@s1", "g1", 1)]
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1), snap("backup/target@foreign", "g9", 2)]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def _ahead_ctx(extra_tag="job"):
    """Destination carries one snapshot past the shared base, as source-side pruning leaves it."""
    ctx = ReplicationRun()
    ctx.taskName = "job"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.sourceSnapshots = [snap("tank/source@s1", "g1", 1)]
    extra = snap("backup/target@s2", "g2", 2)
    extra.task_tag = extra_tag
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1), extra]
    return ctx


def test_auto_recover_rolls_back_this_tasks_own_leftovers(monkeypatch):
    ctx = _ahead_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True
    assert ctx.incrementalSnapName == "tank/source@s1"


def test_auto_recover_refuses_snapshots_another_task_owns(monkeypatch):
    ctx = _ahead_ctx(extra_tag="other-job")
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def test_auto_recover_refuses_when_destination_was_written_to(monkeypatch):
    ctx = _ahead_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 4096)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: False)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def test_auto_recover_rolls_back_over_metadata_only_writes(monkeypatch):
    ctx = _ahead_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 759 * 1024)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: True)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


# Found live: mounting a dataset received non-raw into encrypted storage writes ZFS's own
# user/group accounting, so the next incremental saw "destination has been modified".
class _ZfsProc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def _metadata_ctx(monkeypatch, written_lines, diffs, recursive=False):
    """written_lines: `zfs get written@` output; diffs: dataset -> (rc, output) of `zfs diff`."""
    calls = []

    def fake_dest_run(ctx, args, timeout=30):
        calls.append(args)
        if args[1] == "get":
            return _ZfsProc(0, written_lines)
        rc, out = diffs[args[-1].partition("@")[0]]
        return _ZfsProc(rc, out)

    monkeypatch.setattr(workflow, "_dest_run", fake_dest_run)
    ctx = ReplicationRun()
    ctx.destFilesystem = "backup/target"
    ctx.isRecursiveSnap = recursive
    return ctx, calls


def test_metadata_only_when_no_file_changed(monkeypatch):
    ctx, calls = _metadata_ctx(monkeypatch, "backup/target\t777216\n", {"backup/target": (0, "")})
    assert workflow._dest_changes_are_metadata_only(ctx, "backup/target@s1") is True
    assert calls[-1] == ["zfs", "diff", "-H", "backup/target@s1"]


def test_real_file_change_is_not_metadata(monkeypatch):
    ctx, _ = _metadata_ctx(monkeypatch, "backup/target\t4096\n", {"backup/target": (0, "M\t/mnt/backup/file\n")})
    assert workflow._dest_changes_are_metadata_only(ctx, "backup/target@s1") is False


def test_unreadable_diff_is_not_metadata(monkeypatch):
    ctx, _ = _metadata_ctx(monkeypatch, "backup/target\t4096\n", {"backup/target": (1, "")})
    assert workflow._dest_changes_are_metadata_only(ctx, "backup/target@s1") is False


def test_recursive_metadata_check_diffs_every_written_child_and_skips_clean_ones(monkeypatch):
    written = "backup/target\t0\nbackup/target/a\t65536\nbackup/target/b\t131072\n"
    diffs = {"backup/target/a": (0, ""), "backup/target/b": (0, "+\t/mnt/b/new\n")}
    ctx, calls = _metadata_ctx(monkeypatch, written, diffs, recursive=True)
    assert workflow._dest_changes_are_metadata_only(ctx, "backup/target@s1") is False
    diffed = [c[-1] for c in calls if c[1] == "diff"]
    assert "backup/target@s1" not in diffed and "backup/target/a@s1" in diffed


def _clean_base_ctx(auto_recover=True, recursive=False):
    ctx = ReplicationRun()
    ctx.taskName = "job"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.autoRecover = auto_recover
    ctx.isRecursiveSnap = recursive
    ctx.sourceSnapshots = [snap("tank/source@s1", "g1", 1)]
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1)]
    return ctx


def test_metadata_only_writes_are_rolled_back_under_task_owned_policy(monkeypatch):
    ctx = _clean_base_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 759 * 1024)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: True)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_metadata_only_writes_stop_under_stop_and_report(monkeypatch, capsys):
    ctx = _clean_base_ctx(auto_recover=False)
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 759 * 1024)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: True)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    assert "-u" in capsys.readouterr().out


def test_real_destination_changes_stop_with_a_permanent_failure(monkeypatch):
    ctx = _clean_base_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 4096)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: False)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


@pytest.mark.parametrize("extra, rolls_back", [([], True), (["orphan"], False), (None, False)])
def test_recursive_metadata_rollback_needs_matching_layouts(monkeypatch, extra, rolls_back):
    ctx = _clean_base_ctx(recursive=True)
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 759 * 1024)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda *args: True)
    monkeypatch.setattr(workflow, "_destination_only_datasets", lambda c: extra)
    if rolls_back:
        workflow._plan_send(ctx)
        assert ctx.forceOverwrite is True
    else:
        with pytest.raises(SystemExit) as exc:
            workflow._plan_send(ctx)
        assert exc.value.code == 2


def test_clean_destination_stays_incremental_without_force(monkeypatch):
    ctx = _clean_base_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is False


def test_auto_recover_refuses_when_destination_cannot_be_checked(monkeypatch):
    ctx = _ahead_ctx()
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def test_auto_recover_disabled_keeps_the_hard_failure(monkeypatch):
    ctx = _ahead_ctx()
    ctx.autoRecover = False
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def _stub_side_list(monkeypatch, listings):
    """Serve `zfs list` results per dataset root; a None entry stands for an unreadable side."""

    def fake(ctx, side, dataset, list_type):
        assert list_type == "filesystem,volume"
        return listings[dataset]

    monkeypatch.setattr(workflow, "_side_list", fake)


def _recursive_ahead_ctx():
    """Recursive task whose destination kept a task-owned snapshot the source has pruned."""
    ctx = _ahead_ctx()
    ctx.isRecursiveSnap = True
    return ctx


def test_auto_recover_refuses_a_dataset_only_the_destination_has(monkeypatch):
    ctx = _recursive_ahead_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source", "tank/source/samba"],
        "backup/target": ["backup/target", "backup/target/samba", "backup/target/localonly"],
    })
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    assert ctx.forceOverwrite is False


def test_auto_recover_proceeds_when_the_layouts_match(monkeypatch):
    ctx = _recursive_ahead_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source", "tank/source/samba"],
        "backup/target": ["backup/target", "backup/target/samba"],
    })
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_auto_recover_refuses_when_the_layout_cannot_be_listed(monkeypatch):
    ctx = _recursive_ahead_ctx()
    _stub_side_list(monkeypatch, {"tank/source": None, "backup/target": ["backup/target"]})
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2


def test_auto_recover_ignores_layout_on_a_non_recursive_task(monkeypatch):
    ctx = _ahead_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source"],
        "backup/target": ["backup/target", "backup/target/localonly"],
    })
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_side_is_remote_follows_the_direction(monkeypatch):
    ctx = ReplicationRun()
    ctx.remoteHost = "backup.example"
    ctx.remoteUser = "root"
    assert workflow._side_is_remote(ctx, "dest") is True
    assert workflow._side_is_remote(ctx, "source") is False
    ctx.direction = "pull"
    assert workflow._side_is_remote(ctx, "source") is True
    assert workflow._side_is_remote(ctx, "dest") is False
    ctx.remoteHost = ""
    assert workflow._side_is_remote(ctx, "source") is False


def test_side_list_reports_unreadable_sides_as_none(monkeypatch):
    ctx = ReplicationRun()

    def boom(*args, **kwargs):
        raise FileNotFoundError("zfs")

    monkeypatch.setattr(workflow, "_side_run", boom)
    assert workflow._side_list(ctx, "source", "tank", "filesystem,volume") is None

    monkeypatch.setattr(workflow, "_side_run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    assert workflow._side_list(ctx, "source", "tank", "filesystem,volume") is None


def _overwrite_warning_ctx():
    ctx = ReplicationRun()
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.isRecursiveSnap = True
    ctx.forceOverwrite = True
    return ctx


def test_overwrite_warning_names_a_child_with_no_snapshots(monkeypatch, capsys):
    ctx = _overwrite_warning_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source", "tank/source/samba"],
        "backup/target": ["backup/target", "backup/target/samba", "backup/target/localonly"],
    })
    workflow._warn_destination_only_datasets(ctx)
    assert "localonly" in capsys.readouterr().out


def test_overwrite_warning_stays_quiet_when_the_layouts_match(monkeypatch, capsys):
    ctx = _overwrite_warning_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source", "tank/source/samba"],
        "backup/target": ["backup/target", "backup/target/samba"],
    })
    workflow._warn_destination_only_datasets(ctx)
    assert capsys.readouterr().out == ""


def test_overwrite_warning_reports_an_unreadable_layout(monkeypatch, capsys):
    ctx = _overwrite_warning_ctx()
    _stub_side_list(monkeypatch, {
        "tank/source": ["tank/source"],
        "backup/target": None,
    })
    workflow._warn_destination_only_datasets(ctx)
    assert "could not compare" in capsys.readouterr().out


def test_overwrite_warning_is_skipped_without_force(monkeypatch, capsys):
    ctx = _overwrite_warning_ctx()
    ctx.forceOverwrite = False

    def boom(*args, **kwargs):
        raise AssertionError("must not list when -F is not in play")

    monkeypatch.setattr(workflow, "_side_list", boom)
    workflow._warn_destination_only_datasets(ctx)
    assert capsys.readouterr().out == ""


def _recursive_ctx():
    ctx = ReplicationRun()
    ctx.sourceFilesystem = "tank"
    ctx.destFilesystem = "backup/target"
    ctx.isRecursiveSnap = True
    return ctx


def test_plan_recursive_skips_base_a_child_never_received(monkeypatch):
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [
        snap("tank@s1", "g1", 1),
        snap("tank@s2", "g2", 2),
        snap("tank/samba@s1", "c1", 1),
        snap("tank/samba@s2", "c2", 2),
    ]
    # The child never received s2, so only s1 is a usable base for the whole tree.
    ctx.destinationSnapshots = [
        snap("backup/target@s1", "g1", 1),
        snap("backup/target@s2", "g2", 2),
        snap("backup/target/samba@s1", "c1", 1),
    ]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank@s1"
    # Rolling the root back to the child's base is required by ZFS; s2 is re-sent by the same stream.
    assert ctx.forceOverwrite is True


def test_plan_recursive_child_behind_refuses_rollback_without_overwrite():
    ctx = _recursive_ctx()
    ctx.sourceSnapshots = [
        snap("tank@s1", "g1", 1),
        snap("tank@s2", "g2", 2),
        snap("tank/samba@s1", "c1", 1),
        snap("tank/samba@s2", "c2", 2),
    ]
    ctx.destinationSnapshots = [
        snap("backup/target@s1", "g1", 1),
        snap("backup/target@s2", "g2", 2),
        snap("backup/target/samba@s1", "c1", 1),
    ]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    assert ctx.forceOverwrite is False


def test_plan_recursive_never_escalates_to_full_send_when_child_has_no_base():
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [snap("tank@s2", "g2", 2), snap("tank/samba@s2", "c2", 2)]
    ctx.destinationSnapshots = [
        snap("backup/target@s2", "g2", 2),
        snap("backup/target/samba@old", "c0", 1),
    ]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    assert ctx.incrementalSnapName == ""
    assert ctx.forceOverwrite is False


@pytest.mark.parametrize("suffix", ["s1", "job-a-2026-01-01_00.00.00", "job-a-2026.01.01-00.00.00"])
def test_plan_recursive_clean_hierarchy_stays_incremental(monkeypatch, suffix):
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [snap(f"tank@{suffix}", "g1", 1), snap(f"tank/samba@{suffix}", "c1", 1)]
    ctx.destinationSnapshots = [snap(f"backup/target@{suffix}", "g1", 1), snap(f"backup/target/samba@{suffix}", "c1", 1)]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == f"tank@{suffix}"
    assert ctx.forceOverwrite is False


def test_plan_recursive_child_ahead_needs_overwrite(monkeypatch):
    ctx = _recursive_ctx()
    ctx.sourceSnapshots = [snap("tank@s1", "g1", 1), snap("tank/samba@s1", "c1", 1)]
    ctx.destinationSnapshots = [
        snap("backup/target@s1", "g1", 1),
        snap("backup/target/samba@s1", "c1", 1),
        snap("backup/target/samba@local", "c9", 5),
    ]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2

    ctx.allowOverwrite = True
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_plan_recursive_flags_destination_child_without_snapshots():
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [snap("tank@s1", "g1", 1), snap("tank/samba@s1", "c1", 1)]
    # backup/target/samba exists on disk but holds no snapshots, so it never appears here.
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1)]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2
    assert ctx.forceOverwrite is False


def test_plan_recursive_allows_child_created_after_the_base(monkeypatch):
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [
        snap("tank@s1", "g1", 1),
        snap("tank/samba@s1", "c1", 1),
        snap("tank/newchild@s2", "n2", 2),
    ]
    ctx.destinationSnapshots = [snap("backup/target@s1", "g1", 1), snap("backup/target/samba@s1", "c1", 1)]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank@s1"
    assert ctx.forceOverwrite is False


def test_plan_recursive_ignores_destination_only_child(monkeypatch):
    ctx = _recursive_ctx()
    ctx.allowOverwrite = True
    ctx.sourceSnapshots = [snap("tank@s1", "g1", 1)]
    ctx.destinationSnapshots = [
        snap("backup/target@s1", "g1", 1),
        snap("backup/target/unrelated@keep", "z1", 9),
    ]
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.incrementalSnapName == "tank@s1"
    assert ctx.forceOverwrite is False


def test_plan_detects_untagged_destination_snapshot_ahead_of_base(monkeypatch):
    ctx = ReplicationRun()
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    base_src = snap("tank/source@job-a-1", "g1", 1)
    base_src.task_tag = "job-a"
    base_dst = snap("backup/target@job-a-1", "g1", 1)
    base_dst.task_tag = "job-a"
    ctx.sourceSnapshots = [base_src]
    # An autosnap on the backup host is newer than the base and breaks the incremental receive.
    ctx.destinationSnapshots = [base_dst, snap("backup/target@Snapshot_hourly-x", "z9", 9)]
    with pytest.raises(SystemExit) as exc:
        workflow._plan_send(ctx)
    assert exc.value.code == 2

    ctx.allowOverwrite = True
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    workflow._plan_send(ctx)
    assert ctx.forceOverwrite is True


def test_dry_run_reports_changes_written_since_newest_snapshot(monkeypatch, capsys):
    ctx = ReplicationRun()
    ctx.dryRun = True
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    base = "tank/source@job-a-2026-01-01_00.00.00"
    ctx.sourceSnapshots = [snap(base, "g1", 1)]
    ctx.destinationSnapshots = [snap("backup/target@job-a-2026-01-01_00.00.00", "g1", 1)]
    ctx.incrementalSnapName = base
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "")
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 5 * 1024 * 1024)
    with pytest.raises(SystemExit) as exc:
        workflow._report_dry_run(ctx)
    assert exc.value.code == 0
    assert "5.0 MiB" in capsys.readouterr().out


def test_create_and_transfer_push_reports_post_processing(monkeypatch, capsys):
    ctx = ReplicationRun()
    ctx.direction = "push"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.incrementalSnapName = "tank/source@s0"
    ctx.remoteHost = "host"
    ctx.remoteUser = "root"
    ctx.sshPort = "2222"
    calls = []
    monkeypatch.setattr(workflow, "create_snapshot_local", lambda *args, **kwargs: "tank/source@s1")
    monkeypatch.setattr(workflow, "snapshot_exists_on_destination", lambda *args, **kwargs: (False, "backup/target@s1"))
    monkeypatch.setattr(workflow, "send_snapshot_push", lambda *args, **kwargs: calls.append((args, kwargs)))
    workflow._create_and_transfer_snapshot(ctx)
    assert calls[0][0][:3] == ("tank/source@s1", "backup/target", "tank/source@s0")
    assert "Snapshot transfer completed" in capsys.readouterr().out


@pytest.mark.parametrize("base_suffix", ["job-a-2026-01-01_00.00.00", "job-a-2026.01.01-00.00.00"])
@pytest.mark.parametrize("direction", ["push", "pull"])
def test_mixed_format_replication_remains_incremental(monkeypatch, base_suffix, direction):
    ctx = ReplicationRun()
    ctx.direction = direction
    ctx.taskName = "job-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.remoteHost = "host"
    ctx.remoteUser = "user"
    ctx.sshPort = "22"
    base = f"tank/source@{base_suffix}"
    new_snapshot = "tank/source@job-a-2026.08.04-15.16.17"
    ctx.sourceSnapshots = [snap(base, "g1", 1)]
    ctx.destinationSnapshots = [snap(f"backup/target@{base_suffix}", "g1", 1)]
    calls = []
    monkeypatch.setattr(workflow, "get_written_since_snapshot", lambda *args, **kwargs: 0)
    monkeypatch.setattr(workflow, "create_snapshot_local", lambda *args, **kwargs: new_snapshot)
    monkeypatch.setattr(workflow, "create_snapshot_remote", lambda *args, **kwargs: new_snapshot)
    monkeypatch.setattr(workflow, "snapshot_exists_on_destination", lambda *args, **kwargs: (False, ""))
    monkeypatch.setattr(workflow, "send_snapshot_push", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(
        workflow, "send_snapshot_pull",
        lambda **kwargs: calls.append((kwargs["remoteSnapName"], kwargs["localRecvFs"], kwargs["remoteBaseSnapName"])),
    )
    workflow._plan_send(ctx)
    workflow._create_and_transfer_snapshot(ctx)
    assert ctx.incrementalSnapName == base
    assert ctx.forceOverwrite is False
    assert calls[0][:3] == (new_snapshot, "backup/target", base)


def test_resume_interrupted_receive_success_continues_normal_workflow(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "push"
    ctx.destFilesystem = "backup/target"
    ctx.remoteHost = "host"
    reloaded = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(workflow, "resume_receive_push", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: None)
    monkeypatch.setattr(workflow, "_persist_lastrun", lambda task_name: None)
    monkeypatch.setattr(workflow, "_load_snapshot_inventory", lambda c: reloaded.append(c))
    assert workflow._resume_interrupted_receive(ctx) is False
    assert reloaded == [ctx]


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("one_shot", [True, False])
def test_token_resume_forces_only_continuation_not_new_transfer(monkeypatch, direction, one_shot):
    ctx = ReplicationRun()
    ctx.direction = direction
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "backup/target"
    ctx.remoteHost = "host"
    ctx.resumeOnly = one_shot
    ctx.allowOverwrite = False
    calls = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args: None)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "existing-token")

    def resume(*args, **kwargs):
        calls.append(kwargs)
        return (True, "") if kwargs["forceOverwrite"] else (False, "must specify -F")

    monkeypatch.setattr(workflow, "resume_receive_push", resume)
    monkeypatch.setattr(workflow, "resume_receive_pull", resume)
    monkeypatch.setattr(workflow, "_persist_lastrun", lambda *args: None)
    monkeypatch.setattr(workflow, "print_transfer_summary", lambda *args, **kwargs: None)
    if one_shot:
        with pytest.raises(SystemExit) as exc:
            workflow._load_snapshot_inventory(ctx)
        assert exc.value.code == 0
    else:
        monkeypatch.setattr(workflow, "_load_snapshot_inventory", lambda *args: None)
        assert workflow._resume_interrupted_receive(ctx) is False
    assert calls[0]["forceOverwrite"] is True
    assert ctx.allowOverwrite is False
    assert ctx.forceOverwrite is False


def test_resume_interrupted_receive_success_stops_in_resume_only_mode(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "push"
    ctx.destFilesystem = "backup/target"
    ctx.remoteHost = "host"
    ctx.resumeOnly = True
    reloaded = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(workflow, "resume_receive_push", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: None)
    monkeypatch.setattr(workflow, "_persist_lastrun", lambda task_name: None)
    monkeypatch.setattr(workflow, "_load_snapshot_inventory", lambda c: reloaded.append(c))
    assert workflow._resume_interrupted_receive(ctx) is True
    assert reloaded == []


def test_resume_token_found_does_not_notify_before_attempt(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "push"
    ctx.destFilesystem = "backup/target"
    ctx.remoteHost = "host"
    notifications = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(workflow, "resume_receive_push", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: notifications.append(payload))
    monkeypatch.setattr(workflow, "_persist_lastrun", lambda task_name: None)
    monkeypatch.setattr(workflow, "_load_snapshot_inventory", lambda c: None)
    workflow._resume_interrupted_receive(ctx)
    assert notifications == []


def test_resume_overwrite_requirement_is_refused_without_permission(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "push"
    ctx.destFilesystem = "backup/target"
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "token")
    monkeypatch.setattr(workflow, "resume_receive_push", lambda *args, **kwargs: (False, "destination exists; must specify -F"))
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: None)
    with pytest.raises(SystemExit) as exc:
        workflow._resume_interrupted_receive(ctx)
    assert exc.value.code == 2


def _fake_dest_zfs(origin, snapshots):
    """_dest_run stub answering `zfs get origin <fs>/%recv` and `zfs list ... createtxg`."""
    calls = []

    def fake(ctx, args, timeout=30):
        calls.append(args)
        if args[:2] == ["zfs", "get"]:
            if origin is None:
                return SimpleNamespace(returncode=1, stdout="")
            return SimpleNamespace(returncode=0, stdout=f"{origin}\n")
        return SimpleNamespace(returncode=0, stdout="".join(f"{name}\t{txg}\n" for (name, txg) in snapshots))

    return fake, calls


def test_snapshots_blocking_receive_lists_snapshots_newer_than_partial_receive_origin(monkeypatch):
    ctx = ReplicationRun()
    ctx.direction = "pull"
    fake, calls = _fake_dest_zfs(
        "tank/dst@rep-1",
        [("tank/dst@old", 5), ("tank/dst@rep-1", 10), ("tank/dst@2026-10-26-110000", 12), ("tank/dst@other", 11)],
    )
    monkeypatch.setattr(workflow, "_dest_run", fake)
    assert workflow._snapshots_blocking_receive(ctx, "tank/dst") == ["tank/dst@other", "tank/dst@2026-10-26-110000"]
    assert calls[0][-1] == "tank/dst/%recv"
    assert calls[1][-2:] == ["1", "tank/dst"]


@pytest.mark.parametrize(
    "origin,snapshots",
    [
        (None, [("tank/dst@rep-1", 10)]),
        ("-", [("tank/dst@rep-1", 10)]),
        ("tank/dst@rep-1", [("tank/dst@old", 5), ("tank/dst@rep-1", 10)]),
        ("tank/dst@gone", [("tank/dst@rep-1", 10)]),
    ],
)
def test_snapshots_blocking_receive_is_none_when_nothing_blocks_or_unknown(monkeypatch, origin, snapshots):
    ctx = ReplicationRun()
    ctx.direction = "pull"
    fake, _ = _fake_dest_zfs(origin, snapshots)
    monkeypatch.setattr(workflow, "_dest_run", fake)
    assert workflow._snapshots_blocking_receive(ctx, "tank/dst") is None


def _interrupted_resume(monkeypatch, direction="pull", error="ERROR: recv error: cannot receive resume stream: kernel modules must be upgraded to receive this stream.", blocking=None):
    ctx = ReplicationRun()
    ctx.direction = direction
    ctx.destFilesystem = "tank/dst"
    ctx.remoteHost = "host"
    calls = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: blocking)
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: calls.append(("token", kwargs)) or "token")
    monkeypatch.setattr(workflow, "resume_receive_pull", lambda *args, **kwargs: calls.append("resume") or (False, error))
    monkeypatch.setattr(workflow, "resume_receive_push", lambda *args, **kwargs: calls.append("resume") or (False, error))
    monkeypatch.setattr(workflow, "clear_receive_resume_token", lambda *args, **kwargs: calls.append("clear") or (True, ""))
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: calls.append(("notify", payload["email_message"])))
    monkeypatch.setattr(workflow, "print_transfer_summary", lambda *args, **kwargs: None)
    return ctx, calls


@pytest.mark.parametrize("direction", ["pull", "push"])
def test_failed_resume_keeps_token_and_stops_instead_of_doomed_normal_send(monkeypatch, capsys, direction):
    ctx, calls = _interrupted_resume(monkeypatch, direction)
    with pytest.raises(SystemExit) as exc:
        workflow._resume_interrupted_receive(ctx)
    out = capsys.readouterr().out
    assert exc.value.code == 2
    assert "clear" not in calls
    assert "Continuing with normal replication" not in out
    assert "resume token was kept" in out
    assert "clear token and continue" in out
    assert workflow.GENERIC_RECV_EINVAL_HINT in out
    assert calls[0] == ("token", {} if direction == "pull" else {"remote_user": "root", "remote_host": "host", "remote_port": "22"})


def test_failed_resume_from_transient_error_stays_retryable(monkeypatch):
    ctx, _ = _interrupted_resume(monkeypatch, error="Pipeline stalled: no data transferred for 120s.")
    with pytest.raises(SystemExit) as exc:
        workflow._resume_interrupted_receive(ctx)
    assert exc.value.code == 1


def test_resume_blocked_by_destination_snapshots_is_skipped_and_explained(monkeypatch, capsys):
    ctx, calls = _interrupted_resume(monkeypatch, blocking=["tank/dst@2026-10-26-110000"])
    with pytest.raises(SystemExit) as exc:
        workflow._resume_interrupted_receive(ctx)
    out = capsys.readouterr().out
    assert exc.value.code == 2
    assert "resume" not in calls and "clear" not in calls
    assert "tank/dst@2026-10-26-110000" in out
    assert "zfs receive -A tank/dst" in out
    assert "clear token and continue" not in out


def test_blocked_resume_clears_token_and_continues_when_authorised(monkeypatch):
    ctx, calls = _interrupted_resume(monkeypatch, blocking=["tank/dst@foreign"])
    ctx.resumeFailAllowOverwrite = True
    assert workflow._resume_interrupted_receive(ctx) is False
    assert "resume" not in calls
    assert "clear" in calls


def test_allow_overwrite_skips_blocking_check_because_resume_rolls_back(monkeypatch):
    ctx, calls = _interrupted_resume(monkeypatch)
    ctx.allowOverwrite = True
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: pytest.fail("should not check"))
    monkeypatch.setattr(workflow, "resume_receive_pull", lambda *args, **kwargs: calls.append(("resume", kwargs["forceOverwrite"])) or (True, ""))
    monkeypatch.setattr(workflow, "_persist_lastrun", lambda task_name: None)
    monkeypatch.setattr(workflow, "_load_snapshot_inventory", lambda c: None)
    assert workflow._resume_interrupted_receive(ctx) is False
    assert ("resume", True) in calls


def test_explain_generic_recv_error_only_for_misleading_message(monkeypatch):
    ctx = ReplicationRun()
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    assert workflow._explain_generic_recv_error(ctx, "tank/dst", "cannot receive: dataset is busy") == ""
    assert workflow._explain_generic_recv_error(ctx, "tank/dst", "Kernel modules must be upgraded") == workflow.GENERIC_RECV_EINVAL_HINT
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: ["tank/dst@a", "tank/dst@b", "tank/dst@c", "tank/dst@d"])
    msg = workflow._explain_generic_recv_error(ctx, "tank/dst", "kernel modules must be upgraded")
    assert "4 snapshot(s)" in msg and "(+1 more)" in msg


def _failed_transfer(code):
    def send():
        raise SystemExit(code)
    return send


def test_failed_incremental_transfer_blocked_by_destination_snapshot_stops_retries(monkeypatch, capsys):
    ctx = ReplicationRun()
    ctx.destFilesystem = "tank/dst"
    ctx.incrementalSnapName = "src@base"
    notes = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: ["tank/dst@foreign"])
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: notes.append(payload))
    with pytest.raises(SystemExit) as exc:
        workflow._run_transfer(ctx, _failed_transfer(1))
    assert exc.value.code == 2
    assert "tank/dst@foreign" in capsys.readouterr().out
    assert notes[0]["event"] == "zfs_replication_failed"


@pytest.mark.parametrize("incremental,force,blocking", [("src@base", False, None), ("", False, ["x@y"]), ("src@base", True, ["x@y"])])
def test_failed_transfer_keeps_original_exit_when_not_blocked(monkeypatch, incremental, force, blocking):
    ctx = ReplicationRun()
    ctx.destFilesystem = "tank/dst"
    ctx.incrementalSnapName = incremental
    ctx.forceOverwrite = force
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: blocking)
    monkeypatch.setattr(workflow, "_replicated_dest_changes", lambda ctx: [])
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: pytest.fail("unexpected notification"))
    with pytest.raises(SystemExit) as exc:
        workflow._run_transfer(ctx, _failed_transfer(1))
    assert exc.value.code == 1


def test_main_routes_unexpected_exception_to_failure_handler(monkeypatch):
    seen = []
    monkeypatch.setattr(replication_main, "run_replication", lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(replication_main, "handle_failure", lambda ctx, error: seen.append((ctx, error)))
    replication_main.main()
    assert len(seen) == 1
    assert isinstance(seen[0][1], RuntimeError)


def _failure_stubs(monkeypatch, notifications):
    monkeypatch.setattr(workflow, "get_receive_resume_token", lambda *args, **kwargs: "")
    monkeypatch.setattr(workflow, "send_houston_notification", notifications.append)
    monkeypatch.setattr(workflow, "print_transfer_summary", lambda *args, **kwargs: None)


def test_failure_handler_reports_missing_command_without_traceback(monkeypatch, capsys):
    notifications = []
    _failure_stubs(monkeypatch, notifications)
    error = FileNotFoundError(2, "No such file or directory", "mbuffer")
    try:
        raise error
    except FileNotFoundError:
        with pytest.raises(SystemExit) as exc:
            workflow.handle_failure(ReplicationRun(), error)
    out = capsys.readouterr().out
    assert exc.value.code == 2
    assert "Required command 'mbuffer' is not installed on this host" in out
    assert "Traceback" not in out
    assert "mbuffer" in notifications[0]["errors"]


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory", "/etc/missing.json"),
        FileNotFoundError("no filename"),
        RuntimeError("boom"),
    ],
)
def test_failure_handler_keeps_traceback_for_other_errors(monkeypatch, capsys, error):
    _failure_stubs(monkeypatch, [])
    try:
        raise error
    except Exception:
        with pytest.raises(SystemExit) as exc:
            workflow.handle_failure(ReplicationRun(), error)
    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "Traceback" in out
    assert "is not installed on this host" not in out


@pytest.mark.parametrize("held,expect_busy_hint", [(True, False), (False, True)])
def test_failure_handler_reports_destroy_error_without_traceback(monkeypatch, capsys, held, expect_busy_hint):
    _failure_stubs(monkeypatch, [])
    error = workflow.SnapshotDestroyError("cannot destroy snapshot d@s1: dataset is busy", held=held)
    try:
        raise error
    except workflow.SnapshotDestroyError:
        with pytest.raises(SystemExit) as exc:
            workflow.handle_failure(ReplicationRun(), error)
    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "Traceback" not in out
    assert ("Dataset busy:" in out) is expect_busy_hint


def test_apply_retention_skips_two_phase_progress_when_both_disabled(monkeypatch):
    ctx = ReplicationRun()
    ctx.taskName = "task-a"
    ctx.sourceFilesystem = "tank/source"
    ctx.destFilesystem = "tank/dest"
    ctx.sourceRetentionTime = 0
    ctx.sourceRetentionUnit = ""
    ctx.destinationRetentionTime = 0
    ctx.destinationRetentionUnit = ""
    ctx.schedule_data = None
    ctx.tier_idx = None

    prune_calls = []
    monkeypatch.setattr(workflow, "prune_snapshots_by_retention", lambda *args, **kwargs: prune_calls.append((args, kwargs)) or 0)
    monkeypatch.setattr(workflow, "_clear_pending_full_send", lambda task_name: None)
    monkeypatch.setattr(workflow, "open", lambda *args, **kwargs: io.StringIO(), raising=False)

    messages = []
    monkeypatch.setattr(workflow.notifier, "notify", lambda message: messages.append(message))

    workflow._apply_retention(ctx)

    assert ctx.current_pct == 100
    assert prune_calls == []
    assert any("Retention not configured on source or destination. Skipping pruning. 100% complete" in m for m in messages)
    assert messages[-1] == "STATUS=ZFS replication task completed. 100% complete"


@pytest.mark.parametrize("manual,expect_prune", [(True, False), (False, True)])
def test_manual_run_of_multi_tier_task_skips_retention(monkeypatch, manual, expect_prune):
    for key in list(workflow.os.environ):
        if key.startswith("zfsRepConfig_") or key in ("taskName", "scheduleJsonPath"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("taskName", "job-a")
    monkeypatch.setenv("scheduleJsonPath", "/etc/systemd/system/x.json")
    monkeypatch.setenv("zfsRepConfig_sourceDataset_pool", "tank")
    monkeypatch.setenv("zfsRepConfig_destDataset_pool", "backup")
    monkeypatch.setattr(workflow, "_apply_tcp_tuning", lambda: None)
    monkeypatch.setattr(workflow.os, "remove", lambda path: None)
    monkeypatch.setattr(workflow.os.path, "isfile", lambda path: manual and "houston-scheduler-manual" in path)
    hourly = {"retention": {"source": {"retentionTime": 1, "retentionUnit": "days"}}}
    monthly = {"retention": {"source": {"retentionTime": 1, "retentionUnit": "years"}}}
    monkeypatch.setattr(workflow, "load_schedule_json", lambda path: {"intervals": [hourly, monthly]})
    monkeypatch.setattr(workflow, "match_current_tier", lambda intervals, now: 0)
    prune_calls = []
    monkeypatch.setattr(workflow, "prune_snapshots_by_retention", lambda *args, **kwargs: prune_calls.append(kwargs) or 0)
    monkeypatch.setattr(workflow, "_clear_pending_full_send", lambda task_name: None)
    monkeypatch.setattr(workflow, "open", lambda *args, **kwargs: io.StringIO(), raising=False)

    ctx = ReplicationRun()
    workflow._initialize_run(ctx)
    workflow._apply_retention(ctx)

    assert bool(prune_calls) is expect_prune



def _p02_ctx(monkeypatch, layout_lines, written_lines="", source=None, dest=None):
    """Recursive pull into P02 holding backup-only datasets, modelled on the P02 incident."""
    ctx = ReplicationRun()
    ctx.sourceFilesystem = "P01"
    ctx.destFilesystem = "P02"
    ctx.isRecursiveSnap = True
    ctx.autoRecover = False
    ctx.incrementalSnapName = "P01@job-base"
    ctx.sourceSnapshots = [snap("P01@job-base", "g1", 1), snap("P01/proj@job-base", "g2", 1), snap("P01/new@job-next", "g3", 2)]
    ctx.destinationSnapshots = [
        snap("P02@job-base", "g1", 1),
        snap("P02/proj@job-base", "g2", 1),
        snap("P02/SEV2@local", "z1", 1),
    ]
    _stub_side_list(monkeypatch, {
        "P01": source or ["P01", "P01/proj", "P01/new"],
        "P02": dest or ["P02", "P02/proj", "P02/new", "P02/SEV2", "P02/parked", "P02/parked/INV3", "P02/moved", "P02/hidden"],
    })

    def fake_dest_run(ctx, args, timeout=30):
        if "mountpoint,canmount" in args:
            return _ZfsProc(0, layout_lines)
        if "written" in args:
            return _ZfsProc(0, written_lines)
        raise AssertionError(f"unexpected command {args}")

    monkeypatch.setattr(workflow, "_dest_run", fake_dest_run)
    return ctx


_P02_LAYOUT = "".join(
    f"{name}\t{prop}\t{value}\n"
    for name, mountpoint, canmount in [
        ("P02", "/P02", "on"),
        ("P02/proj", "/P02/proj", "on"),
        ("P02/new", "/P02/new", "on"),
        ("P02/SEV2", "/P02/SEV2", "on"),
        ("P02/parked", "/P02/parked", "on"),
        ("P02/parked/INV3", "/P02/parked/INV3", "on"),
        ("P02/moved", "/P02-local/moved", "on"),
        ("P02/hidden", "/P02/hidden", "off"),
    ]
    for prop, value in (("mountpoint", mountpoint), ("canmount", canmount))
)


def test_backup_only_datasets_mounted_in_replicated_root_are_flagged(monkeypatch):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT)
    hazards = workflow._mounts_inside_replicated_tree(ctx)
    # Moved and unmountable datasets are safe, and INV3's folder lives in its backup-only parent.
    assert hazards == [
        ("P02/SEV2", "/P02/SEV2", "P02", "/P02-local/SEV2"),
        ("P02/parked", "/P02/parked", "P02", "/P02-local/parked"),
    ]


def test_mount_warning_prints_the_commands_that_fix_it(monkeypatch, capsys):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT)
    workflow._warn_mounts_inside_replicated_tree(ctx)
    out = capsys.readouterr().out
    assert "zfs set mountpoint=/P02-local/SEV2 P02/SEV2" in out
    assert "readonly=on on P02" in out


def test_mount_warning_is_quiet_when_layouts_match(monkeypatch, capsys):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT, dest=["P02", "P02/proj", "P02/new"])
    workflow._warn_mounts_inside_replicated_tree(ctx)
    assert capsys.readouterr().out == ""


def test_changed_destination_lists_only_datasets_the_receive_needs(monkeypatch):
    written = "P02\t443520\nP02/proj\t0\nP02/new\t262144\nP02/SEV2\t999\nP02/proj/%recv\t5\n"
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT, written)
    # P02/new has no snapshot yet (full stream) and P02/SEV2 is never received into.
    assert workflow._replicated_dest_changes(ctx) == [("P02", 443520, "P02@job-base")]


def test_receive_into_changed_destination_stops_retries_and_explains(monkeypatch, capsys):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT, "P02\t443520\nP02/proj\t0\n")
    notes = []
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "send_houston_notification", notes.append)
    with pytest.raises(SystemExit) as exc:
        workflow._run_transfer(ctx, _failed_transfer(1))
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "will not be retried" in out
    assert "P02/SEV2 at /P02/SEV2" in out
    assert "zfs rollback P02@job-base" in out
    assert notes[0]["event"] == "zfs_replication_failed"


def test_receive_failure_with_clean_destination_keeps_retrying(monkeypatch):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT, "P02\t0\nP02/proj\t0\n")
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: pytest.fail("unexpected notification"))
    with pytest.raises(SystemExit) as exc:
        workflow._run_transfer(ctx, _failed_transfer(1))
    assert exc.value.code == 1


@pytest.mark.parametrize("metadata_only,expected", [(True, 1), (False, 2)])
def test_auto_recover_keeps_retrying_when_the_change_is_only_metadata(monkeypatch, metadata_only, expected):
    ctx = _p02_ctx(monkeypatch, _P02_LAYOUT, "P02\t443520\nP02/proj\t0\n")
    ctx.autoRecover = True
    monkeypatch.setattr(workflow, "_snapshots_blocking_receive", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "_dest_changes_are_metadata_only", lambda ctx, latest: metadata_only)
    monkeypatch.setattr(workflow, "send_houston_notification", lambda payload: None)
    with pytest.raises(SystemExit) as exc:
        workflow._run_transfer(ctx, _failed_transfer(1))
    assert exc.value.code == expected
