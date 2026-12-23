"""Internal endpoints admit a service token by its scope (cimh_common.clients), never by the caller's name.

Auth runs before validation, so dummy ids and no body are enough: 403 means "refused", anything else "admitted".
"""

from __future__ import annotations

import pytest

from cimh_common.clients import CLIENT_SCOPES, REQUESTS_READ, REQUESTS_WRITE

from .conftest import MINT, Ctx

ENDPOINTS = [
    ("GET", "/internal/requests/REQX/access?user=USRX", REQUESTS_READ),
    ("GET", "/internal/requests/REQX", REQUESTS_READ),
    ("GET", "/internal/requests/REQX/quote-preview", REQUESTS_READ),
    ("GET", "/internal/invoice-numbers/next?kind=invoice", REQUESTS_READ),
    ("POST", "/internal/requests/REQX/files", REQUESTS_WRITE),
    ("PUT", "/internal/requests/REQX/invoices/invoice", REQUESTS_WRITE),
    ("POST", "/internal/requests/REQX/invoices/invoice/void", REQUESTS_WRITE),
]
CASES = [(m, p, scope, client) for m, p, scope in ENDPOINTS for client in sorted(CLIENT_SCOPES)]


def call(ctx: Ctx, method: str, path: str, token: str) -> int:
    headers = {"Authorization": f"Bearer {token}", "If-Match": "1", "Idempotency-Key": "k-scope-test-0001"}
    return int(ctx.client.request(method, ctx.url(path), headers=headers).status_code)


@pytest.mark.req("TR-AUTH-5")
@pytest.mark.parametrize(("method", "path", "scope", "client"), CASES)
def test_each_client_reaches_only_what_its_scopes_allow(
    ctx: Ctx, method: str, path: str, scope: str, client: str
) -> None:
    status = call(ctx, method, path, MINT.token("service", client))
    if scope in CLIENT_SCOPES[client]:
        assert status not in (401, 403), f"{client} holds {scope}"
    else:
        assert status == 403, f"{client} does not hold {scope}"


@pytest.mark.req("TR-AUTH-5")
@pytest.mark.parametrize(("method", "path", "scope"), ENDPOINTS)
def test_the_scope_decides_not_the_name(ctx: Ctx, method: str, path: str, scope: str) -> None:
    holder = next(c for c in sorted(CLIENT_SCOPES) if scope in CLIENT_SCOPES[c])
    # The usual caller's client id without the scope: refused. An unknown client with exactly it: admitted.
    assert call(ctx, method, path, MINT.token("service", holder, scope="")) == 403
    others = " ".join(sorted(set().union(*CLIENT_SCOPES.values()) - {scope}))
    assert call(ctx, method, path, MINT.token("service", holder, scope=others)) == 403
    assert call(ctx, method, path, MINT.token("service", "some-new-client", scope=scope)) not in (401, 403)
    # People never: even an admin, even with the scope written into the token.
    assert call(ctx, method, path, MINT.token("admin", "USRADMIN", scope=scope)) == 403
