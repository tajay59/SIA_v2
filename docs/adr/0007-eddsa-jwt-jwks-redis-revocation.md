# ADR-0007: ES256 tokens verified locally via JWKS; revocation in Redis

- Status: Accepted (2026-11-06); amended 2026-12-23: ES256 instead of EdDSA, and revocation only where identity-svc signs people in (ADR-0017). The file keeps its first name so that links to it stay valid.
- Related: TAD §8.1, SECURITY, API README §2, ADR-0017

## Context
Every service must know who is calling without asking identity-svc on every request, and suspending an account must take effect at once. The legacy app used shared-secret tokens and a SQLite token store.

## Options
1. **Opaque session ids checked with identity on every call**: simple revocation; identity becomes a hot dependency for all traffic.
2. **Shared-secret JWT (HS256)**: any service that can verify a token can also forge one.
3. **Asymmetric JWT (ES256) verified from the issuer's JWKS, with a revocation list in Redis.**

## Decision
Option 3.

**In both modes:** tokens are signed with ES256 and nothing else is accepted. They carry `typ: at+jwt`, a `kid`, one audience, `roles`, `org_id` and `sid`, and no email or name (TAD §8.1). Every service verifies them itself against the issuer's JWKS. Service tokens are refused on user endpoints.

**Only where identity-svc signs people in (`AUTH_MODE=own`):** access tokens last 15 min; refresh tokens 7 days and are replaced on every use. Revoked sessions and suspended accounts are checked in Redis, and that check fails closed. Web uses cookies + a CSRF header; mobile uses Bearer. Passwords use Argon2id (m=19 MiB, t=2, p=1). Admins must enrol MFA; until then every endpoint except MFA set-up returns 403 `MFA_REQUIRED`.

**With the suite's sign-in service (`AUTH_MODE=suite`)** the session lives on the server and ending it is enough; there is no revocation list (ADR-0017).

**Why ES256 instead of EdDSA (amendment):** it is what the suite's sign-in service signs with. One algorithm in both modes means one verifier and one set of tests.

## Consequences
- Services verify offline. In own mode identity is needed only for login, refresh and JWKS.
- Own mode: Redis is on the auth path: an outage refuses requests rather than letting revoked tokens through.
- Key rotation = publish the new key in JWKS before signing with it.
- Duplicate cookie names on a shared host are handled by trying each value in browser order (py-common `cookie_values`).
