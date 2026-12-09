import configparser
import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SYS_SCRIPTS = REPO_ROOT / "system_files" / "opt" / "45drives" / "houston" / "scheduler" / "scripts"
if not SYS_SCRIPTS.is_dir():
    SYS_SCRIPTS = REPO_ROOT / "scripts"
PACKAGED_CONF = SYS_SCRIPTS.parent / "scheduler.conf"


def _load_merge():
    spec = importlib.util.spec_from_file_location(
        "merge_scheduler_conf", str(SYS_SCRIPTS / "merge-scheduler-conf.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


merge_conf = _load_merge()

# Exactly what migrate-retry-settings.write_config() leaves behind after a UI save.
UI_SAVED = """# Houston Scheduler Global Settings

[retry]
restart_sec = 17
start_limit_burst = 2

[ui]
status_poll_ms = 4000
progress_poll_ms = 2500

[concurrency]
max_per_host = 11

"""


def _read(path):
    parser = configparser.ConfigParser()
    parser.read(str(path))
    return parser


def test_upgrade_keeps_custom_values_and_packaged_comments(tmp_path):
    conf = tmp_path / "scheduler.conf"
    backup = tmp_path / ".scheduler.conf.pre-upgrade"
    conf.write_text(PACKAGED_CONF.read_text())
    backup.write_text(UI_SAVED)

    assert merge_conf.main(["merge", str(backup), str(conf)]) == 0

    merged = _read(conf)
    assert merged.get("retry", "restart_sec") == "17"
    assert merged.get("retry", "start_limit_burst") == "2"
    assert merged.get("concurrency", "max_per_host") == "11"
    assert merged.get("ui", "status_poll_ms") == "4000"
    assert merged.get("ui", "progress_poll_ms") == "2500"
    assert "# Maximum retry attempts before giving up" in conf.read_text()
    assert not backup.exists()


def test_options_new_in_package_survive_merge(tmp_path):
    conf = tmp_path / "scheduler.conf"
    backup = tmp_path / "backup"
    conf.write_text("[retry]\nrestart_sec = 5\nnew_option = 9\n")
    backup.write_text("[retry]\nrestart_sec = 30\n")

    assert merge_conf.main(["merge", str(backup), str(conf)]) == 0

    merged = _read(conf)
    assert merged.get("retry", "restart_sec") == "30"
    assert merged.get("retry", "new_option") == "9"


def test_multiline_retry_values_survive_merge(tmp_path):
    conf = tmp_path / "scheduler.conf"
    backup = tmp_path / "backup"
    conf.write_text("[retry]\nrestart_sec = 5\n")
    backup.write_text("[retry]\nrestart_sec =\n    17\n")

    assert merge_conf.main(["merge", str(backup), str(conf)]) == 0

    merged = _read(conf)
    assert merged.getint("retry", "restart_sec") == 17
    assert not backup.exists()


def test_invalid_backup_keeps_defaults_and_backup(tmp_path):
    conf = tmp_path / "scheduler.conf"
    backup = tmp_path / "backup"
    conf.write_text(PACKAGED_CONF.read_text())
    backup.write_text("restart_sec = 17\n")

    assert merge_conf.main(["merge", str(backup), str(conf)]) == 1

    assert conf.read_text() == PACKAGED_CONF.read_text()
    assert backup.exists()
