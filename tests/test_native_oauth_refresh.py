import configparser
import json
import stat
from pathlib import Path

import pytest

from test_security_hardening import FE_SCRIPTS, REPO_ROOT, SYS_SCRIPTS, _load_module, requires_source_checkout

PROXY = "https://auth.example.invalid/oauth/token/drive"
EXPIRED = json.dumps({"access_token": "old", "refresh_token": "refresh", "expiry": "2000-01-01T00:00:00Z"})


def write_creds(path, entry):
    path.write_text(json.dumps({"drive": entry}))
    return str(path)


def read_conf(path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path)
    return parser


@requires_source_checkout
@pytest.mark.parametrize("script", ["create-rclone-remote.py", "update-rclone-remote.py"])
@pytest.mark.parametrize("entry, supplied, expected", [
    # Packaged 45Drives client: proxy token_url, secret never written.
    ({"client_id": "builtin", "token_url": PROXY}, {}, {"client_id": "builtin", "token_url": PROXY}),
    ({"client_id": "builtin", "token_url": PROXY}, {"client_id": "builtin", "client_secret": "old-builtin"},
     {"client_id": "builtin", "token_url": PROXY}),
    # Custom client keeps its own credentials and never inherits the proxy or a default secret.
    ({"client_id": "builtin", "token_url": PROXY}, {"client_id": "custom"}, {"client_id": "custom"}),
    # Editing a migrated remote round-trips its proxy URL; switching to a custom client drops it.
    ({"client_id": "builtin", "token_url": PROXY}, {"client_id": "custom", "token_url": PROXY},
     {"client_id": "custom"}),
    ({"client_id": "builtin", "client_secret": "default"}, {"client_id": "custom", "client_secret": "mine"},
     {"client_id": "custom", "client_secret": "mine"}),
    # Admin-managed credential file without token_url keeps the direct-provider behavior.
    ({"client_id": "admin", "client_secret": "admin-secret"}, {},
     {"client_id": "admin", "client_secret": "admin-secret"}),
])
def test_remote_writers_route_only_the_packaged_client_through_the_proxy(tmp_path, script, entry, supplied, expected):
    mod = _load_module(script.replace("-", "_")[:-3], FE_SCRIPTS / script)
    mod.CLIENT_CREDS_PATH = write_creds(tmp_path / "creds.json", entry)
    conf = tmp_path / "rclone.conf"
    remote = {"name": "gd", "type": "drive", "authParams": dict(supplied, token=EXPIRED)}
    if script.startswith("create"):
        mod.save_remote_to_conf(remote, str(conf), None, None)
    else:
        conf.write_text("[gd]\ntype = drive\nclient_id = builtin\nclient_secret = old-builtin\n")
        mod.edit_remote_in_conf("gd", remote, str(conf), None, None)
    section = dict(read_conf(conf)["gd"])
    for key in ("client_id", "client_secret", "token_url"):
        assert section.get(key) == expected.get(key), key


@pytest.fixture
def cloudsync(tmp_path, monkeypatch):
    mod = _load_module("cloudsync_native_refresh", SYS_SCRIPTS / "cloudsync-script.py")
    conf = tmp_path / "rclone" / "rclone.conf"
    conf.parent.mkdir(mode=0o700)
    monkeypatch.setattr(mod, "RCLONE_CONF_PATH", str(conf))
    monkeypatch.setattr(mod, "CLIENT_CREDS_PATH", write_creds(tmp_path / "creds.json",
                                                              {"client_id": "builtin", "token_url": PROXY}))
    posts = []
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: posts.append(a) or pytest.fail("legacy refresh"))
    mod.posts = posts
    mod.conf = conf
    return mod


def run_validation(mod, section_text):
    mod.conf.write_text("[gd]\ntype = drive\n" + section_text + "token = " + EXPIRED + "\n")
    mod.conf.chmod(0o644)
    mod.validate_and_refresh_token(mod.load_rclone_config(), "gd")
    return dict(read_conf(mod.conf)["gd"])


def test_cloudsync_migrates_builtin_remote_and_skips_legacy_refresh(cloudsync):
    section = run_validation(cloudsync, "client_id = builtin\nclient_secret = old-builtin\n")
    assert section["token_url"] == PROXY and "client_secret" not in section
    assert json.loads(section["token"])["refresh_token"] == "refresh"
    assert stat.S_IMODE(cloudsync.conf.stat().st_mode) == 0o600
    assert cloudsync.posts == []


def test_cloudsync_never_sends_custom_client_tokens_to_builtin_server(cloudsync):
    section = run_validation(cloudsync, "client_id = custom\nclient_secret = mine\n")
    assert section["client_secret"] == "mine" and "token_url" not in section
    assert cloudsync.posts == []


def test_cloudsync_keeps_legacy_refresh_for_remotes_without_client_settings(cloudsync, monkeypatch):
    called = []
    monkeypatch.setattr(cloudsync, "refresh_token_via_server", lambda *a: called.append(a[1]))
    run_validation(cloudsync, "")
    assert called == ["gd"]


def test_packaging_no_longer_injects_oauth_client_secrets():
    template = REPO_ROOT / "system_files/etc/45drives/houston/scheduler/cloud-sync-client-creds-template.json"
    if not template.is_file():
        # Installed appliance: check the deployed credential file instead of packaging sources.
        installed = Path("/etc/45drives/houston/scheduler")
        template = next((p for p in (installed / "cloud-sync-client-creds.json",
                                     installed / "cloud-sync-client-creds-template.json") if p.is_file()), None)
        if template is None:
            pytest.skip("no packaging sources or installed OAuth client file")
    entries = json.loads(template.read_text())
    assert all("client_secret" not in e and e["token_url"].startswith("https://") for e in entries.values())
    for target in (REPO_ROOT / "packaging").glob("*/*"):
        if target.name in ("rules", "main.spec.j2"):
            assert "CLIENT_SECRET" not in target.read_text(), target
