#!/usr/bin/env python3
import argparse
import configparser
import json
import re
import sys
import tempfile
from typing import Optional, Tuple, Dict, Any
import os
import pwd

CLIENT_CREDS_PATH = "/etc/45drives/houston/scheduler/cloud-sync-client-creds.json"
_SAFE_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. +@-]{0,63}$")
_SAFE_REMOTE_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,63}$")
_SAFE_OPTION_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_ini_remote(name: str, remote_type: str) -> Tuple[str, str]:
    n = str(name or "").strip()
    t = str(remote_type or "").strip()
    if not _SAFE_REMOTE_NAME_RE.fullmatch(n) or any(c in n for c in ("\r", "\n", "\x00", "[", "]")):
        raise ValueError(f"Invalid remote name: {name!r}")
    if not _SAFE_REMOTE_TYPE_RE.fullmatch(t) or any(c in t for c in ("\r", "\n", "\x00", "[", "]")):
        raise ValueError(f"Invalid remote type: {remote_type!r}")
    return n, t


def _validate_ini_option(key: str, value: str) -> Tuple[str, str]:
    k = str(key or "").strip()
    v = str(value)
    if not _SAFE_OPTION_KEY_RE.fullmatch(k):
        raise ValueError(f"Invalid rclone option key: {key!r}")
    if any(c in v for c in ("\r", "\n", "\x00")):
        raise ValueError(f"Invalid control character in value for option {k!r}")
    return k, v


def load_client_creds() -> Dict[str, Any]:
    """
    Load packaged OAuth client credentials from JSON.
    Returns {} if the file is missing or invalid.
    """
    try:
        with open(CLIENT_CREDS_PATH, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _normalize_param_value(v: Any) -> Any:
    """
    Normalize how auth param values are represented:
    - If v is a dict with a 'value' key, return that.
    - Otherwise return v unchanged.
    """
    if isinstance(v, dict) and "value" in v:
        return v.get("value")
    return v


def _is_blank(v: Any) -> bool:
    """
    Return True if the value should be treated as 'not provided' by the user.
    """
    v = _normalize_param_value(v)

    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    if isinstance(v, (list, dict)):
        return len(v) == 0
    return False


def _merge_default_client_creds(
    auth_params: Dict[str, Any],
    remote_type: str,
) -> None:
    """
    Merge packaged OAuth client defaults when the user left them blank.
    """
    client_creds = load_client_creds()
    backend_key = str(remote_type).lower()
    defaults = client_creds.get(backend_key) or {}

    builtin_id = _normalize_param_value(defaults.get("client_id"))
    supplied_id = _normalize_param_value(auth_params.get("client_id"))
    token_url = _normalize_param_value(defaults.get("token_url"))
    if not _is_blank(supplied_id) and str(supplied_id).strip() != str(builtin_id or "").strip():
        # A custom client must never be paired with the built-in secret or token proxy;
        # edits round-trip stored keys, so drop a proxy URL left from the built-in client.
        supplied_url = _normalize_param_value(auth_params.get("token_url"))
        if not _is_blank(token_url) and str(supplied_url or "").strip() == str(token_url).strip():
            auth_params.pop("token_url", None)
        return

    # A packaged token_url marks the 45Drives client: its secret stays on the auth
    # server, and rclone refreshes through the proxy, including mid-transfer.
    if not _is_blank(token_url) and not _is_blank(builtin_id):
        auth_params["client_id"] = builtin_id
        auth_params["token_url"] = token_url
        auth_params.pop("client_secret", None)
        return

    for field in ("client_id", "client_secret"):
        if _is_blank(auth_params.get(field)):
            default_value = defaults.get(field)
            if not _is_blank(default_value):
                auth_params[field] = default_value


def _apply_drive_oauth_scope(
    auth_params: Dict[str, Any],
    remote_type: str,
) -> None:
    """
    Pin Google Drive OAuth remotes to the scope their token actually carries.

    Tokens issued by the 45Drives OAuth service only grant 'drive.file'. Writing
    any wider scope makes rclone resolve the Drive root via files.get("root"),
    which Google rejects with 403 ACCESS_TOKEN_SCOPE_INSUFFICIENT. rclone only
    falls back to the literal "root" alias on a 404, so it aborts instead.
    Pinning root_folder_id skips that lookup entirely.
    """
    if str(remote_type).lower() != "drive":
        return

    # Service-account remotes authenticate separately and may hold a wider scope.
    if _is_blank(auth_params.get("token")) or not _is_blank(auth_params.get("service_account_file")):
        return

    auth_params["scope"] = "drive.file"
    if _is_blank(auth_params.get("root_folder_id")):
        auth_params["root_folder_id"] = "root"


def _expand_user_config(
    user_arg: Optional[str],
    config_arg: Optional[str],
) -> Tuple[str, Optional[int], Optional[int]]:
    """
    Decide rclone.conf path, and return (path, uid, gid) for optional chown.
    If config_arg is given, use that and do not chown.
    If user_arg is given, use that user's XDG config dir and chown to that user (if run as root).
    Otherwise, use current euid's home / XDG without chown.
    """
    if config_arg:
        return (config_arg, None, None)

    if user_arg:
        p = pwd.getpwnam(user_arg)
        home = p.pw_dir
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        return (os.path.join(xdg, "rclone", "rclone.conf"), p.pw_uid, p.pw_gid)

    # Default: current euid's home / XDG
    home = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return (os.path.join(xdg, "rclone", "rclone.conf"), None, None)


def _ensure_parent(conf_path: str, uid: Optional[int], gid: Optional[int]) -> None:
    """
    Ensure the parent directory exists. Only directories created here are restricted to 0700
    and chowned; existing parents (e.g. /etc for --config /etc/rclone.conf) keep their mode/owner.
    """
    d = os.path.abspath(os.path.dirname(conf_path))
    created = []
    probe = d
    while probe and not os.path.isdir(probe):
        created.append(probe)
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    os.makedirs(d, mode=0o700, exist_ok=True)
    for path in reversed(created):
        try:
            os.chmod(path, 0o700)
        except PermissionError:
            pass
        try:
            if uid is not None and os.geteuid() == 0:
                os.chown(path, uid, gid if gid is not None else uid)
        except PermissionError:
            # best-effort; ignore if we can't chown
            pass


def _write_config_atomic(
    conf_path: str,
    cfg: configparser.ConfigParser,
    uid: Optional[int],
    gid: Optional[int],
) -> None:
    """
    Write config to a mode-0600 temp file then atomically replace the target.
    Optionally chown the file when running as root.
    """
    _ensure_parent(conf_path, uid, gid)
    d = os.path.dirname(conf_path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".rclone.conf.", suffix=".tmp", dir=d)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            cfg.write(f)
        try:
            if uid is not None and os.geteuid() == 0:
                os.chown(tmp, uid, gid if gid is not None else uid)
        except PermissionError:
            pass
        os.replace(tmp, conf_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def edit_remote_in_conf(
    old_name: str,
    updated_remote: Dict[str, Any],
    conf_path: str,
    uid: Optional[int],
    gid: Optional[int],
) -> None:
    cfg = configparser.ConfigParser()
    cfg.read(conf_path)

    new_name, remote_type = _validate_ini_remote(updated_remote["name"], updated_remote["type"])
    auth_params = updated_remote["authParams"]

    if not cfg.has_section(old_name):
        raise ValueError(f"Remote '{old_name}' not found")

    if old_name != new_name:
        if cfg.has_section(new_name):
            raise ValueError(f"Remote '{new_name}' already exists")
        cfg[new_name] = cfg[old_name]
        cfg.remove_section(old_name)

    cfg.set(new_name, "type", remote_type)

    # wipe old keys (except type) so removed fields don't linger
    for k in list(cfg[new_name].keys()):
        if k != "type":
            cfg.remove_option(new_name, k)

    # Merge in default client_id/client_secret if user did not provide values
    # (handles dict-with-value and whitespace-only strings correctly)
    _merge_default_client_creds(auth_params, remote_type)
    _apply_drive_oauth_scope(auth_params, remote_type)

    for k, v in auth_params.items():
        v = _normalize_param_value(v)
        if isinstance(v, (dict, list)):
            v = json.dumps(v)
        if v not in (None, "", []):
            clean_k, clean_v = _validate_ini_option(k, str(v))
            cfg.set(new_name, clean_k, clean_v)

    _write_config_atomic(conf_path, cfg, uid, gid)
    print(f"Remote '{old_name}' updated as '{new_name}' in {conf_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Edit CloudSyncRemote in rclone.conf"
    )
    parser.add_argument("--old_name", required=True)
    parser.add_argument("--data", help="JSON payload (prefer --data-stdin)")
    parser.add_argument("--data-stdin", action="store_true", help="Read JSON payload from stdin")
    parser.add_argument("--user")
    parser.add_argument("--config")
    args = parser.parse_args()

    raw_data = sys.stdin.read() if args.data_stdin else args.data
    if not raw_data:
        parser.error("One of --data-stdin or --data is required")

    path, uid, gid = _expand_user_config(args.user, args.config)
    updated = json.loads(raw_data)
    edit_remote_in_conf(args.old_name, updated, path, uid, gid)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(str(e))
        sys.exit(1)
