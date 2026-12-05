"""Command line entry points: backup / restore / check / doctor / token."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from . import __version__, config as cfgmod, logutil
from . import nmem
from .backends import BackendError, open_backend
from .backup import check as run_check
from .backup import run as run_backup
from .config import ConfigError, load


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nmem-ostore-backup",
        description="Incremental, atomic nmem -> ostore backups.")
    parser.add_argument("--config", default=cfgmod.DEFAULT_CONFIG,
                        help="config file (default: %(default)s)")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--fix-perms", action="store_true",
                        help="chmod config/state to 0600/0700 instead of failing")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("backup", help="run an incremental backup")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force-base", action="store_true", help="upload a full base now")
    p.add_argument("--force-export", action="store_true", help="ignore the change probe")
    p.add_argument("--from-zip", default=None, help="reuse an existing export")
    p.add_argument("--ts", default=None, help="override the run timestamp")
    p.add_argument("--keep-work", action="store_true")

    p = sub.add_parser("check", help="watchdog: is the backup behind the data?")
    p.set_defaults(command="check")

    p = sub.add_parser("restore", help="rebuild a tree from the remote chain")
    p.add_argument("--out", required=False)
    p.add_argument("--at", default=None, help="restore point YYYYMMDD-HHMMSS")
    p.add_argument("--zip", default=None, help="also write an importable archive")
    p.add_argument("--root", default=None, help="remote root (default: config)")
    p.add_argument("--list", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--keep-tree", action="store_true")
    p.add_argument("--no-verify", action="store_true")

    p = sub.add_parser("doctor", help="verify config, token, tunnel, chain, disk")
    p.add_argument("--migrate-token", action="store_true",
                   help="move a plaintext config token into the OS keychain")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("token", help="mint / list scoped ostore tokens")
    p.add_argument("action", choices=("mint-restore", "list"))
    p.add_argument("--label", default="nmem-restore-ro")
    p.add_argument("--store", action="store_true",
                   help="store the new token in the OS keychain")
    return parser


# ------------------------------------------------------------------ doctor bits
def _check_perms(cfg, problems, notes):
    limit = 0o600
    if os.path.exists(cfg.path):
        mode = os.stat(cfg.path).st_mode & 0o777
        if mode & ~limit:
            problems.append("config %s mode %o (want 0600)" % (cfg.path, mode))
        else:
            notes.append("config %s mode 0600" % cfg.path)
    else:
        notes.append("no config file (env/keychain only)")
    if os.path.isdir(cfg.state_dir):
        mode = os.stat(cfg.state_dir).st_mode & 0o777
        if mode & ~0o700:
            problems.append("state dir %s mode %o (want 0700)" % (cfg.state_dir, mode))


def _report(json_out: bool, problems, notes, extra):
    payload = {"ok": not problems, "problems": problems, "notes": notes, **extra}
    if json_out:
        print(json.dumps(payload, indent=1, default=str))
    else:
        for note in notes:
            print("  ok   %s" % note)
        for problem in problems:
            print("  FAIL %s" % problem)
        print("%s" % ("doctor: healthy" if not problems else "doctor: %d problem(s)"
                      % len(problems)))
    return 0 if not problems else 1


def _doctor(cfg_path: str, migrate: bool, json_out: bool) -> int:
    problems: list[str] = []
    notes: list[str] = []
    extra: dict = {}

    raw = {}
    if os.path.exists(cfg_path):
        try:
            raw = json.load(open(cfg_path))
        except Exception as exc:  # noqa: BLE001
            return _report(json_out, ["config unreadable: %s" % exc], notes, extra)

    try:
        cfg = load(cfg_path, which=("token", "restore_token"), fix_perms=False)
    except ConfigError as exc:
        return _report(json_out, [str(exc)], notes, extra)

    logutil.register_secret(cfg.token)
    logutil.register_secret(cfg.restore_token)
    _check_perms(cfg, problems, notes)
    notes.append("token source: %s" % cfg.token_source)
    if cfg.restore_token:
        notes.append("restore token source: %s" % cfg.restore_token_source)
    if cfg.restore_token and cfg.restore_token == cfg.token:
        problems.append("restore uses the root token (mint a read-only one: "
                        "`token mint-restore --store`)")

    # backend reachable + chain state
    try:
        store = open_backend(cfg)
        bases = store.dirs(cfg.remote_root + "/base")
        deltas = store.dirs(cfg.remote_root + "/delta")
        extra["chain"] = {"backend": cfg.get("backend"), "bases": bases[-2:],
                          "delta_count": len(deltas)}
        notes.append("backend %s: %d base(s), %d delta(s)"
                     % (cfg.get("backend"), len(bases), len(deltas)))
        newest = store.newest(cfg.remote_root)
        extra["newest"] = newest
        if newest.get("exists"):
            notes.append("newest object age: %ss" % newest.get("age_seconds"))
        if not bases:
            problems.append("no base in %s/base (run: backup --force-base)"
                            % cfg.remote_root)
        # a read-only credential must actually be read-only
        if (cfg.get("backend") == "ostore" and cfg.restore_token
                and cfg.restore_token != cfg.token):
            read_only = open_backend(cfg, token=cfg.restore_token)
            try:
                read_only.put_object("nmem/_ro_probe", b"x")
            except BackendError:
                notes.append("restore token is read-only (write refused)")
            else:
                problems.append("restore token can write; revoke and re-mint")
    except Exception as exc:  # noqa: BLE001
        problems.append("backend %s unreachable: %s"
                        % (cfg.get("backend"), logutil.redact(str(exc))))

    # local state freshness
    state = {}
    try:
        state = json.load(open(cfg.export_state_path))
    except Exception:
        pass
    if state.get("at_iso"):
        probe = nmem.probe(cfg.nmem_url, state["at_iso"])
        extra["nmem"] = probe
        if probe["changed"]:
            problems.append("nmem changed since last export (%s); run `backup`"
                            % probe["reason"])
        else:
            notes.append("nmem unchanged since last export %s" % state["at_iso"])
    else:
        problems.append("no successful export recorded (state/last-export.json)")

    # local disk
    try:
        total = 0
        for name in os.listdir(cfg.backup_dir):
            path = os.path.join(cfg.backup_dir, name)
            if os.path.isfile(path):
                total += os.path.getsize(path)
        extra["local_bytes"] = total
        notes.append("local backup dir %.1f MB" % (total / 1e6))
    except OSError:
        pass

    if migrate and raw.get("token"):
        if cfgmod.keychain_put(cfgmod.KEYCHAIN_SERVICE, raw["token"]):
            cfgmod.write_private(cfg_path, json.dumps(
                {k: v for k, v in raw.items() if k != "token"}, indent=1))
            notes.append("token moved to keychain; config scrubbed")
        else:
            problems.append("keychain store failed (non-macOS?)")

    return _report(json_out, problems, notes, extra)


def _mint_restore(cfg, label: str, store_token: bool) -> int:
    backend = open_backend(cfg)
    if not hasattr(backend, "mint_token"):
        print("backend %r does not support scoped tokens" % cfg.get("backend"))
        return 1
    body = backend.mint_token(label, perm="ro", prefixes=["nmem"])
    token = body["token"]
    print("minted %s (%s) prefixes=%s"
          % (body["id"], body["perm"], ",".join(body["prefixes"])))
    if store_token and cfgmod.keychain_put(cfgmod.KEYCHAIN_RESTORE_SERVICE, token):
        print("stored in keychain service %s" % cfgmod.KEYCHAIN_RESTORE_SERVICE)
    else:
        path = cfgmod.DEFAULT_CONFIG.replace("config.json", "restore-token.json")
        cfgmod.write_private(path, json.dumps({"token": token, "id": body["id"],
                                               "label": label}, indent=1))
        print("stored (0600) in %s" % path)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "doctor":
            return _doctor(os.path.expanduser(args.config), args.migrate_token,
                           args.json)
        cfg = load(os.path.expanduser(args.config),
                   which=("token", "restore_token") if args.command in
                         ("restore", "token") else ("token",),
                   fix_perms=args.fix_perms)
        logutil.configure(cfg.log_path)
        logutil.register_secret(cfg.token)
        logutil.register_secret(cfg.restore_token)
        for warning in cfg.warnings:
            log("WARN " + warning)

        if args.command == "backup":
            return run_backup(cfg, dry_run=args.dry_run, force_base=args.force_base,
                              force_export=args.force_export, from_zip=args.from_zip,
                              ts=args.ts, keep_work=args.keep_work)
        if args.command == "check":
            return run_check(cfg)
        if args.command == "token":
            if args.action == "list":
                backend = open_backend(cfg)
                if not hasattr(backend, "list_tokens"):
                    print("backend %r does not support scoped tokens"
                          % cfg.get("backend"))
                    return 1
                print(json.dumps(backend.list_tokens(), indent=1))
                return 0
            return _mint_restore(cfg, args.label, args.store)
        if args.command == "restore":
            from .restore import list_chain, resolve_root, restore_node
            if args.list:
                client = open_backend(
                    cfg, token=cfg.restore_token or cfg.token) \
                    if cfg.get("backend") == "ostore" else open_backend(cfg)
                root, bases = resolve_root(client,
                                           args.root or cfg.remote_root)
                info = list_chain(client, root)
                if args.json:
                    print(json.dumps(info, indent=1))
                else:
                    for base in info["bases"]:
                        print("base  %s  %.1f MB" % (base["ts"], base["bytes"] / 1e6))
                    print("delta packs: %d (%s .. %s)"
                          % (len(info["deltas"]),
                             info["deltas"][0] if info["deltas"] else "-",
                             info["deltas"][-1] if info["deltas"] else "-"))
                return 0
            if not args.out:
                print("--out DIR is required (or --list)", file=sys.stderr)
                return 2
            return restore_node(cfg, out=args.out, at=args.at,
                                portable_zip=args.zip,
                                root=args.root or cfg.remote_root,
                                keep_tree=args.keep_tree,
                                verify=not args.no_verify)
        raise SystemExit("unknown command")
    except ConfigError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
