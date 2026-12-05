"""Tell the edge that a new delta landed.

The edge polls its object store every few minutes; a notification turns that
into near-realtime freshness. It is strictly best-effort: the delta is already
committed and verified before this runs, so a failure here must never fail the
backup — it only means the edge learns about the pack on its next poll.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from . import config as cfgmod
from .logutil import log, redact


def resolve_token(cfg) -> str | None:
    """Keychain first (preferred), then env — never the config file."""
    service = cfg.get("notify_token_service") or "nmem-edge-notify"
    token = cfgmod.keychain_get(service)
    if token:
        return token
    import os
    return os.environ.get("NMEM_EDGE_NOTIFY_TOKEN") or None


def notify_edge(cfg, detail: dict) -> bool:
    url = (cfg.get("notify_url") or "").strip()
    if not url:
        return False
    if not (url.startswith("https://") or url.startswith("http://127.0.0.1")
            or url.startswith("http://100.")):
        log("NOTIFY_SKIP url must be https:// or a private/tailnet address: %s" % url)
        return False
    token = resolve_token(cfg)
    if not token:
        log("NOTIFY_SKIP no token in keychain service %r"
            % (cfg.get("notify_token_service") or "nmem-edge-notify"))
        return False
    body = json.dumps(detail).encode()
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(request, timeout=int(cfg.get("notify_timeout", 5))) as resp:
            log("NOTIFY ok status=%s" % resp.status)
            return True
    except urllib.error.HTTPError as exc:
        log("NOTIFY_FAIL status=%s %s" % (exc.code, redact(exc.read()[:120].decode("utf-8", "replace"))))
    except Exception as exc:  # noqa: BLE001 - best effort
        log("NOTIFY_FAIL %s" % redact(str(exc)))
    return False
