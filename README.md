# nmem-backup

[![tests](https://github.com/DavidMusk93/nmem-backup/actions/workflows/tests.yml/badge.svg)](https://github.com/DavidMusk93/nmem-backup/actions/workflows/tests.yml)

Incremental, atomic snapshots of [Nowledge Mem](https://nowledgemem.com) — or of any
directory of JSONL "families" — to a pluggable object store.

The interesting part is not the copy, it is the *diff*: a zipped nmem export rewrites
whole JSONL families on every export (`nodes/Memory.jsonl` is ~33 MB for ~5k memories),
so naive snapshotting re-uploads everything. This tool diffs at **record level**,
stages a snapshot and publishes it with one atomic rename, and skips the run

```
$ time nmem-backup backup
… SKIP_UNCHANGED last export 2026-12-05T14:48:00Z (57s ago), nmem quiet
real  0m0.121s
```

## Measured (single machine, 3-hourly, ~78 800 records in 289 files)

| approach | payload per run | wall |
| --- | --- | --- |
| full zip every 3 h | 18.7 MB | ~62 s |
| file-level dedup | 43 MB *raw* churn — `nodes/Memory.jsonl` is rewritten wholesale | — |
| **record-level diff (this tool)** | **5–15 KB**, `0 B` when nothing changed | 0.1 s (skip) / ~50 s (export) |
| weekly base, chunked (1 MiB CAS) | only missing chunks travel (10/18 reused between two exports) | — |

## What a run does

0. **Change probe** — `GET /fs/find?since=<snapshot>` + Working Memory `updated_at`.
   Quiet → exit, no export, no tunnel, no bytes. Guarded by `precheck_max_skip`
   (3 h) so a quiet probe can never suppress backups for long — this is also what
   publishes relation-only edits, which `/fs/find` does not report.
1. **Export** — `POST /data/export` (nmem only produces full archives).
2. **Diff** — per-record digests, keyed by `id`/`memory_id`/`thread_id`/`event_id`
   (`start_id|end_id` for edges), with a `(size, mtime_ns)` stat cache so unchanged
   files are never re-read.
3. **Stage** — changed records (one gzipped pack) + changed files written into
   `staging/<ts>/`.
4. **Commit** — one atomic rename to `delta/<ts>` (`POST /api/commit`); a half-finished
   run is never visible.
5. **Base** (weekly, or when the delta exceeds 35 % of the export) — full archive
   assembled server-side from 1 MiB CAS chunks, uploading only missing chunks.
6. **Retention** — one server-side call per prefix + staging sweep.
7. **Record the snapshot instant** — the export's own `manifest.json.exported_at`, so
   anything written during the run is picked up next time (never the end-of-run time).

## Status

Personal infrastructure, published because the numbers above are reproducible and the
diffing approach is reusable. Interfaces are stable enough to read, but there is no API
compatibility promise across majors. Issues and PRs welcome.

## Install

```bash
git clone git@github.com:DavidMusk93/nmem-backup.git ~/dev/nmem-backup
cd ~/dev/nmem-backup
./install.sh                       # wrappers in ~/bin, launchd units, config skeleton
nmem-backup doctor --migrate-token # move the token into the login keychain
nmem-backup backup                 # first run creates a base
```

No dependencies beyond Python 3.9+ (tested on 3.9 locally, 3.11–3.13 in CI) and,
for the `ostore` backend, `ssh`.

`install.sh` never writes a secret: it creates `~/.config/nmem-ostore-backup/config.json`
with mode 0600 and tells you where the token should come from.

## Configuration

Everything lives in `~/.config/nmem-ostore-backup/config.json` (0600, enforced — the
tool refuses to run if it is world-readable; `--fix-perms` repairs it).

```json
{
  "backend": "ostore",
  "ostore": { "ssh_host": "cc", "port": 18781, "remote_root": "nmem/v3", "jobs": 4 },
  "local":  { "root": "~/var/nmem-backup-store" },
  "base_days": 7, "keep_bases": 2, "keep_deltas": 240,
  "chunk_size": 1048576, "precheck": true, "precheck_max_skip": 10800,
  "freshness_max_age": 12600
}
```

The token is **not** read from the config by default — see [docs/security.md](docs/security.md).
Resolution order: `$OSTORE_TOKEN` → login keychain → config file (0600).

## Backends

| backend | storage | notes |
| --- | --- | --- |
| `ostore` | remote HTTP object store | CAS hardlinks (`X-Link-Sha256`), chunk assembly (`X-Chunk-Manifest`), atomic dir commits, server-side retention, scoped read-only tokens |
| `local` | a directory | same semantics, used by the test suite; snapshots on a disk or an rsync target |

The engine only speaks the small interface in
[`nmem_backup/backends/base.py`](nmem_backup/backends/base.py) — ostore is one
*method*, not the design. Adding S3/B2/restic is a single file.

`ostore` here means a self-hosted HTTP object store (the author's) that exposes CAS
hardlinks, chunk assembly, atomic directory commits and server-side retention. Anything
without those primitives still works through the generic paths — `local` shows the
minimum, and is what the test suite runs against.

## Usage

```bash
nmem-backup backup [--dry-run] [--force-base] [--force-export] [--from-zip Z]
nmem-backup check                 # watchdog exit code: 0 fresh/pending, 1 stale
nmem-backup doctor [--json]       # perms, token, backend, chain, nmem state, disk
nmem-backup doctor --migrate-token
nmem-backup token mint-restore --store
nmem-restore --list
nmem-restore --out /tmp/nmem --at 20261205-221907
nmem-restore --out /tmp/nmem --zip /tmp/nmem-import.zip
```

`check` is data-driven: a quiet machine is never reported as stale, a machine that
keeps writing while backups stopped is.

## Tests

```bash
python3 -m unittest discover -s tests -t .   # 36 tests, no network, no nmem needed
```

Includes an offline end-to-end run against the `local` backend (base → NOOP → delta →
restore → point-in-time restore → retention → chunk reuse).

## Layout

```
nmem_backup/
  cli.py        backup/check/restore/doctor/token commands
  backup.py     the run: probe, diff, stage, commit, retain
  restore.py    base + delta replay, portable zip
  index.py      record keys, stat-cached diff, delta packs
  nmem.py       export, settings, change probe
  config.py     config, token resolution, 0600/0700 enforcement, keychain
  logutil.py    log with secret redaction
  backends/     base.py (interface), ostore.py, local.py
```

MIT licensed. See [docs/architecture.md](docs/architecture.md) for the design and
[docs/security.md](docs/security.md) for the credential model.
