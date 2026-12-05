"""Backend abstraction: where snapshots are stored.

The backup engine (diff, staging, retention, restore) only talks to this
interface. `ostore` is one implementation — a remote HTTP object store with
CAS dedup, chunk assembly and atomic directory commits. `local` is a plain
directory, used by the test suite and by anyone who just wants snapshots on a
disk or an rsync target.

A backend must provide:

    dirs(prefix)                      -> [name, ...] sorted
    list(prefix, recursive, fields)   -> [{path, type, size, sha256?}, ...]
    get(path)                         -> bytes
    put_object(path, data)            -> {"sha256", "existed"}
    put_chunked(path, data, chunk)    -> {"chunks", "uploaded", "uploaded_bytes"}
    batch(objects, atomic)            -> {"written": [...], "failed": [...]}
    commit(staging, target)           -> {"committed": target}
    retention(prefix, keep_last=...)  -> {"kept": [...], "deleted": [...], ...}
    dir_delete(path, recursive)       -> {"deleted": path, ...}
    newest(prefix)                    -> {"exists", "newest_path", "newest_mtime"}

Semantics the engine relies on:

* `batch` entries are ``{"path", "data_b64"}`` or ``{"path", "link_sha256"}``;
  a `link_sha256` for a blob the store does not hold must **fail that entry**
  (not the whole call), so the caller can resend it with a body.
* `commit(staging, target)` must publish the staged prefix atomically.
* `retention` deletes whole child directories under `prefix`, newest `keep_last`
  kept; ordering is by name.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


class BackendError(RuntimeError):
    pass


@runtime_checkable
class Backend(Protocol):
    name: str

    def dirs(self, prefix: str) -> list[str]: ...
    def list(self, prefix: str, recursive: bool = True, checksums: bool = False,
             missing_ok: bool = True, fields: str | None = None) -> list[dict]: ...
    def get(self, path: str) -> bytes: ...
    def put_object(self, path: str, data: bytes) -> dict[str, Any]: ...
    def put_chunked(self, path: str, data: bytes, chunk_size: int) -> dict[str, int]: ...
    def batch(self, objects: list[dict], atomic: bool = True) -> dict[str, Any]: ...
    def commit(self, staging: str, target: str) -> dict[str, Any]: ...
    def retention(self, prefix: str, keep_last: int, **rules: Any) -> dict[str, Any]: ...
    def dir_delete(self, path: str, recursive: bool = True) -> dict[str, Any]: ...
    def newest(self, prefix: str) -> dict[str, Any]: ...


def normalize_fields(fields: str | None) -> set[str] | None:
    if not fields:
        return None
    return {part.strip() for part in fields.split(",") if part.strip()}
