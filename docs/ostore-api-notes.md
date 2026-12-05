# ostore contract notes

Endpoints this tool relies on, with the quirks that are easy to get wrong. `GET /api/help`
on the server is the authoritative reference; these are the notes earned the hard way.

## Writes

* `PUT /api/files/{path}` accepts `X-Content-Sha256` and verifies while streaming; the
  response echoes `{path,size,md5,sha256,existed}`. No follow-up `list` is needed to
  confirm a digest.
* `X-Link-Sha256: <sha256>` with an **empty** body hardlinks an existing CAS blob into
  place (0 bytes on the wire). A miss fails with `409 CAS_MISSING`.
* `X-Skip-If-Same: 1` (with `X-Content-Sha256`) short-circuits before the body is read —
  it works with `Expect: 100-continue`, so an identical re-upload sends nothing.
* `POST /api/batch` (`?atomic=1` for two-phase) takes ≤256 entries of
  `{path, data_b64 | link_sha256}`, ≤16 MiB decoded. Per-entry failures land in
  `failed[]`; with `atomic=1` nothing is written unless all entries validate.
* `POST /api/commit {staging_dir, target_dir}` renames a staged directory into place —
  the atomicity primitive. The target must not exist.

## Chunked objects

* `PUT|HEAD /api/cas/chunks/{sha256}` (≤16 MiB), `POST /api/cas/chunks/exists
  {digests:[…]}` (≤4096 digests, one RTT) → `{present, missing}`.
* `PUT /api/files/{path}` with `X-Chunk-Manifest: 1` and a JSON body
  `{chunk_size, sha256, chunks:[{sha256,size}]}` assembles the object; missing chunks
  produce `409 MISSING_CHUNKS` plus the `missing` list.
* `GET /api/files/{path}?manifest=1[&compute=1]` returns the stored (or computed)
  manifest, so a client can diff locally instead of downloading.

## Reads

* `GET /api/list?path=&recursive=&checksums=&limit=&offset=` returns
  `{entries, has_more, total_count, total_bytes, offset}`. `total_bytes` counts files
  only; directory sizes need `dir_sizes=1`. Add `fields=`, `format=ndjson`, `since=`,
  `missing_ok=1`, `type=file|dir`.
* Directory entries carry `item_count` and `empty`. Empty-directory tombstones linger
  after deleting the objects inside them.
* **A missing prefix returns 404**, not an empty list, unless `missing_ok=1` is passed.
* `HEAD /api/cas/{sha256}` probes a whole-file CAS blob (`X-Cas-Nlink` = reference count).

## Maintenance

* `POST /api/retention/apply {prefix, unit:"dirs"|"files", sort_by:"name"|"mtime",
  keep_last|keep_daily|keep_weekly|max_age_days, match_glob, dry_run}` →
  `{kept, deleted, bytes_freed, dirs_removed}`. Returns 404 when the prefix is new.
* `DELETE /api/dir?path=&recursive=1&idempotent=1&dry_run=1`,
  `POST /api/prune?path=&dry_run=1` — **both take query parameters**; a JSON body is
  silently ignored, so `POST /api/prune` with `{"path":"nmem"}` prunes from the store
  root. Always check the `path` echoed in the response.
* `GET /api/freshness?prefix=&max_age_sec=&fail_on_stale=1` → `{exists, age_seconds,
  newest_path, newest_mtime, stale}`, also exposed as Prometheus gauges.

## Auth

* Root token: bearer header (`?token=` also works — do not use it, it leaks into logs).
* `POST /api/tokens {label, perm:"ro"|"rw", prefixes:[…], expires_in_secs?}` mints a
  prefix-scoped capability token (plaintext returned once); `GET /api/tokens` lists
  metadata; `DELETE /api/tokens/{id}` revokes.
