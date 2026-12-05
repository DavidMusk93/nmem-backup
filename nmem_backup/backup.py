"""The backup run."""

from __future__ import annotations

import base64
import calendar
import fcntl
import json
import os
import shutil
import tempfile
import time
import zipfile

from . import index as idx
from . import nmem, notify
from .backends import open_backend
from .config import Config, ensure_state_dir, write_private
from .logutil import log
from .util import gz, read_and_digest, sha256_bytes

LOCK_PATH = os.path.join(tempfile.gettempdir(), "nmem-ostore-backup.lock")


# ------------------------------------------------------------------ run state
def read_export_state(cfg: Config) -> dict:
    try:
        with open(cfg.export_state_path) as fh:
            return json.load(fh)
    except Exception:
        return {}


def write_export_state(cfg: Config, ts: str, snapshot_iso: str, probe: dict) -> None:
    """Record the *snapshot* instant, never the end of the run: anything written
    after it is absent from the export, so the next probe must see it."""
    try:
        at = calendar.timegm(time.strptime(snapshot_iso[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        at = time.time()
    write_private(cfg.export_state_path, json.dumps(
        {"at": at, "at_iso": snapshot_iso, "ts": ts, "probe": probe}))


def snapshot_iso(staging: str) -> str:
    try:
        with open(os.path.join(staging, "manifest.json")) as fh:
            stamp = json.load(fh).get("exported_at")
        if stamp:
            return stamp
    except Exception:
        pass
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ------------------------------------------------------------------- utilities
def verify_dir(store, remote: str, expect: dict[str, str]) -> list[str]:
    seen = {}
    for entry in store.list(remote, recursive=True, checksums=True, missing_ok=False,
                            fields="path,type,sha256"):
        if entry.get("type") == "file":
            seen[entry["path"]] = entry.get("sha256")
    problems = []
    for path, want in expect.items():
        got = seen.get(path)
        if got is None:
            problems.append("%s missing" % path)
        elif got != want:
            problems.append("%s digest %s != %s" % (path, (got or "")[:12], want[:12]))
    return problems


def unique_ts(store, root: str, kind: str, ts: str) -> str:
    """Never reuse a snapshot name.

    Names must be unique *across* base and delta: a delta whose name equals the
    base's would compare as "not newer than the base" and be skipped on restore.
    """
    existing = set(store.dirs("%s/base" % root)) | set(store.dirs("%s/delta" % root))
    candidate, suffix = ts, 1
    while candidate in existing:
        suffix += 1
        candidate = "%s-%d" % (ts, suffix)
    return candidate


def prune_local(cfg: Config, keep: int) -> None:
    zips = sorted((os.path.join(cfg.backup_dir, n) for n in os.listdir(cfg.backup_dir)
                   if n.startswith("nmem-export-") and n.endswith(".zip")),
                  key=os.path.getmtime, reverse=True)
    for stale in zips[keep:]:
        os.unlink(stale)


# ------------------------------------------------------------------------ main
def run(cfg: Config, *, dry_run: bool = False, force_base: bool = False,
        force_export: bool = False, from_zip: str | None = None,
        ts: str | None = None, keep_work: bool = False) -> int:
    ts = ts or time.strftime("%Y%m%d-%H%M%S")
    ensure_state_dir(cfg)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("SKIP busy (previous run still running)")
        return 0

    started = time.time()
    state = read_export_state(cfg)
    legacy_index = os.path.join(cfg.state_dir, "index.json")
    index_path = cfg.index_path
    if not os.path.exists(index_path) and os.path.exists(legacy_index):
        index_path = legacy_index              # one-time migration source
    work = os.path.join(cfg.backup_dir, "work", ts)
    staging = os.path.join(work, "tree")
    try:
        # ---- cheap gate ---------------------------------------------------
        since = state.get("at_iso")
        if (cfg.precheck and since and not (force_export or force_base or from_zip)
                and os.path.exists(index_path)):
            age = time.time() - state.get("at", 0)
            probe = nmem.probe(cfg.nmem_url, since)
            if probe["changed"]:
                log("PRECHECK change detected: %s" % probe["reason"])
            elif age > cfg.precheck_max_skip:
                log("PRECHECK idle %.1fh -> forced export (max_skip guard)" % (age / 3600))
            else:
                log("SKIP_UNCHANGED last export %s (%.0fs ago), nmem quiet"
                    % (since, age))
                return 0

        store = open_backend(cfg)

        # ---- export -------------------------------------------------------
        if from_zip:
            zip_path = os.path.abspath(from_zip)
        else:
            zip_path = os.path.join(cfg.backup_dir, "nmem-export-%s.zip" % ts)
            result = nmem.export(cfg.nmem_url, zip_path)
            if result.get("success") is not True:
                if result.get("http") == 409:
                    log("EXPORT_BUSY (nmem is running another transfer)")
                    return 0
                log("EXPORT_FAIL %s" % json.dumps(result)[:300])
                return 1
        if not os.path.exists(zip_path):
            log("EXPORT_EMPTY %s" % zip_path)
            return 1
        zip_bytes, zip_sha = read_and_digest(zip_path)
        log("EXPORT_OK %s %.1f MB" % (os.path.basename(zip_path), len(zip_bytes) / 1e6))

        os.makedirs(staging, mode=0o700, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            idx.extract_zip(zf, staging)

        raw_settings = nmem.settings(cfg.nmem_url)
        settings = gz(raw_settings) if raw_settings else None
        settings_digest = (idx.digest_bytes(nmem.canonical_settings(raw_settings))
                           if raw_settings else None)

        # ---- diff ---------------------------------------------------------
        old = idx.load_index(index_path)
        if not old:
            log("INDEX_EMPTY -> base run")
        elif old.get("migrated_from"):
            log("INDEX_MIGRATED from v%s (stat cache cold this round)"
                % old["migrated_from"])
        diff = idx.diff_tree(staging, old)
        pack, items = idx.build_delta_pack(diff.upserts, diff.deletes)
        settings_changed = bool(settings) and settings_digest != old.get("settings_digest")
        payload = len(pack) + sum(os.path.getsize(os.path.join(staging, rel))
                                  for rel in diff.changed_files)
        if settings_changed:
            payload += len(settings)

        bases = store.dirs(cfg.remote_root + "/base")
        base_name = bases[-1] if bases else None
        base_age = None
        if base_name:
            try:
                base_age = time.time() - time.mktime(
                    time.strptime(base_name, "%Y%m%d-%H%M%S"))
            except ValueError:
                base_age = None

        reasons = []
        if force_base:
            reasons.append("forced")
        if not base_name:
            reasons.append("no-base")
        if not old:
            reasons.append("cold-index")
        if base_age is not None and base_age > cfg.base_days * 86400:
            reasons.append("base-age=%.1fd" % (base_age / 86400.0))
        if payload > cfg.rebase_ratio * len(zip_bytes):
            reasons.append("delta=%dB>%d%%of-zip" % (payload, cfg.rebase_ratio * 100))
        base_mode = bool(reasons)
        noop = (items == 0 and not diff.changed_files and not diff.removed_files
                and not settings_changed and not base_mode and bool(old))

        log("DIFF +%d/-%d records, %d files (%d removed), payload=%dB, pack=%dB, "
            "read=%.1f MB, stat-cached=%d -> %s%s"
            % (diff.stats["records_upserted"], diff.stats["records_deleted"],
               diff.stats["files_changed"], diff.stats["files_removed"], payload,
               len(pack), diff.bytes_read / 1e6, diff.skipped,
               "BASE" if base_mode else ("NOOP" if noop else "DELTA"),
               (" (" + ",".join(reasons) + ")") if reasons else ""))

        if dry_run:
            log("DRY_RUN finished in %.1fs (uploaded nothing)" % (time.time() - started))
            return 0

        key_ts = unique_ts(store, cfg.remote_root,
                           "base" if base_mode else "delta", ts)
        stage = "%s/staging/%s" % (cfg.remote_root, key_ts)
        uploaded = 0

        if noop:
            log("NOOP nothing changed")

        elif base_mode:
            remote = "%s/base/%s" % (cfg.remote_root, key_ts)
            stats = store.put_chunked(stage + "/nmem-export-%s.zip" % key_ts,
                                      zip_bytes, cfg.chunk_size)
            uploaded += stats["uploaded_bytes"]
            log("BASE_CHUNKS chunks=%d uploaded=%d (%s)"
                % (stats["chunks"], stats["uploaded"],
                   "all reused from CAS" if not stats["uploaded"] else "delta only"))

            meta = {"version": 3, "kind": "base", "ts": key_ts,
                    "export_zip": "nmem-export-%s.zip" % key_ts,
                    "zip_sha256": zip_sha, "zip_size": len(zip_bytes),
                    "settings": ".nmem-settings.json" if settings else None,
                    "settings_sha256": settings_digest,
                    "chunk_size": cfg.chunk_size, "chunks": stats["chunks"],
                    "reason": reasons}
            objects, expect = [], {remote + "/nmem-export-%s.zip" % key_ts: zip_sha}
            if settings:
                objects.append({"path": stage + "/.nmem-settings.json",
                                "data_b64": base64.b64encode(settings).decode()})
                expect[remote + "/.nmem-settings.json"] = sha256_bytes(settings)
            objects.append({"path": stage + "/meta.json",
                            "data_b64": base64.b64encode(
                                json.dumps(meta, indent=1).encode()).decode()})
            written = store.batch(objects, atomic=True)
            if written.get("failed"):
                log("BASE_FAIL %s" % json.dumps(written["failed"])[:300])
                return 1
            store.commit(stage, remote)
            problems = verify_dir(store, remote, expect)
            if problems:
                log("VERIFY_FAIL " + "; ".join(problems))
                return 1
            log("UPLOAD_BASE %s verify=ok bytes=%d" % (remote, uploaded))
            new_index = diff.index

        else:
            remote = "%s/delta/%s" % (cfg.remote_root, key_ts)
            objects, expect = [], {}
            if items:
                objects.append({"path": stage + "/records.jsonl.gz",
                                "data_b64": base64.b64encode(pack).decode()})
                expect[remote + "/records.jsonl.gz"] = sha256_bytes(pack)
            for rel in diff.changed_files:
                with open(os.path.join(staging, rel), "rb") as fh:
                    blob = fh.read()
                expect[remote + "/files/" + rel] = sha256_bytes(blob)
                # offer as a CAS hardlink first: zero bytes when the blob is known
                objects.append({"path": stage + "/files/" + rel,
                                "link_sha256": sha256_bytes(blob)})
            if settings_changed:
                expect[remote + "/files/.nmem-settings.json"] = sha256_bytes(settings)
                objects.append({"path": stage + "/files/.nmem-settings.json",
                                "link_sha256": sha256_bytes(settings)})

            meta = {"version": 3, "kind": "delta", "ts": key_ts, "base": base_name,
                    "source_zip_sha256": zip_sha,
                    "records_upserted": diff.stats["records_upserted"],
                    "records_deleted": diff.stats["records_deleted"],
                    "files_upserted": diff.changed_files,
                    "files_removed": diff.removed_files,
                    "artifacts": expect}
            objects.append({"path": stage + "/meta.json",
                            "data_b64": base64.b64encode(
                                json.dumps(meta, indent=1).encode()).decode()})

            result = store.batch(objects, atomic=False)
            retry = []
            for failure in result.get("failed") or []:
                path = failure.get("path") or ""
                if "/files/" not in path:
                    log("DELTA_FAIL %s" % json.dumps(failure)[:300])
                    return 1
                rel = path.split("/files/", 1)[1]
                blob = settings if rel == ".nmem-settings.json" else open(
                    os.path.join(staging, rel), "rb").read()
                retry.append({"path": stage + "/files/" + rel,
                              "data_b64": base64.b64encode(blob).decode()})
            if retry:
                log("CAS_LINK miss=%d -> uploading bodies" % len(retry))
                second = store.batch(retry, atomic=False)
                if second.get("failed"):
                    log("DELTA_FAIL retry %s" % json.dumps(second["failed"])[:300])
                    return 1
            store.commit(stage, remote)
            problems = verify_dir(store, remote, expect)
            if problems:
                log("VERIFY_FAIL " + "; ".join(problems))
                return 1
            uploaded += len(pack) + len(json.dumps(meta))
            log("UPLOAD_DELTA %s verify=ok records=%d files=%d bytes~=%d"
                % (remote, items, len(diff.changed_files), uploaded))
            new_index = diff.index

        # Persist the index even on NOOP: it carries the fresh stat cache, which is
        # what makes the *next* quiet run cheap.
        if noop:
            new_index = diff.index
        new_index["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        new_index["base_ts"] = base_name or key_ts
        new_index["settings_digest"] = settings_digest
        idx.save_index(cfg.index_path, new_index)
        if index_path != cfg.index_path and os.path.exists(index_path):
            os.unlink(index_path)  # drop the pre-4 index

        # ---- cleanup + retention -----------------------------------------
        for stale in store.dirs(cfg.remote_root + "/staging"):
            store.dir_delete("%s/staging/%s" % (cfg.remote_root, stale))
        for prefix, keep in ((cfg.remote_root + "/delta", cfg.keep_deltas),
                             (cfg.remote_root + "/base", cfg.keep_bases)):
            try:
                result = store.retention(prefix, unit="dirs", sort_by="name",
                                         keep_last=keep, dry_run=False)
                if result.get("deleted"):
                    log("RETENTION %s removed=%d freed=%.1fMB"
                        % (prefix, len(result["deleted"]),
                           (result.get("bytes_freed") or 0) / 1e6))
            except Exception as exc:  # noqa: BLE001
                if "404" not in str(exc):
                    log("RETENTION_FAIL %s %s" % (prefix, exc))

        newest = store.newest(cfg.remote_root)
        if newest.get("exists"):
            log("FRESHNESS ok age=%ss newest=%s"
                % (newest.get("age_seconds"), (newest.get("newest_path") or "")[-40:]))
        else:
            log("FRESHNESS_SKIP prefix=%s has no objects yet" % cfg.remote_root)

        write_export_state(cfg, key_ts, snapshot_iso(staging),
                           nmem.probe(cfg.nmem_url, time.strftime(
                               "%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))))
        prune_local(cfg, cfg.get("keep_local_zips", 2))
        if not noop:
            notify.notify_edge(cfg, {
                "kind": "base" if base_mode else "delta",
                "snapshot": key_ts,
                "remote_root": cfg.remote_root,
                "records": diff.stats["records_upserted"],
                "deleted": diff.stats["records_deleted"],
                "files": diff.stats["files_changed"],
                "bytes": uploaded,
            })
        log("DONE ts=%s mode=%s uploaded=%dB elapsed=%.1fs"
            % (key_ts, "BASE" if base_mode else ("NOOP" if noop else "DELTA"),
               uploaded, time.time() - started))
        return 0
    finally:
        if keep_work:
            log("WORK_KEPT %s" % work)
        else:
            shutil.rmtree(work, ignore_errors=True)
        lock.close()


# ---------------------------------------------------------------------- check
def check(cfg: Config) -> int:
    """Watchdog: is the backup behind the data? (quiet Mac is not stale)"""
    state = read_export_state(cfg)
    since = state.get("at_iso")
    if not since:
        log("CHECK STALE no successful export recorded yet")
        return 1
    probe = nmem.probe(cfg.nmem_url, since)
    age = time.time() - state.get("at", 0)
    if not probe["changed"]:
        log("CHECK ok last export %s, nmem unchanged since" % since)
        return 0
    if age > cfg.freshness_max_age:
        log("CHECK STALE %s since last export %s (%.1fh ago)"
            % (probe["reason"], since, age / 3600))
        return 1
    log("CHECK pending %s, last export %.0fs ago (window %ss)"
        % (probe["reason"], age, cfg.freshness_max_age))
    return 0
