"""Small shared helpers (digests, compression, chunking)."""

from __future__ import annotations

import gzip
import hashlib


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str, block: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(block), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_and_digest(path: str) -> tuple[bytes, str]:
    """One pass over a file: the bytes (for chunking) and its sha256."""
    with open(path, "rb") as fh:
        data = fh.read()
    return data, sha256_bytes(data)


def gz(data: bytes, level: int = 6) -> bytes:
    return gzip.compress(data, level, mtime=0)


def chunk_slices(data: bytes, size: int) -> list[bytes]:
    return [data[i:i + size] for i in range(0, len(data), size)] or [b""]
