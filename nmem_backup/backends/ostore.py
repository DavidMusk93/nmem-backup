"""ostore backend: remote HTTP object store (the production method).

What it gives the engine that a plain directory does not: CAS hardlinks
(`X-Link-Sha256`, zero bytes for a blob already stored), server-side assembly of
large objects from 1 MiB chunks (`X-Chunk-Manifest`), atomic directory commits
(`/api/commit`) and server-side retention.

Transport: ostore only listens on the remote loopback, so the backend keeps an
`ssh -L` forward alive.
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import __version__
from ..logutil import log, redact
from ..util import sha256_bytes
from .base import BackendError


class OstoreBackend:
    name = "ostore"

    def __init__(self, *, token: str, port: int = 18781, ssh_host: str = "cc",
                 host: str = "127.0.0.1", jobs: int = 4, retries: int = 2,
                 ensure_tunnel: bool = True):
        self.token = token
        self.port = port
        self.ssh_host = ssh_host
        self.jobs = max(1, int(jobs))
        self.retries = retries
        self.base = "http://%s:%d" % (host, port)
        if host not in ("127.0.0.1", "localhost"):
            raise BackendError("refusing plaintext http to non-local host %s" % host)
        self._auth = {"Authorization": "Bearer " + token,
                      "User-Agent": "nmem-backup/%s" % __version__}
        if ensure_tunnel:
            self._ensure_tunnel()

    # -- transport --------------------------------------------------------
    def _req(self, method: str, path: str, data: bytes | None = None,
             timeout: int = 1800, headers: dict[str, str] | None = None):
        url = self.base + path
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            request = urllib.request.Request(url, data=data, method=method)
            for key, value in self._auth.items():
                request.add_header(key, value)
            for key, value in (headers or {}).items():
                request.add_header(key, value)
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()[:800]
            except Exception as exc:  # tunnel reset, timeout
                last = exc
                time.sleep(2 + 3 * attempt)
        raise BackendError("%s %s failed: %s" % (method, path, redact(str(last))))

    def _call(self, method: str, path: str, body=None, timeout: int = 1800):
        headers = None
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers = {"Content-Type": "application/json"}
        status, raw = self._req(method, path, data=data, timeout=timeout, headers=headers)
        try:
            parsed = json.loads(raw or b"{}")
        except Exception:
            parsed = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        return status, parsed

    def _ensure_tunnel(self) -> None:
        if not self.ssh_host:
            return
        for attempt in range(3):
            try:
                self.list("nmem", recursive=False)
                return
            except Exception:
                if attempt == 0:
                    log("TUNNEL opening %s -> 127.0.0.1:%d" % (self.ssh_host, self.port))
                    subprocess.run(
                        ["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                         "-f", "-N", "-L", "%d:127.0.0.1:8781" % self.port,
                         self.ssh_host], check=False, timeout=40)
                time.sleep(2)

    # -- reads ------------------------------------------------------------
    def list(self, prefix: str, recursive: bool = True, checksums: bool = False,
             missing_ok: bool = True, fields: str | None = None) -> list[dict]:
        entries: list[dict] = []
        offset = 0
        query = ["path=" + urllib.parse.quote(prefix), "recursive=%d" % int(recursive),
                 "checksums=%d" % int(checksums), "missing_ok=%d" % int(missing_ok)]
        if fields:
            query.append("fields=" + urllib.parse.quote(fields))
        for _ in range(1000):
            status, body = self._req("GET", "/api/list?" + "&".join(
                query + ["offset=%d" % offset]), timeout=180)
            if status != 200:
                if missing_ok:
                    return entries
                raise BackendError("list %s -> %s" % (prefix, status))
            payload = json.loads(body or b"{}")
            batch = payload.get("entries") or []
            entries.extend(batch)
            if not payload.get("has_more") or not batch:
                return entries
            offset += len(batch)
        return entries

    def dirs(self, prefix: str) -> list[str]:
        return sorted(e["name"] for e in self.list(prefix, recursive=False)
                      if e.get("type") == "dir")

    def get(self, path: str) -> bytes:
        status, body = self._req("GET", "/api/files/" + urllib.parse.quote(path),
                                 timeout=1800)
        if status != 200:
            raise BackendError("GET %s -> %s" % (path, status))
        return body

    def newest(self, prefix: str) -> dict:
        status, body = self._call("GET", "/api/freshness?prefix="
                                  + urllib.parse.quote(prefix), timeout=120)
        if status != 200 or not isinstance(body, dict):
            return {"exists": False}
        return {"exists": body.get("exists"), "age_seconds": body.get("age_seconds"),
                "newest_path": body.get("newest_path"),
                "newest_mtime": body.get("newest_mtime"), "stale": body.get("stale")}

    def cas_has(self, digest: str) -> bool:
        status, _ = self._req("HEAD", "/api/cas/" + digest, timeout=60)
        return status == 200

    # -- writes -----------------------------------------------------------
    def put_object(self, path: str, data: bytes) -> dict:
        status, body = self._req("PUT", "/api/files/" + urllib.parse.quote(path),
                                 data=data, timeout=1800,
                                 headers={"X-Content-Sha256": sha256_bytes(data)})
        if status not in (200, 201, 204):
            raise BackendError("put %s -> %s" % (path, status))
        try:
            parsed = json.loads(body or b"{}")
        except Exception:
            parsed = {}
        if parsed.get("sha256") != sha256_bytes(data):
            raise BackendError("put %s: digest not confirmed" % path)
        return parsed

    def batch(self, objects: list[dict], atomic: bool = True) -> dict:
        status, body = self._call("POST", "/api/batch" + ("?atomic=1" if atomic else ""),
                                  {"objects": objects}, timeout=600)
        if status != 200:
            raise BackendError("batch -> %s" % status)
        return body

    def commit(self, staging: str, target: str) -> dict:
        status, body = self._call("POST", "/api/commit",
                                  {"staging_dir": staging, "target_dir": target},
                                  timeout=300)
        if status != 200:
            raise BackendError("commit %s -> %s" % (target, status))
        return body if isinstance(body, dict) else {"committed": target}

    def retention(self, prefix: str, keep_last: int, **rules) -> dict:
        status, body = self._call("POST", "/api/retention/apply",
                                  dict({"prefix": prefix, "unit": "dirs",
                                        "sort_by": "name", "keep_last": keep_last,
                                        "dry_run": False}, **rules), timeout=600)
        if status == 404:
            return {"prefix": prefix, "kept": [], "deleted": [], "missing": True}
        if status != 200:
            raise BackendError("retention %s -> %s" % (prefix, status))
        return body

    def dir_delete(self, path: str, recursive: bool = True) -> dict:
        status, body = self._call(
            "DELETE", "/api/dir?path=%s&recursive=%d&idempotent=1"
            % (urllib.parse.quote(path), int(recursive)), timeout=600)
        if status not in (200, 404):
            raise BackendError("dir delete %s -> %s" % (path, status))
        return body if isinstance(body, dict) else {}

    # -- chunked object ---------------------------------------------------
    def _chunks_missing(self, digests: list[str]) -> set[str]:
        if not digests:
            return set()
        status, body = self._call("POST", "/api/cas/chunks/exists",
                                  {"digests": digests}, timeout=120)
        if status != 200:
            raise BackendError("chunks/exists -> %s" % status)
        return set(body.get("missing") or [])

    def put_chunked(self, path: str, data: bytes, chunk_size: int) -> dict:
        full = sha256_bytes(data)
        slices = [data[i:i + chunk_size] for i in range(0, len(data), chunk_size)] or [b""]
        digests = [sha256_bytes(s) for s in slices]
        missing = self._chunks_missing(digests)
        to_send = [(d, s) for d, s in zip(digests, slices) if d in missing]
        if to_send:
            errors: list[Exception] = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.jobs) as pool:
                futures = {}
                for digest, blob in to_send:
                    futures[pool.submit(self._put_chunk, digest, blob)] = digest
                for future in concurrent.futures.as_completed(futures):
                    try:
                        future.result()
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
            if errors:
                raise BackendError("chunk upload failed: %s" % redact(str(errors[0])))
        manifest = {"chunk_size": chunk_size, "sha256": full,
                    "chunks": [{"sha256": d, "size": len(s)}
                               for d, s in zip(digests, slices)]}
        status, body = self._req(
            "PUT", "/api/files/" + urllib.parse.quote(path),
            data=json.dumps(manifest).encode(), timeout=1800,
            headers={"X-Chunk-Manifest": "1", "Content-Type": "application/json",
                     "X-Content-Sha256": sha256_bytes(json.dumps(manifest).encode())})
        if status not in (200, 201, 204):
            raise BackendError("assemble %s -> %s %s"
                               % (path, status, redact(body[:200].decode("utf-8", "replace"))))
        return {"chunks": len(slices), "uploaded": len(to_send),
                "uploaded_bytes": sum(len(s) for _, s in to_send)}

    def _put_chunk(self, digest: str, data: bytes) -> None:
        status, _ = self._req("PUT", "/api/cas/chunks/" + digest, data=data,
                              timeout=600, headers={"X-Content-Sha256": digest})
        if status not in (200, 201, 204):
            raise BackendError("put chunk %s -> %s" % (digest[:12], status))

    # -- scoped tokens (root token only) ----------------------------------
    def mint_token(self, label: str, perm: str = "ro",
                   prefixes: list[str] | None = None, expires_in_secs: int | None = None):
        body = {"label": label, "perm": "ro" if perm in ("ro", "readonly") else "rw",
                "prefixes": prefixes or []}
        if expires_in_secs:
            body["expires_in_secs"] = expires_in_secs
        status, payload = self._call("POST", "/api/tokens", body, timeout=60)
        if status not in (200, 201):
            raise BackendError("mint token -> %s" % status)
        return payload

    def list_tokens(self) -> dict:
        status, payload = self._call("GET", "/api/tokens", timeout=60)
        if status != 200:
            raise BackendError("list tokens -> %s" % status)
        return payload

    def close(self) -> None:
        return None


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
