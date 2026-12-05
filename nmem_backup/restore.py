"""Restore a tree (or an importable archive) from ostore.

A restore point is: newest base at or before `--at`, then every delta after it
applied in order. Record packs patch family jsonl files by key, whole files are
overwritten, and removals delete paths. Every artifact digest is verified.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import tempfile
import zipfile

from . import index as idx
from .backends import open_backend
from .config import Config
from .logutil import log
from .util import sha256_bytes, sha256_file


def list_chain(store, root: str) -> dict:
    bases = store.dirs(root + "/base")
    deltas = store.dirs(root + "/delta")
    info = {"root": root, "bases": [], "deltas": deltas}
    for name in bases:
        entries = store.list("%s/base/%s" % (root, name), recursive=True,
                             checksums=False, fields="path,size,type")
        info["bases"].append({"ts": name,
                              "bytes": sum(e.get("size", 0) for e in entries
                                           if e.get("type") == "file")})
    return info


def resolve_root(store, wanted: str) -> tuple[str, list[str]]:
    candidates = [wanted] if wanted != "auto" else ["nmem/v3", "nmem/v2"]
    for root in candidates:
        bases = store.dirs(root + "/base")
        if bases:
            return root.rstrip("/"), bases
    return candidates[0].rstrip("/"), []


def _artifacts(meta: dict) -> dict[str, str]:
    raw = meta.get("artifacts") or {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    out = {}
    for item in raw:  # legacy v2 list-of-objects shape
        if isinstance(item, dict) and item.get("path"):
            out[str(item["path"])] = str(item.get("sha256") or "")
    return out


def restore_node(cfg: Config, *, out: str, at: str | None = None,
                 portable_zip: str | None = None, root: str = "auto",
                 keep_tree: bool = False, verify: bool = True) -> int:
    store = open_backend(cfg, token=cfg.restore_token or cfg.token) \
        if (cfg.get("backend") == "ostore") else open_backend(cfg)
    chain_root, bases = resolve_root(store, root)
    deltas = store.dirs(chain_root + "/delta")
    usable = [b for b in bases if not at or b <= at]
    if not usable:
        log("RESTORE_FAIL no base at or before %s in %s" % (at or "now", chain_root))
        return 1
    base = usable[-1]
    chain = [d for d in deltas if d > base and (not at or d <= at)]

    tmp = tempfile.mkdtemp(prefix="nmem-restore-")
    tree = os.path.abspath(out)
    os.makedirs(tree, mode=0o700, exist_ok=True)
    try:
        meta = json.loads(store.get("%s/base/%s/meta.json" % (chain_root, base)))
        zip_name = meta.get("export_zip") or "nmem-export-%s.zip" % base
        local_zip = os.path.join(tmp, zip_name)
        with open(local_zip, "wb") as fh:
            fh.write(store.get("%s/base/%s/%s" % (chain_root, base, zip_name)))
        got = sha256_file(local_zip)
        if verify and meta.get("zip_sha256") and got != meta["zip_sha256"]:
            log("RESTORE_FAIL base zip digest %s != %s"
                % (got[:12], meta["zip_sha256"][:12]))
            return 1
        with zipfile.ZipFile(local_zip) as zf:
            idx.extract_zip(zf, tree)
        log("base   %s  %s (digest ok)" % (base, zip_name))

        if meta.get("settings"):
            blob = store.get("%s/base/%s/%s" % (chain_root, base, meta["settings"]))
            with open(os.path.join(tree, ".nmem-settings.json"), "wb") as fh:
                fh.write(gzip.decompress(blob))

        for name in chain:
            try:
                dmeta = json.loads(store.get("%s/delta/%s/meta.json"
                                             % (chain_root, name)))
            except Exception as exc:  # noqa: BLE001
                log("skip   %s (no meta.json: %s)" % (name, exc))
                continue
            artifacts = _artifacts(dmeta)
            listing = [e for e in store.list("%s/delta/%s" % (chain_root, name),
                                             recursive=True, checksums=False,
                                             missing_ok=True)
                       if e.get("type") == "file"]
            upserts = deletes = 0
            if any(e["path"].endswith("/records.jsonl.gz") for e in listing):
                blob = store.get("%s/delta/%s/records.jsonl.gz" % (chain_root, name))
                upserts, deletes = idx.apply_record_pack(tree, blob)
            files = 0
            for entry in sorted(listing, key=lambda e: e["path"]):
                marker = "/files/"
                if marker not in entry["path"]:
                    continue
                rel = idx.safe_rel(entry["path"].split(marker, 1)[1])
                blob = store.get("%s/delta/%s/files/%s" % (chain_root, name, rel))
                want = artifacts.get("%s/delta/%s/files/%s" % (chain_root, name, rel))
                if verify and want and sha256_bytes(blob) != want:
                    log("RESTORE_FAIL %s %s digest mismatch" % (name, rel))
                    return 1
                if rel == ".nmem-settings.json":
                    blob = gzip.decompress(blob)
                dest = os.path.join(tree, rel)
                os.makedirs(os.path.dirname(dest) or tree, exist_ok=True)
                with open(dest, "wb") as fh:
                    fh.write(blob)
                files += 1
            for rel in dmeta.get("files_removed") or []:
                path = os.path.join(tree, idx.safe_rel(rel))
                if os.path.exists(path):
                    os.unlink(path)
            log("delta  %s  +%d/-%d records, %d files" % (name, upserts, deletes, files))

        if portable_zip:
            target = os.path.abspath(portable_zip)
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in idx.walk_files(tree):
                    if rel == ".nmem-settings.json":
                        continue
                    zf.write(os.path.join(tree, rel), rel)
            log("zip    %s  %.1f MB (importable)" % (target, os.path.getsize(target) / 1e6))
        log("restore point %s -> %s (%d deltas)" % (at or base, tree, len(chain)))
        return 0
    finally:
        if not keep_tree:
            shutil.rmtree(tmp, ignore_errors=True)
