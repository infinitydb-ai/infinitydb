# Security policy

InfinityDB stores conversation transcripts and derived facts, so a memory-safety
or data-exposure bug can expose user content directly.

## Reporting a vulnerability

Email **team@infinitydb.ai** with a description, the affected version, and a
minimal reproduction. Do not open a public issue, and do not attach real user
data — use synthetic transcripts.

You will get an acknowledgement within 72 hours and a remediation plan within
seven days. Fixes for confirmed vulnerabilities are released before public
disclosure, and reporters are credited in `CHANGELOG.md` unless they ask not to
be.

## Supported versions

| Version | Supported |
| --- | --- |
| 1.6.x | Yes |
| 1.5.x | Security fixes only |
| < 1.5 | No |

## Design properties worth knowing when assessing risk

- **No network calls in the default path.** `pyproject.toml` declares an empty
  dependency list, and write/read paths make no external request. Optional
  extras ( `[onnx]`, `[postgres]`, `[crypto]`, `[langgraph]`) are opt-in and are
  the only places third-party code is loaded.
- **Local SQLite file.** File permissions, disk encryption and backup handling
  are the operator's responsibility; the engine does not encrypt by default. For
  at-rest encryption use the `[crypto]` extra, which keeps ciphertext separate
  from the keyring.
- **Provenance is not authentication.** The L6 SHA-256 chain proves a fact was
  not altered after it was recorded. It does not prove who recorded it unless
  `[crypto]`'s Ed25519 write signing is enabled, and an unanchored bundle cannot
  detect history rewritten before the first export. See
  [docs/AUDIT.md](docs/AUDIT.md).
- **Prompt injection is in scope for your application.** Memory contents are
  untrusted input by construction. Recall returns stored text; treating it as
  instructions is a caller-side decision.
- **Tenant isolation** is enforced per `(tenant_id, user_id)` in every storage
  operation, with forced Row-Level Security on PostgreSQL. A single SQLite file
  is single-tenant by design.

## Out of scope

Denial of service through unbounded legitimate input, and vulnerabilities that
require an attacker to already have read/write access to the database file or
the keyring.
