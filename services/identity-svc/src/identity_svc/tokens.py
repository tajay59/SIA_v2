"""Token issuing for `AUTH_MODE=own` (dev and CI): identity-svc stands in for the suite's sign-in service.

Access tokens have that service's shape, so every service runs one token check in both modes
(`cimh_common.auth`): ES256, header `typ: at+jwt` and `kid`, claims `iss`, `sub`, `aud`, `roles`, `org_id`,
`sid`, `jti`, `iat`, `exp`. No email, no name, no single `role`. One claim is the stand-in's own:
`mfa: false`, only on the token of an admin who has not finished setting up the second factor.

Also here: rotating opaque refresh tokens with reuse detection, sessions, revocation, JWKS and service
tokens (client credentials, `service_token`).

Redis keys (all with TTLs):
  sess:<sid>            JSON {sub, mfa, exp, app}    session; absolute expiry (admins 8 h)
  user_sess:<sub>       SET of sids                  for "revoke all"
  rt:<sha256(token)>    sid                          current refresh token (single use)
  rt_used:<sha256>      sub                          used refresh tokens, for reuse detection
  revoked:session:<sid> 1                            checked by every service (py-common)
  revoked:jti:<jti>     1
  totp_step:<sub>       last accepted TOTP step       replay protection
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from cimh_common.auth import (
    ACCESS_TOKEN_TYP,
    ALGORITHM,
    AUD_SHOP,
    AUD_SIA,
    ROLE_CLIENT,
    ROLE_SERVICE,
    ROLE_SIA_ADMIN,
    SERVICE_AUDIENCE,
)
from cimh_common.ids import ulid

from .config import Settings

# The stand-in has one staff role name to give: v2 has one staff role, and the three names the sign-in
# service knows give the same rights here (cimh_common.auth.role_for).
STAND_IN_STAFF_ROLE = "storekeeper"


def _kid(public_key: ec.EllipticCurvePublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_p256(key: Any) -> bool:
    if not isinstance(key, ec.EllipticCurvePrivateKey | ec.EllipticCurvePublicKey):
        return False
    return isinstance(key.curve, ec.SECP256R1)


def app_for(account_role: str) -> str:
    """The app a stand-in session is for. The login call does not say yet, so it follows the account: staff and
    admins get an SIA token, customers a SHOP token (what each could do before this shape)."""
    return AUD_SIA if account_role in ("staff", "admin") else AUD_SHOP


def roles_for(account_role: str, app: str) -> list[str]:
    """The `roles` claim for an account in an app, in the sign-in service's names. Empty = no access there."""
    if app == AUD_SHOP:
        return [ROLE_CLIENT]
    if app == AUD_SIA:
        if account_role == "admin":
            return [ROLE_SIA_ADMIN]
        if account_role == "staff":
            return [STAND_IN_STAFF_ROLE]
    return []


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    session_id: str


class TokenError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class KeyRing:
    def __init__(self, private_pem: str | None, previous_public_pems: str | None = None) -> None:
        if private_pem:
            key = serialization.load_pem_private_key(private_pem.encode(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey) or not _is_p256(key):
                raise ValueError(
                    "JWT_PRIVATE_KEY must be an EC P-256 key (ES256): "
                    "openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256"
                )
            self.private: ec.EllipticCurvePrivateKey = key
        else:  # dev/test only: an ephemeral key (tokens die with the process)
            # ES256 is ECDSA on P-256 by definition (RFC 7518); the token format fixes the curve.
            # nosemgrep: python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size
            self.private = ec.generate_private_key(ec.SECP256R1())
        self.kid = _kid(self.private.public_key())
        self.public_keys: list[ec.EllipticCurvePublicKey] = [self.private.public_key()]
        for block in (previous_public_pems or "").split("-----END PUBLIC KEY-----"):
            if "BEGIN PUBLIC KEY" in block:
                pub = serialization.load_pem_public_key((block + "-----END PUBLIC KEY-----").encode())
                if isinstance(pub, ec.EllipticCurvePublicKey) and _is_p256(pub):
                    self.public_keys.append(pub)

    def jwks(self) -> dict[str, Any]:
        keys = []
        for pub in self.public_keys:
            jwk: dict[str, Any] = ECAlgorithm.to_jwk(pub, as_dict=True)
            jwk.update(kid=_kid(pub), use="sig", alg=ALGORITHM)
            keys.append(jwk)
        return {"keys": keys}

    def sign(self, claims: dict[str, Any]) -> str:
        return jwt.encode(claims, self.private, algorithm=ALGORITHM, headers={"kid": self.kid, "typ": ACCESS_TOKEN_TYP})


class TokenService:
    def __init__(self, settings: Settings, keys: KeyRing, redis: Any) -> None:
        self.s = settings
        self.keys = keys
        self.redis = redis

    def _access(self, account: dict[str, Any], sid: str, mfa: bool, now: int, app: str) -> str:
        roles = roles_for(account["role"], app)
        if not roles:
            raise TokenError("NO_ACCESS")
        claims: dict[str, Any] = {
            "iss": self.s.issuer,
            "sub": account["id"],
            "aud": app,
            "roles": roles,
            "org_id": account.get("organisationId"),
            "sid": sid,
            "jti": ulid(),
            "iat": now,
            "exp": now + self.s.access_ttl,
        }
        if not mfa:
            claims["mfa"] = False  # the stand-in's own claim; cimh_common.auth.Principal.mfa
        return self.keys.sign(claims)

    async def _new_refresh(self, sid: str, ttl: int) -> str:
        token = "rt_" + secrets.token_urlsafe(32)
        await self.redis.set(f"rt:{_sha(token)}", sid, ex=ttl)
        return token

    async def start_session(self, account: dict[str, Any], *, mfa: bool, app: str | None = None) -> IssuedTokens:
        now = int(time.time())
        sid = ulid()
        app = app or app_for(account["role"])
        access = self._access(account, sid, mfa, now, app)  # refuses before anything is stored
        ttl = self.s.admin_session_ttl if account["role"] == "admin" else self.s.refresh_ttl
        session = {"sub": account["id"], "exp": now + ttl, "mfa": mfa, "app": app}
        await self.redis.set(f"sess:{sid}", json.dumps(session), ex=ttl)
        await self.redis.sadd(f"user_sess:{account['id']}", sid)
        await self.redis.expire(f"user_sess:{account['id']}", self.s.refresh_ttl)
        refresh = await self._new_refresh(sid, min(ttl, self.s.refresh_ttl))
        return IssuedTokens(access, refresh, self.s.access_ttl, sid)

    async def refresh(self, refresh_token: str, load_account: Any) -> tuple[IssuedTokens, dict[str, Any]]:
        """Rotate. A reused token revokes every session of its user (TOKEN_REUSE)."""
        h = _sha(refresh_token)
        sid_raw = await self.redis.getdel(f"rt:{h}")
        if sid_raw is None:
            used_by = await self.redis.get(f"rt_used:{h}")
            if used_by is not None:
                await self.revoke_all(_s(used_by))
                raise TokenError("TOKEN_REUSE")
            raise TokenError("TOKEN_INVALID")
        sid = _s(sid_raw)
        raw = await self.redis.get(f"sess:{sid}")
        if raw is None:
            raise TokenError("SESSION_EXPIRED")
        session = json.loads(raw)
        await self.redis.set(f"rt_used:{h}", session["sub"], ex=self.s.refresh_ttl)
        account = await load_account(session["sub"])
        if account is None or account.get("status") != "ACTIVE":
            await self.revoke_session(sid)
            raise TokenError("ACCOUNT_INACTIVE")
        now = int(time.time())
        remaining = session["exp"] - now
        if remaining <= 0:
            raise TokenError("SESSION_EXPIRED")
        # A session from before the app was recorded, or an account whose role changed (that revokes its
        # sessions, so this is defence in depth): the app follows the account.
        app = session.get("app")
        if not app or not roles_for(account["role"], app):
            app = app_for(account["role"])
        access = self._access(account, sid, bool(session.get("mfa")), now, app)
        new_refresh = await self._new_refresh(sid, min(remaining, self.s.refresh_ttl))
        return IssuedTokens(access, new_refresh, self.s.access_ttl, sid), account

    async def mark_session_mfa(self, sid: str) -> None:
        raw = await self.redis.get(f"sess:{sid}")
        if raw is not None:
            session = json.loads(raw)
            session["mfa"] = True
            ttl = max(1, session["exp"] - int(time.time()))
            await self.redis.set(f"sess:{sid}", json.dumps(session), ex=ttl)

    async def revoke_session(self, sid: str) -> None:
        await self.redis.delete(f"sess:{sid}")
        # Access tokens live 15 min; services check this key until they expire.
        await self.redis.set(f"revoked:session:{sid}", "1", ex=self.s.access_ttl + 60)

    async def revoke_all(self, sub: str, except_sid: str | None = None) -> None:
        sids = [_s(x) for x in await self.redis.smembers(f"user_sess:{sub}")]
        for sid in sids:
            if sid != except_sid:
                await self.revoke_session(sid)
                await self.redis.srem(f"user_sess:{sub}", sid)

    async def accept_totp_step(self, sub: str, step: int) -> bool:
        """Reject a TOTP code whose step was already used (replay)."""
        key = f"totp_step:{sub}"
        last = await self.redis.get(key)
        if last is not None and int(_s(last)) >= step:
            return False
        await self.redis.set(key, str(step), ex=120)
        return True

    def service_token(self, client_id: str, scopes: Iterable[str]) -> tuple[str, int]:
        """A client-credentials token as the sign-in service issues them: `sub` = the client id, the services'
        audience, `roles: ["service"]`, `scope` space separated. No session, no refresh token."""
        now = int(time.time())
        claims = {
            "iss": self.s.issuer,
            "sub": client_id,
            "aud": SERVICE_AUDIENCE,
            "roles": [ROLE_SERVICE],
            "scope": " ".join(sorted(set(scopes))),
            "jti": ulid(),
            "iat": now,
            "exp": now + self.s.service_token_ttl,
        }
        return self.keys.sign(claims), self.s.service_token_ttl


def _s(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
