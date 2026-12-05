"""Record-level indexing and diffing.

A zipped nmem export rewrites whole jsonl families on every run (`nodes/Memory.jsonl`
is ~33 MB for ~5k memories), so change detection happens per *record*: a record is
identified by its id (or `start_id|end_id` for relationship edges) and only records
whose bytes changed are shipped.

Two efficiency measures keep a run cheap:

* **stat cache** — every family/file remembers `(size, mtime_ns)`; an unchanged
  stat means "skip the read", so a quiet run touches a handful of files instead of
  re-parsing all 80 MB;
* **truncated digests** — 16 hex chars of SHA-256 (64-bit) instead of 64. With
  ~80k records the birthday collision probability is ~1e-10, and the on-disk index
  shrinks by ~4x (gzipped), which is what a 3-hourly job rewrites.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re

INDEX_VERSION = 4
DIGEST_CHARS = 16

KEY_FIELDS = ("id", "memory_id", "thread_id", "event_id", "skill_id")
MANIFEST_VOLATILE_KEYS = ("export_id", "exported_at", "generated_at")
README_VOLATILE_RE = re.compile(r"^(Export ID|Exported At):.*$", re.M)


# --------------------------------------------------------------------- digests
def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:DIGEST_CHARS]


def group_digest(lines: list[str]) -> str:
    return digest_bytes("\n".join(lines).encode())


def normalize_digest(value: str) -> str:
    """Accept digests written by older versions (full 64-hex sha256)."""
    return value[:DIGEST_CHARS]


def canonical_file_bytes(rel: str, data: bytes) -> bytes:
    """Blank out fields an export regenerates on every run."""
    name = rel.replace("\\", "/")
    if name == "README.md":
        return README_VOLATILE_RE.sub(r"\1: <volatile>",
                                      data.decode("utf-8", "replace")).encode()
    if os.path.basename(name) == "manifest.json":
        try:
            obj = json.loads(data)
        except Exception:
            return data
        if isinstance(obj, dict):
            for key in MANIFEST_VOLATILE_KEYS:
                obj.pop(key, None)
            return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    return data


# ---------------------------------------------------------------------- fs walk
def walk_files(root: str) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith("__MACOSX")]
        for name in filenames:
            if name == ".DS_Store":
                continue
            out.append(os.path.relpath(os.path.join(dirpath, name), root))
    return sorted(out)


# ------------------------------------------------------------------- record keys
def rec_key(obj: dict) -> str | None:
    for field_name in KEY_FIELDS:
        value = obj.get(field_name)
        if isinstance(value, str) and value:
            return value
    start, end = obj.get("start_id"), obj.get("end_id")
    if isinstance(start, str) and isinstance(end, str) and start and end:
        return start + "|" + end
    return None


def read_jsonl_groups(path: str) -> dict[str, list[str]] | None:
    """`{key: [lines]}` or None when the file has no usable key."""
    groups: dict[str, list[str]] = {}
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        key = rec_key(obj)
        if not key:
            return None
        groups.setdefault(key, []).append(line)
    if not groups:
        return None
    return {key: sorted(lines) for key, lines in groups.items()}


# ------------------------------------------------------------------ index state
def _entry_stat(st) -> list[int]:
    return [st.st_size, st.st_mtime_ns]


def load_index(path: str) -> dict:
    """Load index.json.gz, migrating the v2/v3 formats in place."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rb") as fh:
            data = json.loads(fh.read() or b"{}")
    except FileNotFoundError:
        return {}
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    version = data.get("version")
    if version == INDEX_VERSION:
        return data
    if version in (2, 3):  # same digest inputs, only shortened + stat cache added
        families = {}
        for rel, keys in (data.get("families") or {}).items():
            if not isinstance(keys, dict):
                continue
            flat = keys.get("k") if isinstance(keys.get("k"), dict) else keys
            families[rel] = {"s": None,
                             "k": {str(k): normalize_digest(str(v))
                                   for k, v in flat.items()}}
        files = {rel: {"s": None, "d": normalize_digest(v)}
                 for rel, v in (data.get("files") or {}).items()}
        return {"version": INDEX_VERSION, "migrated_from": version,
                "families": families, "files": files,
                "updated_at": data.get("updated_at"), "base_ts": data.get("base_ts"),
                "settings_digest": (data.get("settings_sha") or "")[:DIGEST_CHARS] or None}
    return {}


def save_index(path: str, index: dict) -> None:
    from .config import write_private
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    blob = gzip.compress(json.dumps(index, separators=(",", ":")).encode(), 6, mtime=0)
    write_private(path, blob)


# ------------------------------------------------------------------------- diff
class DiffResult:
    def __init__(self, index, upserts, deletes, changed_files, removed_files,
                 stats, bytes_read, skipped):
        self.index = index
        self.upserts = upserts       # {family: {key: [lines]}}
        self.deletes = deletes       # {family: {key}}
        self.changed_files = changed_files
        self.removed_files = removed_files
        self.stats = stats
        self.bytes_read = bytes_read
        self.skipped = skipped       # entries served from the stat cache


def diff_tree(root: str, old: dict) -> DiffResult:
    old_families = old.get("families") or {}
    old_files = old.get("files") or {}
    families: dict[str, dict] = {}
    files: dict[str, dict] = {}
    upserts: dict[str, dict[str, list[str]]] = {}
    deletes: dict[str, set[str]] = {}
    changed_files: list[str] = []
    bytes_read = 0
    skipped = 0

    for rel in walk_files(root):
        full = os.path.join(root, rel)
        try:
            st = os.stat(full)
        except OSError:
            continue
        stat_key = _entry_stat(st)
        previous_family = old_families.get(rel)
        previous_file = old_files.get(rel)

        if rel.endswith(".jsonl"):
            if previous_family and previous_family.get("s") == stat_key:
                families[rel] = previous_family
                skipped += 1
                continue
            groups = read_jsonl_groups(full)
            if groups is not None:
                bytes_read += st.st_size
                digests = {key: group_digest(lines) for key, lines in groups.items()}
                families[rel] = {"s": stat_key, "k": digests}
                previous = (previous_family or {}).get("k") or {}
                for key, digest in digests.items():
                    if previous.get(key) != digest:
                        upserts.setdefault(rel, {})[key] = groups[key]
                gone = {k for k in previous if k not in digests}
                if gone:
                    deletes[rel] = gone
                if previous_file:  # file -> family transition
                    changed_files.append(rel)
                continue
            # not key-addressable: fall through to whole-file handling

        if previous_file and previous_file.get("s") == stat_key:
            files[rel] = previous_file
            skipped += 1
            continue
        with open(full, "rb") as fh:
            blob = fh.read()
        bytes_read += len(blob)
        files[rel] = {"s": stat_key, "d": digest_bytes(canonical_file_bytes(rel, blob))}
        if (previous_file or {}).get("d") != files[rel]["d"]:
            changed_files.append(rel)

    # families that disappeared entirely (or became plain files)
    for rel, entry in old_families.items():
        if rel in families:
            continue
        deletes.setdefault(rel, set()).update(entry.get("k") or {})

    removed_files = [rel for rel in old_files
                     if rel not in files and rel not in old_families]

    index = {"version": INDEX_VERSION, "families": families, "files": files}
    stats = {"records_upserted": sum(len(v) for v in upserts.values()),
             "records_deleted": sum(len(v) for v in deletes.values()),
             "files_changed": len(changed_files),
             "files_removed": len(removed_files)}
    return DiffResult(index, upserts, deletes, changed_files, removed_files,
                      stats, bytes_read, skipped)


def build_delta_pack(upserts: dict[str, dict[str, list[str]]],
                     deletes: dict[str, set[str]]) -> tuple[bytes, int]:
    items = []
    for rel, records in upserts.items():
        for key, lines in records.items():
            items.append({"f": rel, "k": key, "l": lines})
    for rel, keys in deletes.items():
        already = upserts.get(rel) or {}
        for key in keys:
            if key not in already:
                items.append({"f": rel, "k": key, "d": 1})
    items.sort(key=lambda item: (item["f"], item["k"]))
    raw = b"".join(json.dumps(item, ensure_ascii=False,
                              separators=(",", ":")).encode() + b"\n" for item in items)
    return gzip.compress(raw, 6, mtime=0), len(items)


def apply_record_pack(tree: str, pack_bytes: bytes) -> tuple[int, int]:
    """Apply a delta pack to an extracted tree; returns (upserts, deletes)."""
    entries = [json.loads(line) for line in
               gzip.decompress(pack_bytes).decode("utf-8").splitlines() if line.strip()]
    by_family: dict[str, list[dict]] = {}
    for entry in entries:
        by_family.setdefault(safe_rel(entry["f"]), []).append(entry)
    upserts = deletes = 0
    for rel, items in by_family.items():
        path = os.path.join(tree, rel)
        grouped: dict[str, list[str]] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    key = rec_key(json.loads(line))
                    if key is None:
                        raise ValueError("unkeyable record while applying %s" % rel)
                    grouped.setdefault(key, []).append(line.rstrip("\n"))
        for item in items:
            if item.get("d"):
                if grouped.pop(item["k"], None) is not None:
                    deletes += 1
            else:
                grouped[item["k"]] = item["l"]
                upserts += 1
        os.makedirs(os.path.dirname(path) or tree, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            for key in sorted(grouped):
                for line in grouped[key]:
                    fh.write(line + "\n")
    return upserts, deletes


def safe_rel(rel: str) -> str:
    rel = rel.replace("\\", "/").lstrip("/")
    if any(part == ".." for part in rel.split("/")):
        raise ValueError("unsafe path in backup: %r" % rel)
    return rel


def extract_zip(zf, dest: str) -> int:
    """Extract honouring UTF-8 names even when the archive lacks the flag."""
    written = 0
    for info in zf.infolist():
        name = info.filename
        if not (info.flag_bits & 0x800):
            try:
                name = name.encode("cp437").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        target = os.path.join(dest, safe_rel(name))
        if name.endswith("/"):
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as out:
            out.write(src.read())
        written += 1
    return written
