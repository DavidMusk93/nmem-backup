"""local backend: snapshots in a directory (also the offline test double).

Same semantics as the ostore backend, minus the network: a content-addressed
``.cas`` directory gives the `link_sha256` behaviour the engine expects, chunk
assembly is emulated with sha-named chunks, and `commit` is a directory rename.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil

from ..logutil import log
from .base import BackendError, normalize_fields

CAS_DIR = ".cas"
CHUNK_DIR = ".chunks"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LocalBackend:
    name = "local"

    def __init__(self, root: str):
        self.root = os.path.abspath(os.path.expanduser(root))
        os.makedirs(self.root, mode=0o700, exist_ok=True)

    # -- helpers ----------------------------------------------------------
    def _abs(self, path: str) -> str:
        clean = path.replace("\\", "/").strip("/")
        if any(part == ".." for part in clean.split("/")):
            raise BackendError("unsafe path %r" % path)
        return os.path.join(self.root, clean) if clean else self.root

    @property
    def _cas(self) -> str:
        return os.path.join(self.root, CAS_DIR)

    @property
    def _chunks(self) -> str:
        return os.path.join(self.root, CHUNK_DIR)

    def _hidden(self, name: str) -> bool:
        return name in (CAS_DIR, CHUNK_DIR) or name.endswith(".tmp")

    def _write(self, path: str, data: bytes) -> None:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)

    # -- reads ------------------------------------------------------------
    def list(self, prefix: str, recursive: bool = True, checksums: bool = False,
             missing_ok: bool = True, fields: str | None = None) -> list[dict]:
        wanted = normalize_fields(fields)
        base = self._abs(prefix)
        if not os.path.exists(base):
            if missing_ok:
                return []
            raise BackendError("no such prefix %s" % prefix)
        entries = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not self._hidden(d))
            rel_dir = os.path.relpath(dirpath, self.root)
            prefix_path = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            for name in dirnames:
                entry = self._dir_entry(prefix_path, name)
                if wanted:
                    entry = {k: v for k, v in entry.items() if k in wanted}
                entries.append(entry)
            for name in filenames:
                if name.startswith(".") and name.endswith(".tmp"):
                    continue
                entry = self._file_entry(prefix_path, name, bool(checksums))
                if wanted:
                    entry = {k: v for k, v in entry.items() if k in wanted}
                entries.append(entry)
            if not recursive:
                break
        entries.sort(key=lambda e: (e.get("type") != "dir", e.get("path", "")))
        return entries

    def _dir_entry(self, parent: str, name: str) -> dict:
        full = os.path.join(self.root, parent, name) if parent else os.path.join(self.root, name)
        count = 0
        size = 0
        for dirpath, _dirnames, filenames in os.walk(full):
            for filename in filenames:
                count += 1
                size += os.path.getsize(os.path.join(dirpath, filename))
        stat = os.stat(full)
        return {"name": name,
                "path": (parent + "/" + name).lstrip("/"),
                "type": "dir", "size": size, "item_count": count,
                "empty": count == 0,
                "mtime": int(stat.st_mtime)}

    def _file_entry(self, parent: str, name: str, checksums: bool) -> dict:
        full = os.path.join(self.root, parent, name) if parent else os.path.join(self.root, name)
        stat = os.stat(full)
        entry = {"name": name, "path": (parent + "/" + name).lstrip("/"),
                 "type": "file", "size": stat.st_size, "mtime": int(stat.st_mtime)}
        if checksums:
            with open(full, "rb") as fh:
                entry["sha256"] = sha256_bytes(fh.read())
        return entry

    def dirs(self, prefix: str) -> list[str]:
        base = self._abs(prefix)
        if not os.path.isdir(base):
            return []
        return sorted(name for name in os.listdir(base)
                      if os.path.isdir(os.path.join(base, name))
                      and not self._hidden(name))

    def get(self, path: str) -> bytes:
        with open(self._abs(path), "rb") as fh:
            return fh.read()

    def newest(self, prefix: str) -> dict:
        base = self._abs(prefix)
        newest_mtime, newest_path = -1.0, None
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if not self._hidden(d)]
            for name in filenames:
                full = os.path.join(dirpath, name)
                mtime = os.path.getmtime(full)
                if mtime > newest_mtime:
                    newest_mtime, newest_path = mtime, os.path.relpath(full, self.root)
        if newest_path is None:
            return {"exists": False}
        import time
        return {"exists": True, "newest_path": newest_path.replace(os.sep, "/"),
                "newest_mtime": newest_mtime,
                "age_seconds": int(time.time() - newest_mtime)}

    def cas_has(self, digest: str) -> bool:
        return os.path.exists(os.path.join(self._cas, digest))

    # -- writes -----------------------------------------------------------
    def _store_cas(self, digest: str, data: bytes) -> None:
        if not os.path.exists(os.path.join(self._cas, digest)):
            self._write(os.path.join(self._cas, digest), data)

    def put_object(self, path: str, data: bytes) -> dict:
        digest = sha256_bytes(data)
        target = self._abs(path)
        existed = os.path.exists(target)
        self._write(target, data)
        self._store_cas(digest, data)
        return {"path": path, "size": len(data), "sha256": digest, "existed": existed}

    def batch(self, objects: list[dict], atomic: bool = True) -> dict:
        written, failed, staged = [], [], []
        for item in objects:
            path = item.get("path")
            if not path:
                failed.append({"path": path, "error": "MISSING_PATH"})
                continue
            if "link_sha256" in item:
                source = os.path.join(self._cas, item["link_sha256"])
                if not os.path.exists(source):
                    failed.append({"path": path, "error": "CAS_MISS"})
                    continue
                with open(source, "rb") as fh:
                    data = fh.read()
            else:
                data = base64.b64decode(item.get("data_b64") or "")
            staged.append((path, data))
        if atomic and failed:
            return {"written": [], "failed": failed, "atomic": True}
        for path, data in staged:
            written.append(self.put_object(path, data))
        return {"written": written, "failed": failed, "atomic": atomic}

    def commit(self, staging: str, target: str) -> dict:
        source = self._abs(staging)
        destination = self._abs(target)
        if not os.path.isdir(source):
            raise BackendError("staging %s missing" % staging)
        if os.path.exists(destination):
            raise BackendError("target %s already exists" % target)
        os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
        os.replace(source, destination)
        log("COMMIT %s -> %s" % (staging, target))
        return {"committed": target}

    def retention(self, prefix: str, keep_last: int, **rules) -> dict:
        base = self._abs(prefix)
        if not os.path.isdir(base):
            return {"prefix": prefix, "kept": [], "deleted": [], "missing": True}
        children = self.dirs(prefix)
        keep = children[-keep_last:] if keep_last > 0 else []
        deleted, freed = [], 0
        for name in children:
            if name in keep:
                continue
            full = os.path.join(base, name)
            freed += sum(os.path.getsize(os.path.join(dp, f))
                         for dp, _dn, fs in os.walk(full) for f in fs)
            shutil.rmtree(full)
            deleted.append(prefix.rstrip("/") + "/" + name)
        return {"prefix": prefix, "kept": keep, "deleted": deleted,
                "bytes_freed": freed, "dirs_removed": len(deleted)}

    def dir_delete(self, path: str, recursive: bool = True) -> dict:
        target = self._abs(path)
        if not os.path.exists(target):
            return {"deleted": path, "existed": False, "files_removed": 0}
        files = sum(len(fs) for _dp, _dn, fs in os.walk(target))
        if os.path.isdir(target):
            if files and not recursive:
                raise BackendError("directory not empty: %s" % path)
            shutil.rmtree(target)
        else:
            os.unlink(target)
            files = 1
        return {"deleted": path, "existed": True, "files_removed": files}

    # -- chunked object ---------------------------------------------------
    def put_chunked(self, path: str, data: bytes, chunk_size: int) -> dict:
        slices = [data[i:i + chunk_size] for i in range(0, len(data), chunk_size)] or [b""]
        digests = [sha256_bytes(s) for s in slices]
        uploaded = uploaded_bytes = 0
        for digest, blob in zip(digests, slices):
            target = os.path.join(self._chunks, digest)
            if os.path.exists(target):
                continue
            self._write(target, blob)
            uploaded += 1
            uploaded_bytes += len(blob)
        assembled = b"".join(open(os.path.join(self._chunks, d), "rb").read()
                             for d in digests)
        if sha256_bytes(assembled) != sha256_bytes(data):
            raise BackendError("chunk assembly mismatch for %s" % path)
        self.put_object(path, assembled)
        return {"chunks": len(slices), "uploaded": uploaded,
                "uploaded_bytes": uploaded_bytes}

    def close(self) -> None:
        return None
