# Security model

## Credentials

| secret | transport | storage |
| --- | --- | --- |
| ostore root token | `Authorization: Bearer` header only (never a query string, which leaks into logs/shell history) | `$OSTORE_TOKEN` → login keychain (`security`) → config file, mode 0600 |
| ostore restore token | same | keychain service `nmem-ostore-backup-restore`, or `~/.config/nmem-ostore-backup/restore-token.json` (0600) |

`nmem-backup doctor --migrate-token` moves a plaintext `token` from the config file into
the login keychain and rewrites the config without it:

```
$ nmem-backup doctor --migrate-token
  ok   token source: keychain:nmem-ostore-backup
  ok   restore token is read-only (write refused)
doctor: healthy
```

Resolution order is `$OSTORE_TOKEN` → keychain → file, and `token_source` in the
config pins one (`"env"`, `"keychain"`, `"file"`, or `"auto"`).

## Least privilege for restores

Backups need write access; restores only need read. Mint a scoped token and let the
restore path use it:

```
$ nmem-backup token mint-restore --store
minted tok_661e3a9f69939_0 (readonly) prefixes=nmem
stored in keychain service nmem-ostore-backup-restore
```

`doctor` verifies the claim: it attempts a write with the restore credential and expects
a refusal. Verified against ostore: `list` → 200, `PUT`/`DELETE`/`retention` → 403,
and outside the `nmem` prefix → 403.

## File permissions

* config `0600`, state dir `0700`, index/state files `0600`, backups dir `0700`.
* `config.enforce_private()` refuses to start otherwise:
  `config /…/config.json has mode 644, must be 600 (run with --fix-perms to repair)`.
* `config.write_private()` writes through `O_EXCL`-style temp files with mode 0600 and
  `os.replace`, so a truncated or world-readable state file never exists.

## Logging

Every log line passes through `logutil.redact()`:

* registered secrets (token values are registered at load time) → `<redacted>`;
* `Bearer …`, `?token=…`, `"token": "…"`, `ost_…`, and bare 64-hex strings.

The log itself is created with mode 0600 and never contains full object bodies.

## Transport

* ostore listens on the remote loopback only; the tunnel is `ssh -L 18781:127.0.0.1:8781`
  (host from config, `BatchMode=yes`, host-key checking left at your ssh defaults).
* `OstoreBackend` refuses `http://` to anything except `127.0.0.1`/`localhost`, so a
  misconfigured host cannot silently send a bearer token in cleartext.
* Uploaded objects are verified end to end: `X-Content-Sha256` on the way in, the
  server's echo in the response, and a checksum listing after the commit.

## What is *not* protected

The backup is not encrypted at rest: it is the nmem export verbatim (JSONL + markdown),
gzipped. Treat the remote store as sensitive as the nmem data itself, and prefer a
backend you control. Field-level redaction is out of scope on purpose — a backup that
silently drops fields is not a backup.
