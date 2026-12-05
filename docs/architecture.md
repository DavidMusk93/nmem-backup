# Architecture

## Problem

`POST /data/export` is the only way to read all of nmem, and it produces a **full**
archive (~18.7 MB compressed, ~80 MB of JSONL when unpacked, 289 files). It rewrites
every JSONL family on each export: `nodes/Memory.jsonl` alone is 33 MB for ~5k memories
even if one record changed. Two consequences:

1. A 3-hourly job that ships the archive costs ~150 MB/day and ~600 MB of retained
   snapshots for a few KB of actual change.
2. File-level dedup is nearly useless here: measured whole-file churn between two
   consecutive exports was 43.4 MB raw, dominated by that one rewritten file.

## Design

```
probe ──▶ export ──▶ diff ──▶ stage ──▶ commit ──▶ retain ──▶ record snapshot
  │                   │         │         │
quiet → exit      per-record  batch +   atomic rename
                  digests     CAS links  staging → delta/<ts>
```

### Change probe

nmem's own bookkeeping writes constantly — its app-level `nowledge_graph_v2.db.wal`
grows ~130 B/45 s with feed events and telemetry even when idle, and the process holds
a lock that blocks `sqlite3` readers, so file fingerprints never settle. The probe asks
the API instead: `GET /fs/find?since=<ts>&limit=5` (memory writes) and
`GET /agent/working-memory` (`updated_at`). Two cheap calls decide whether a 50-second
export is worth starting. A failing probe counts as "changed" — a broken nmem can never
silently suppress a backup.

Blind spot, bounded: `/fs/find` reports memory writes, not relations. A hand-made
semantic link changes no memory row and emits no feed event, so it is invisible to
the probe; `precheck_max_skip` (default 3 h) forces an export once the last one is
older than that, which is how relation-only edits reach the store. Memory writes
take the fast path (seconds), relations are bounded by that window.

### Records, not files

A record is identified by `id` → `memory_id` → `thread_id` → `event_id` → `skill_id`,
and by `start_id|end_id` for relationship edges. Duplicate keys within a family are
sorted and hashed as a set, so a file with 42 multi-row edges still diffs row by row.
Files without a usable key (some `feed_events/*.jsonl`) fall back to whole-file
digests. Digests are 16 hex chars of SHA-256 (64-bit): with ~80k records the birthday
collision probability is ~1e-10, and the index shrinks ~4× — worth it for a file the
job rewrites every 3 hours.

### Stat cache

Every family/file remembers `(size, mtime_ns)`. On the next run an unchanged stat means
"do not read": a quiet cycle touches a handful of files instead of re-parsing 80 MB.
Measured effect on a changed cycle: only the families that changed are read.

### Atomicity

A snapshot is written into `staging/<ts>/` and published with `POST /api/commit`, a
directory rename. There is no "write the manifest last" convention to get wrong: an
interrupted run leaves an invisible staging directory that the next run sweeps.

### Dedup on the wire

* Changed files are offered as `X-Link-Sha256` (CAS hardlink). If the store already
  holds those bytes the object materialises with **zero** payload; entries the store
  cannot link fail individually and are re-sent with a body in one follow-up batch.
* The periodic full base is assembled server-side from 1 MiB chunks: the client asks
  `POST /api/cas/chunks/exists` and uploads only the missing chunks (measured 10/18
  chunks identical between two exports), then commits the manifest.

### Retention

One `POST /api/retention/apply` per prefix (deltas, bases) instead of a delete loop;
stale staging directories are swept with `DELETE /api/dir?recursive=1`.

### Restore

Newest base at or before `--at`, then every delta after it, in order. Record packs patch
family JSONL files by key, whole files are overwritten, removals delete paths, and every
artifact digest is verified. `--zip` writes a portable archive suitable for
`POST /data/import`. Restored families are rewritten in key order — line sets are
identical to the export, only ordering differs, which is why a byte-diff of the tree is
not empty but a line-set diff is.

`--root auto` falls back from `nmem/v3` to the legacy `nmem/v2` layout, so snapshots
taken before this tool existed stay restorable.

## Snapshot instant

`state/last-export.json` records `at_iso` = the export's **own**
`manifest.json.exported_at`, never the end of the run. Anything written between the
snapshot and the end of the run is therefore still "new" for the next probe. Getting
this backwards silently loses writes, which is the one bug class this design must not
have.

## Why the storage is a backend

The engine talks to eleven methods (`dirs`, `list`, `get`, `put_object`, `put_chunked`,
`batch`, `commit`, `retention`, `dir_delete`, `newest`, `cas_has`). `ostore` implements
them over HTTP with CAS + chunk assembly; `local` implements them over a directory with
a `.cas` tree. The test suite runs the entire pipeline — base, delta, NOOP, retention,
restore, point-in-time — against `local`, with no network and no nmem.

## Failure modes and what the operator sees

| log line | meaning |
| --- | --- |
| `SKIP_UNCHANGED` | nothing changed; no tunnel, no export |
| `PRECHECK change detected` | probe saw writes; full run follows |
| `EXPORT_BUSY` | nmem is running another transfer (409); retried next cycle |
| `UPLOAD_DELTA … verify=ok` | committed and checksum-verified |
| `VERIFY_FAIL` | digest mismatch after commit; the next run re-diffs |
| `FRESHNESS_FAIL` | the chain is older than `freshness_max_age` |
| `CHECK STALE …` | watchdog: data keeps changing, backups stopped |
