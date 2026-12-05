"""Backend registry."""

from __future__ import annotations

from .base import Backend, BackendError
from .local import LocalBackend
from .ostore import OstoreBackend

_BACKENDS = {"ostore": OstoreBackend, "local": LocalBackend}


def available() -> list[str]:
    return sorted(_BACKENDS)


def open_backend(cfg, **overrides) -> Backend:
    """Build the configured backend from the `backend` section of the config."""
    name = str(cfg.get("backend", "ostore")).lower()
    if name not in _BACKENDS:
        raise BackendError("unknown backend %r (available: %s)"
                           % (name, ", ".join(available())))
    section = dict(cfg.get(name) or {})
    if name == "ostore":
        section.setdefault("token", cfg.token)
        section.setdefault("jobs", cfg.jobs)
    section.update(overrides)
    if name == "local":
        return LocalBackend(root=section.get("root", "~/var/nmem-backup-store"))
    return OstoreBackend(**{k: v for k, v in section.items()
                            if k in ("token", "port", "ssh_host", "host", "jobs",
                                     "retries", "ensure_tunnel")})


__all__ = ["Backend", "BackendError", "LocalBackend", "OstoreBackend",
           "available", "open_backend"]
