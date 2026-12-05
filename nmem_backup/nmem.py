"""nmem side: portable export, settings snapshot, and the change probe.

The probe exists because nmem's own bookkeeping writes constantly (its app-level
`*.db.wal` grows every minute with feed events/telemetry even when idle), so a
file-level fingerprint never settles. Ask the API two questions instead: did any
memory change, and did Working Memory change.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

EXPORT_TIMEOUT = 1800


def _get(base: str, path: str, timeout: int = 60) -> dict:
    with urllib.request.urlopen(base + path, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def export(base: str, dest: str) -> dict:
    """`POST /data/export` — synchronous full portable archive."""
    body = json.dumps({"export_path": dest, "compress": True,
                       "overwrite": True, "async": False}).encode()
    request = urllib.request.Request(base + "/data/export", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=EXPORT_TIMEOUT) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return {"success": False, "http": exc.code,
                "body": exc.read()[:400].decode("utf-8", "replace")}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


def settings(base: str) -> bytes | None:
    """Portable settings snapshot (no keys: ostore/nmem strip them)."""
    try:
        with urllib.request.urlopen(base + "/settings/backup", timeout=120) as response:
            return response.read()
    except Exception:
        return None


PROBE_SCAN_LIMIT = 5


def probe(base: str, since_iso: str) -> dict:
    """Did anything user-meaningful change since `since_iso`?

    Returns ``{"changed": bool, "reason": str, "memories": n, "wm_updated_at": iso}``.
    A failing probe counts as "changed" so a broken nmem can never silently
    suppress a backup.

    Blind spot: `/fs/find` reports memory writes, not relations. Creating a
    semantic link changes no memory row and emits no feed event, so such an edit
    only reaches the object store when `precheck_max_skip` forces an export.
    """
    result = {"changed": False, "reason": "", "memories": 0, "wm_updated_at": None}
    try:
        found = _get(base, "/fs/find?since=%s&limit=%d"
                     % (urllib.parse.quote(since_iso), PROBE_SCAN_LIMIT), timeout=30)
        paths = found.get("paths") or found.get("results") or []
        result["memories"] = len(paths)
        if paths:
            result["changed"] = True
            result["reason"] = "%d memory write(s)" % len(paths)
    except Exception as exc:  # noqa: BLE001
        result["changed"] = True
        result["reason"] = "probe failed: %s" % exc
        return result
    try:
        working = _get(base, "/agent/working-memory", timeout=30)
        result["wm_updated_at"] = working.get("updated_at")
        if result["wm_updated_at"] and result["wm_updated_at"] > since_iso:
            result["changed"] = True
            result["reason"] = (result["reason"] + " + " if result["reason"] else "") \
                + "working memory"
    except Exception:
        pass
    return result


def canonical_settings(raw: bytes) -> bytes:
    """Stable settings view: only `exported_at` churns per call."""
    try:
        obj = json.loads(raw)
    except Exception:
        return raw
    if isinstance(obj, dict):
        obj.pop("exported_at", None)
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
