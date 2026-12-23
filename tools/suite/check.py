"""Checks the two hosts run.sh has started, through their gateways only, as a browser would (standard library only).

    python tools/suite/check.py               both hosts up: sign-in at all four gateways, then one request from
                                              the catalogue to its generated document, alternating between the hosts
    python tools/suite/check.py --host1-down  host 1 stopped: what host 2 must still do, and the one thing it cannot
    python tools/suite/check.py --taken-over  then host 2 also runs the background processes: everything works again

Steps that pass from one host to the other are on purpose: sessions, idempotency keys, files and images must not
live on a host.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import time
import uuid
import zlib
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

SHOP1, SIA1 = "http://localhost:18101", "http://localhost:18103"
SHOP2, SIA2 = "http://localhost:18111", "http://localhost:18113"
SIGNIN = "http://localhost:18200"
METRICS = {"host 1": "http://localhost:18121", "host 2": "http://localhost:18131"}
IDENTITY, CATALOG = "/api/identity/v1", "/api/catalog/v1"
INVENTORY, ORDERS, DOCUMENTS = "/api/inventory/v1", "/api/orders/v1", "/api/documents/v1"
# The standard anti-virus test file: harmless, but every scanner reports it.
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
# The stand-in's people (signin.py). A person with a role this application does not know has no access here.
CLIENT, STAFF, NOBODY = "client", "staff", "unknownrole"
EMAIL = {CLIENT: "cass.client@example.org", STAFF: "sam.staff@example.org"}
failures = 0


def check(good: bool, label: str, seen: object = "") -> bool:
    global failures
    failures += not good
    print(("  ok    " if good else "  FAIL  ") + label + ("" if good else f"  [{str(seen)[:300]}]"), flush=True)
    return good


class Answer:
    def __init__(self, status: int, headers: http.client.HTTPMessage, body: bytes, url: str) -> None:
        self.status, self.headers, self.body, self.url = status, headers, body, url

    def json(self) -> Any:
        return json.loads(self.body or b"null")

    def __str__(self) -> str:
        return f"{self.status} {self.url} {self.body[:200]!r}"


class Browser:
    """One person's browser: cookies by host name (as browsers do: ports share them), redirects, Origin and CSRF."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}

    def ask(
        self, method: str, url: str, body: Any = None, headers: dict[str, str] | None = None, *, follow: bool = False
    ) -> Answer:
        for _ in range(10):
            answer = self._one(method, url, body, dict(headers or {}))
            if not (follow and answer.status in (302, 303, 307)):
                return answer
            url, method, body = urljoin(url, answer.headers["Location"]), "GET", None
        raise RuntimeError(f"too many redirects at {url}")

    def _one(self, method: str, url: str, body: Any, headers: dict[str, str]) -> Answer:
        at = urlsplit(url)
        data: bytes | None = body if isinstance(body, bytes) else None
        if body is not None and data is None:
            data = json.dumps(body).encode()
            headers.setdefault("Content-Type", "application/json")
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method != "GET":
            headers.setdefault("Origin", f"{at.scheme}://{at.netloc}")
            headers.setdefault("X-CSRF-Token", self.cookies.get("csrf_token", ""))
        # By address: Windows tries localhost as IPv6 first, which costs two seconds on every connection.
        headers["Host"] = at.netloc
        conn = http.client.HTTPConnection("127.0.0.1", at.port, timeout=60)
        try:
            conn.request(method, at.path + (f"?{at.query}" if at.query else ""), body=data, headers=headers)
            r = conn.getresponse()
            answer = Answer(r.status, r.headers, r.read(), url)
        finally:
            conn.close()
        for line in answer.headers.get_all("Set-Cookie") or []:
            name, _, rest = line.partition("=")
            value = rest.split(";")[0].strip('"')
            if value and "max-age=0" not in line.lower():
                self.cookies[name] = value
            else:
                self.cookies.pop(name, None)
        return answer

    def upload(self, url: str, fields: dict[str, str], name: str, data: bytes, mime: str, part: str = "file") -> Answer:
        edge = uuid.uuid4().hex
        parts = [f'--{edge}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items()]
        parts.append(f'--{edge}\r\nContent-Disposition: form-data; name="{part}"; filename="{name}"\r\n')
        body = ("".join(parts) + f"Content-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{edge}--\r\n".encode()
        return self.ask("POST", url, body, {"Content-Type": f"multipart/form-data; boundary={edge}"})


def sign_in(site: str, app: str, person: str) -> tuple[Browser, Answer]:
    """The whole round trip: the app's sign-in entry, the sign-in service's page (signin.py), back to the app."""
    b = Browser()
    page = b.ask("GET", f"{site}{IDENTITY}/auth/login?app={app}", follow=True)
    if page.status != 200:
        return b, page
    fields = [*parse_qsl(urlsplit(page.url).query), ("person", person)]
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    return b, b.ask("POST", f"{SIGNIN}/authorize", urlencode(fields).encode(), form, follow=True)


def wait_for(what: Callable[[], Any], label: str, seconds: float = 45) -> Any:
    deadline, seen = time.monotonic() + seconds, None
    while time.monotonic() < deadline:
        seen = what()
        if seen:
            check(True, label)
            return seen
        time.sleep(0.5)
    check(False, label, f"not within {seconds:.0f} s")
    return None


def pdf() -> bytes:
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>"]  # fmt: skip
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, o)
    xref = len(out)
    out += b"xref\n0 4\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % n for n in at)
    return out + b"trailer\n<</Size 4/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % xref


def png(side: int = 900) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")

    rows = b"".join(b"\0" + bytes((x * 255 // side, y * 255 // side, 90)[c] for x in range(side) for c in range(3))
                    for y in range(side))  # fmt: skip
    size = side.to_bytes(4, "big")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size + size + b"\x08\x02\0\0\0")
            + chunk(b"IDAT", zlib.compress(rows, 1)) + chunk(b"IEND", b""))  # fmt: skip


def once() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


def pages_and_sign_in(host: str, shop: str, sia: str) -> tuple[Browser, Browser]:
    """What every host must do by itself. Returns a customer's and a staff member's browser."""
    visitor = Browser()
    for name, site in (("SHOP", shop), ("SIA", sia)):
        check(visitor.ask("GET", site + "/health").status == 200, f"{host} {name}: healthy for the load balancer")
        page = visitor.ask("GET", site + "/")
        check(page.status == 200 and b'id="app"' in page.body, f"{host} {name}: page", page)
        r = visitor.ask("GET", site + "/go/account")
        check(
            r.status == 302 and r.headers["Location"].endswith("/profile"),
            f"{host} {name}: link to the account page",
            r,
        )
    check(visitor.ask("GET", f"{shop}{CATALOG}/products").status == 200, f"{host}: a visitor sees the catalogue")
    check(visitor.ask("GET", f"{shop}{IDENTITY}/me").status == 401, f"{host}: a visitor has no account")
    out = []
    for name, site, app, person in (("SHOP", shop, "shop", CLIENT), ("SIA", sia, "sia", STAFF)):
        b, landed = sign_in(site, app, person)
        check(
            landed.status == 200 and landed.url.startswith(site),
            f"{host} {name}: sign-in comes back to the app",
            landed,
        )
        me = b.ask("GET", f"{site}{IDENTITY}/me")
        check(me.status == 200 and me.json().get("email") == EMAIL[person], f"{host} {name}: signed in as {person}", me)
        out.append(b)
    _, landed = sign_in(shop, "shop", NOBODY)
    check("/login?error=no_access" in landed.url, f"{host} SHOP: a person without access is told so", landed.url)
    metrics = {s: visitor.ask("GET", f"{METRICS[host]}/metrics/{s}").status
               for s in ("identity", "catalog", "catalog-push", "inventory", "order", "document")}  # fmt: skip
    check(set(metrics.values()) == {200}, f"{host}: metrics of every service", metrics)
    return out[0], out[1]


def one_request(client: Browser, staff: Browser, one: tuple[str, str], two: tuple[str, str]) -> dict[str, str]:
    """Catalogue, stock, a Pro Bono request and its document, each step on the other host than the one before.
    `one` and `two` are each host's SHOP and SIA (the same host twice when only one is up)."""
    (shop1, sia1), (shop2, sia2) = one, two
    run = uuid.uuid4().hex[:6]
    r = staff.ask("POST", f"{sia1}{CATALOG}/products", {"name": f"Harness gauge {run}", "type": "MET",
                  "department": "Met", "sellable": True, "probono": True, "threshold": 0})  # fmt: skip
    if not check(r.status == 201, "staff makes a product (host 1)", r):
        return {}
    product = r.json()["id"]
    r = staff.upload(f"{sia2}{CATALOG}/products/{product}/images", {}, "gauge.png", png(), "image/png", "files")
    check(r.status in (200, 201, 202), "its photo is uploaded (host 2)", r)

    def photo() -> str | None:
        images = staff.ask("GET", f"{sia1}{CATALOG}/products/{product}").json().get("images") or []
        return next((str(i["url"]) for i in images if i.get("url")), None)

    url = wait_for(photo, "the photo is processed (database, broker, media-worker)")
    if url:
        for site in (shop1, shop2):
            r = Browser().ask("GET", site + url)
            check(r.status == 200 and r.body[8:12] == b"WEBP", f"the photo is served at {site}", r)

    site = staff.ask("POST", f"{sia2}{INVENTORY}/sites", {"name": f"Harness site {run}", "country": "BB"}).json()
    place = staff.ask("POST", f"{sia1}{INVENTORY}/sites/{site['barcode']}/locations", {"name": "Bay 1"}).json()
    r = staff.ask("POST", f"{sia2}{INVENTORY}/locations/{place['barcode']}/shelves", {"count": 1})
    check(r.status == 201, "site, location and shelf (both hosts)", r)
    shelf = r.json()["items"][0]["barcode"]
    r = staff.ask("POST", f"{sia1}{INVENTORY}/labels", {"productId": product, "quantity": 1})
    check(r.status == 201 and bool(r.json().get("fileId")), "unit label with its PDF (inventory calls document-svc)", r)
    unit, key = r.json()["barcodes"][0], once()
    first = staff.ask("POST", f"{sia1}{INVENTORY}/stow", {"unit": unit, "shelf": shelf}, key)
    again = staff.ask("POST", f"{sia2}{INVENTORY}/stow", {"unit": unit, "shelf": shelf}, key)
    check(first.status == 200, "the unit is stowed (host 1)", first)
    check(
        again.status == 200 and again.json() == first.json(),
        "the same scan sent again to host 2 gets the same answer",
        again,
    )
    wait_for(
        lambda: Browser().ask("GET", f"{shop2}{CATALOG}/products/{product}").json().get("inStock"), "SHOP says in stock"
    )

    r = client.ask("PUT", f"{shop1}{ORDERS}/cart/lines/{product}", {"qty": 1})
    check(r.status == 200, "the customer puts it in the cart (host 1)", r)
    ship_to = {
        "line1": "Husbands",
        "city": "St James",
        "country": "BB",
        "firstname": "Una",
        "lastname": "User",
        "email": EMAIL[CLIENT],
    }
    r = client.ask("POST", f"{shop2}{ORDERS}/requests", {"currency": "BBD", "shipTo": ship_to}, once())
    if not check(r.status == 201, "and sends the request (host 2)", r):
        return {}
    rid = r.json()["requests"][0]["id"]

    def act(site: str, action: str, body: Any = None) -> Answer:
        version = staff.ask("GET", f"{site}{ORDERS}/requests/{rid}").json()["version"]
        return staff.ask("POST", f"{site}{ORDERS}/requests/{rid}/{action}", body, {"If-Match": str(version)})

    r = act(sia1, "approve")
    check(r.status == 200, "staff approve it (host 1)", r)

    def held() -> bool:
        line = staff.ask("GET", f"{sia2}{ORDERS}/requests/{rid}").json()["lines"][0]
        return bool((line.get("reservation") or {}).get("status") == "RESERVED")

    wait_for(held, "the unit is reserved (order-svc, broker, inventory-svc and back)")

    r = staff.upload(
        f"{sia1}{DOCUMENTS}/files", {"requestId": rid, "kind": "upload"}, "note.pdf", pdf(), "application/pdf"
    )
    if check(r.status == 201, "staff add a file, scanned by ClamAV (host 1)", r):
        fid = r.json()["id"]
        r = client.ask("GET", f"{shop2}{DOCUMENTS}/files/{fid}")
        check(r.status == 200 and r.body == pdf(), "and the customer reads it at host 2", r)
        r = Browser().ask("GET", f"{shop2}{DOCUMENTS}/files/{fid}")
        check(r.status == 401, "nobody else can", r)
    r = staff.upload(
        f"{sia2}{DOCUMENTS}/files", {"requestId": rid, "kind": "upload"}, "bad.pdf", EICAR, "application/pdf"
    )
    check(
        r.status == 422 and r.json().get("code") == "FILE_INFECTED",
        "an infected file is refused at host 2 (host 1's ClamAV)",
        r,
    )

    r = staff.ask("POST", f"{sia2}{ORDERS}/requests/{rid}/picks", {"lineId": "L1", "unit": unit}, once())
    check(r.status == 200, "the unit is picked (host 2)", r)
    box = {"source": "CIMH", "lineIds": ["L1"], "carrier": "HAND", "cost": "0.00", "date": time.strftime("%Y-%m-%d")}
    r = act(sia1, "shipments", box)
    check(r.status in (200, 201), "handed over (host 1)", r)
    r = act(sia2, "deliver")
    check(r.status == 200 and r.json()["status"] == "DELIVERED", "delivered (host 2)", r)

    def document() -> str | None:
        files = client.ask("GET", f"{shop1}{ORDERS}/requests/{rid}").json().get("files") or []
        return next((str(f["id"]) for f in files if f["kind"] == "probono_invoice"), None)

    fid = wait_for(document, "the delivery note is generated (document-consumer)")
    if fid:
        r = client.ask("GET", f"{shop2}{DOCUMENTS}/files/{fid}")
        check(r.status == 200 and r.body.startswith(b"%PDF-"), "and the customer downloads it (host 2)", r)
    return {"product": product, "request": rid, "photo": url or ""}


def sessions_across(client: Browser, staff: Browser) -> None:
    r = client.ask("GET", f"{SHOP2}{IDENTITY}/me")
    check(r.status == 200, "a session made at host 1 is good at host 2", r)
    r = staff.ask("POST", f"{SIA1}{IDENTITY}/auth/logout", headers={"X-CSRF-Token": "wrong"})
    check(r.status == 403, "signing out without the page's token is refused", r)
    old = dict(staff.cookies)
    r = staff.ask("POST", f"{SIA2}{IDENTITY}/auth/logout")
    check(r.status == 200 and "redirectTo" in r.json(), "staff sign out at host 2", r)
    staff.cookies = old  # a copy of the cookie somebody kept
    r = staff.ask("GET", f"{SIA1}{IDENTITY}/me")
    check(r.status == 401, "the old cookie is dead at host 1", r)


def kafka(tool: str, *args: str, given: str = "") -> str:
    """A Kafka command line tool in the stand-in broker's container, as the broker's own (super) user."""
    argv = ["docker", "exec", "-i", "stores-standins-kafka-1", f"/opt/kafka/bin/{tool}.sh", "--bootstrap-server",
            "kafka:9094", *args]  # fmt: skip
    return subprocess.run(argv, input=given, capture_output=True, text=True, encoding="utf-8", timeout=90).stdout


def mail_event(request: str) -> None:
    config = ["--consumer.config", "/in/ssl.properties", "--from-beginning", "--timeout-ms", "8000"]
    lines = kafka("kafka-console-consumer", "--topic", "notify.outbound", *config).splitlines()
    mails = [m for m in map(json.loads, lines) if request in json.dumps(m)]
    good = bool(mails) and all(m["template"].startswith("stores_") and "@" not in json.dumps(m) for m in mails)
    check(good, "the mail service gets one event per mail, with no address in it", mails or lines[-2:])


def ended_elsewhere() -> None:
    """The sign-in service ends a session, and disables an account."""
    lab = Browser()
    for how in ("logout", "disable"):
        key = f"{how}-{uuid.uuid4().hex[:6]}"
        person = {
            "name": f"Late {how.title()}",
            "key": key,
            "email": f"{key}@example.org",
            "roles": {"stores": ["client"]},
        }
        who = lab.ask("POST", f"{SIGNIN}/test/people", person).json()
        b, landed = sign_in(SHOP1, "shop", key)
        check(b.ask("GET", f"{SHOP2}{IDENTITY}/me").status == 200, f"a new customer signs in ({how})", landed)
        if how == "logout":
            r = lab.ask("POST", f"{SIGNIN}/test/people/{key}/logout", {})
            told = [c["status"] for c in r.json()["backchannel"]]
            check(bool(told) and set(told) == {200}, "the logout notice is accepted", r)
            check(b.ask("GET", f"{SHOP2}{IDENTITY}/me").status == 401, "signed out there = signed out here at once")
            continue
        lab.ask("POST", f"{SIGNIN}/test/people/{key}/disable", {"backchannel": False})
        check(
            b.ask("GET", f"{SHOP2}{IDENTITY}/me").status == 200, "disabled there, no word yet: the token still counts"
        )
        event = {
            "event_id": str(uuid.uuid4()),
            "type": "audit.recorded",
            "data": {"action": "user.disable", "target": who["id"]},
        }
        config = ["--producer.config", "/in/ssl.properties"]
        kafka("kafka-console-producer", "--topic", "audit", *config, given=json.dumps(event) + "\n")

        def refused(b: Browser = b) -> bool:
            return b.ask("GET", f"{SHOP2}{IDENTITY}/me").status == 401

        wait_for(refused, "its account event ends the session here")


def main() -> int:
    if "--taken-over" in sys.argv:
        print("  (every step runs on host 2, whatever its name says)")
        client, staff = sign_in(SHOP2, "shop", CLIENT)[0], sign_in(SIA2, "sia", STAFF)[0]
        made = one_request(client, staff, (SHOP2, SIA2), (SHOP2, SIA2))
        if made:
            mail_event(made["request"])
    elif "--host1-down" in sys.argv:
        client, staff = pages_and_sign_in("host 2", SHOP2, SIA2)
        items = client.ask("GET", f"{SHOP2}{ORDERS}/requests").json()["items"]
        if check(bool(items), "host 2 alone: the customer sees the earlier request"):
            rid = items[0]["id"]
            files = client.ask("GET", f"{SHOP2}{ORDERS}/requests/{rid}").json()["files"]
            r = client.ask("GET", f"{SHOP2}{DOCUMENTS}/files/{files[0]['id']}")
            check(r.status == 200, "host 2 alone: files are downloaded", r)
            fields = {"requestId": rid, "kind": "upload"}
            r = staff.upload(f"{SIA2}{DOCUMENTS}/files", fields, "note.pdf", pdf(), "application/pdf")
            check(r.status == 503, "host 2 alone: uploads wait for ClamAV (503, nothing stored)", r)
        r = staff.ask("GET", f"{SIA2}{INVENTORY}/history")
        check(r.status == 200, "host 2 alone: staff see the history", r)
    else:
        client, staff = pages_and_sign_in("host 1", SHOP1, SIA1)
        pages_and_sign_in("host 2", SHOP2, SIA2)
        made = one_request(client, staff, (SHOP1, SIA1), (SHOP2, SIA2))
        if made:
            mail_event(made["request"])
        ended_elsewhere()
        sessions_across(client, staff)
    print(f"{failures} check(s) failed" if failures else "  all checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
