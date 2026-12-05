"""Configuration loading, token resolution and file-permission hardening.

Security model
--------------
* the ostore bearer token is **never** required to live in a file: resolution
  order is ``$OSTORE_TOKEN`` -> OS keychain -> config file (mode 0600);
* the config file must be 0600 and owned by the current user, otherwise the run
  refuses to start (`--fix-perms` repairs it);
* state/keys are written with 0600 and directories with 0700;
* every secret is registered for log redaction (see :mod:`logutil`).
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any

DEFAULT_CONFIG = os.path.expanduser("~/.config/nmem-ostore-backup/config.json")
DEFAULT_STATE_DIR = os.path.expanduser("~/var/nmem-backups/state")
KEYCHAIN_SERVICE = "nmem-ostore-backup"
KEYCHAIN_RESTORE_SERVICE = "nmem-ostore-backup-restore"

DEFAULTS: dict[str, Any] = {
    "backend": "ostore",
    "ostore": {"port": 18781, "ssh_host": "cc", "host": "127.0.0.1",
               "remote_root": "nmem/v3", "jobs": 4},
    "local": {"root": "~/var/nmem-backup-store"},
    "remote_root": "nmem/v3",
    "nmem_url": "http://127.0.0.1:14242",
    "base_days": 7,
    "keep_bases": 2,
    "keep_deltas": 240,
    "rebase_ratio": 0.35,
    "chunk_size": 1024 * 1024,
    "jobs": 4,
    "freshness_max_age": 3 * 3600 + 1800,
    "precheck": True,
    # The probe watches memory writes and Working Memory. Relation-only edits
    # (e.g. a semantic link added by hand) are invisible to /fs/find and produce no
    # feed event, so this bounds how long they can stay unpublished: a quiet cycle
    # still forces a full export once the last one is older than this.
    "precheck_max_skip": 10800,
    "token_source": "auto",
    "backup_dir": os.path.expanduser("~/var/nmem-backups"),
    "state_dir": DEFAULT_STATE_DIR,
    "log_path": os.path.expanduser("~/var/nmem-backups/backup.log"),
    "keep_local_zips": 2,
    "notify_url": "",
    "notify_token_service": "nmem-edge-notify",
    "notify_timeout": 5,
}

SECRET_KEYS = ("token",)


class ConfigError(RuntimeError):
    pass


@dataclass
class Config:
    values: dict[str, Any] = field(default_factory=dict)
    path: str = DEFAULT_CONFIG
    token: str = ""
    restore_token: str = ""
    warnings: list[str] = field(default_factory=list)

    def __getattr__(self, item: str) -> Any:  # cfg.base_days etc.
        try:
            return self.values[item]
        except KeyError as exc:
            raise AttributeError(item) from exc

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    # -- derived paths ----------------------------------------------------
    @property
    def state_dir(self) -> str:
        return os.path.expanduser(self.values["state_dir"])

    @property
    def backup_dir(self) -> str:
        return os.path.expanduser(self.values["backup_dir"])

    @property
    def log_path(self) -> str:
        return os.path.expanduser(self.values["log_path"])

    @property
    def index_path(self) -> str:
        return os.path.join(self.state_dir, "index.json.gz")

    @property
    def export_state_path(self) -> str:
        return os.path.join(self.state_dir, "last-export.json")

    def public_summary(self) -> dict[str, Any]:
        """Everything except secrets — safe to log/print."""
        out = {k: v for k, v in self.values.items() if k not in SECRET_KEYS}
        out["token"] = "<%s>" % (self.token_source or "missing")
        if self.restore_token:
            out["restore_token"] = "<set>"
        return out

    @property
    def token_source(self) -> str:
        return self.values.get("_token_source", "")

    @property
    def restore_token_source(self) -> str:
        return self.values.get("_restore_token_source", self.token_source)

    @property
    def jobs(self) -> int:
        section = self.values.get(self.values.get("backend", "ostore")) or {}
        return int((section or {}).get("jobs", self.values.get("jobs", 4)))


# --------------------------------------------------------------------- helpers
def _mode(path: str) -> int:
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return -1


def enforce_private(path: str, fix: bool = False, want_file: bool = True) -> None:
    """Refuse (or repair) files/dirs that other users can read."""
    if not os.path.exists(path):
        return
    mode = _mode(path)
    limit = 0o600 if want_file else 0o700
    if mode & ~limit == 0:
        return
    if fix:
        os.chmod(path, limit)
        return
    raise ConfigError(
        "%s has mode %o, must be %o (run with --fix-perms to repair)"
        % (path, mode, limit))


def write_private(path: str, data: str | bytes) -> None:
    """Write a file with 0600 permissions, atomically."""
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data.encode() if isinstance(data, str) else data)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    os.chmod(path, 0o600)


# --------------------------------------------------------------------- keychain
def keychain_get(service: str, account: str = os.environ.get("USER", "")) -> str | None:
    """Return a secret from the login keychain (macOS), or None."""
    if not sys.platform == "darwin":
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def keychain_put(service: str, secret: str, account: str = os.environ.get("USER", "")) -> bool:
    if not sys.platform == "darwin":
        return False
    try:
        out = subprocess.run(
            ["security", "add-generic-password", "-s", service, "-a", account,
             "-w", secret, "-U"],
            capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def keychain_delete(service: str, account: str = os.environ.get("USER", "")) -> bool:
    if not sys.platform == "darwin":
        return False
    out = subprocess.run(
        ["security", "delete-generic-password", "-s", service, "-a", account],
        capture_output=True, text=True, timeout=15, check=False)
    return out.returncode == 0


# ------------------------------------------------------------------ token lookup
def resolve_token(raw: dict[str, Any], cfg: Config, which: str = "token") -> str | None:
    """env -> keychain -> config file, honouring `token_source`."""
    source = str(raw.get("token_source", "auto")).lower()
    env_names = ("OSTORE_TOKEN", "OSTORE_RESTORE_TOKEN") if which == "token" else (
        "OSTORE_RESTORE_TOKEN",)
    service = KEYCHAIN_SERVICE if which == "token" else KEYCHAIN_RESTORE_SERVICE

    slot = "_token_source" if which == "token" else "_restore_token_source"
    if source in ("auto", "env"):
        for name in env_names:
            value = os.environ.get(name)
            if value:
                cfg.values[slot] = "env:" + name
                return value
    if source in ("auto", "keychain"):
        value = keychain_get(service)
        if value:
            cfg.values[slot] = "keychain:" + service
            return value
    if source in ("auto", "file"):
        value = raw.get(which)
        if isinstance(value, str) and value.strip():
            cfg.values[slot] = "file:" + cfg.path
            return value.strip()
    if source == "keychain":
        raise ConfigError(
            "token_source=keychain but %r is not in the keychain; run "
            "`nmem-ostore-backup doctor --migrate-token`" % service)
    return None


# ----------------------------------------------------------------------- loader
def load(path: str = DEFAULT_CONFIG, which: tuple[str, ...] = ("token",),
         fix_perms: bool = False) -> Config:
    path = os.path.expanduser(path)
    cfg = Config(path=path)
    cfg.values.update(DEFAULTS)

    raw: dict[str, Any] = {}
    if os.path.exists(path):
        enforce_private(path, fix=fix_perms, want_file=True)
        try:
            with open(path) as fh:
                raw = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ConfigError("%s is not valid JSON: %s" % (path, exc)) from exc
        if not isinstance(raw, dict):
            raise ConfigError("%s must contain a JSON object" % path)
    else:
        cfg.warnings.append("no config at %s, using defaults + env/keychain" % path)

    unknown = set(raw) - set(DEFAULTS) - set(SECRET_KEYS) - {"restore_token", "token_source"}
    if unknown:
        cfg.warnings.append("ignoring unknown config keys: %s" % ", ".join(sorted(unknown)))

    for key, value in raw.items():
        if key in SECRET_KEYS or key in ("restore_token", "token_source"):
            continue
        if key in ("ostore", "local") and isinstance(value, dict):
            merged = dict(DEFAULTS[key])
            merged.update(value)
            cfg.values[key] = merged
        else:
            cfg.values[key] = value

    # remote_root lives next to the backend settings, but read it from there so a
    # single place describes the destination
    section = cfg.values.get(cfg.values.get("backend", "ostore")) or {}
    if isinstance(section, dict) and section.get("remote_root"):
        cfg.values["remote_root"] = section["remote_root"]

    cfg.values["token_source"] = str(raw.get("token_source", "auto")).lower()

    if "token" in which:
        token = resolve_token(raw, cfg, "token")
        if not token:
            raise ConfigError(
                "no ostore token: set $OSTORE_TOKEN, store it in the keychain "
                "(doctor --migrate-token), or put it in %s" % path)
        cfg.token = token
    if "restore_token" in which:
        cfg.restore_token = resolve_token(raw, cfg, "restore_token") or cfg.token
    return cfg


def ensure_state_dir(cfg: Config) -> None:
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    os.chmod(cfg.state_dir, 0o700)
