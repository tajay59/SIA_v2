from __future__ import annotations

from typing import Any

import pytest

from cimh_common.auth import TokenVerifier
from cimh_common.testing import TokenMint

ISSUER = "https://identity.test"


class Keys(TokenMint):
    """`TokenMint` with this package's older call order: `token(sub, role, **claims)`."""

    def __init__(self) -> None:
        super().__init__(issuer=ISSUER, kid="test-key-1")

    def token(self, sub: str = "USR1", role: str = "user", **extra: Any) -> str:  # type: ignore[override]
        return super().token(role, sub, **extra)


@pytest.fixture
def keys() -> Keys:
    return Keys()


@pytest.fixture
def revoked() -> set[str]:
    return set()


@pytest.fixture
def verifier(keys: Keys, revoked: set[str]) -> TokenVerifier:
    async def is_revoked(jti: str, sid: str | None) -> bool:
        return jti in revoked or (sid is not None and sid in revoked)

    v: TokenVerifier = keys.verifier(is_revoked=is_revoked)
    return v
