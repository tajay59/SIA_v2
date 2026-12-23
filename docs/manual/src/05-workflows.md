# 5. Workflows

[← Data](04-data.md) · [Manual home](README.md) · [Next: Security →](06-security.md)

Source: [PRD §5](../PRD.md), [TAD §7](../TAD.md).

## 5.1 Registration and approval

![Registration and approval](images/13-registration-flow.svg)

1. The registrant signs up with name, email, password (≥ 12 characters, checked against known-breached passwords), organisation (free text), department, country and phone.
2. A 6-digit code is emailed (valid 15 min, 5 attempts, at most 3 resends per hour). The `user.registered` event carries only a reference; notification-svc claims the code from identity-svc once and sends it.
3. **`@cimh.edu.bb`** → `ACTIVE` immediately (but cannot request items). **Everyone else** → `PENDING_APPROVAL`; admins on the `registration` email list are notified.
4. An admin approves (linking an organisation and choosing a role) or denies (a reason is required). The user is emailed either way.
5. If an account has been waiting more than 48 h, admins get a reminder.

Account statuses: see [Chapter 2.2](02-users-roles-apps.md#22-account-life-cycle).

**With the suite's sign-in service** (production, not deployed yet) steps 1 and 2 happen on its pages. Everyone waits for a decision, `@cimh.edu.bb` addresses too. The admin decides in SIA under Pending accounts: an organisation (on record or a new name) and customer or staff, or a reason for refusing. identity-svc passes the decision on, and the sign-in service records it and emails the person. If SIA says the decision could not be confirmed, reload the list before deciding again.

## 5.2 Submitting a request

1. A customer (an active member-organisation `user`) adds items to the cart. Pro Bono items are capped at their per-request maximum.
2. At submission the customer gives an invoice address and a delivery address; every quote is in **BBD**.
3. order-svc checks the cart with catalog-svc and saves a copy of each product's details on the request.
4. A cart with **both** paid and Pro Bono items is **split into two requests**.
5. `order.submitted` is published, and staff and the customer are emailed.

## 5.3 Paid request: quote to delivery

![Paid request flow](images/14-paid-request-flow.svg)

| Step | Who | What happens | Status |
|---|---|---|---|
| 1 | Staff | Start quoting. order-svc asks inventory-svc whether the **full** quantity of each line is in stock | `QUOTING` |
| 2 | Staff | Decide where **each line** comes from: lines fully in stock start in **CIMH stock** (priced at catalogue cost); the rest from a supplier whose quote staff upload (customers see it). Enter the **estimated shipping** per supplier and for CIMH stock | |
| 3 | Staff | Send the quote (expires in 30 days). Stock is re-checked; a line no longer fully in stock must go to a supplier | `QUOTED` |
| 4 | System | Generates the **quote agreement** PDF (every item, source, price, estimated shipping, admin fee, total, signature line) and the CIMH stock quote; **reserves the CIMH stock units**; emails the customer; reminder 3 days before expiry | |
| 5 | Customer | **Views the quote, downloads the agreement, signs it, uploads the signed copy** → accepted (commitment to pay). Or **cancels the request** with a reason (stock released) | `ACCEPTED` / `DECLINED` → `CANCELLED` |
| 6 | Staff | A revised quote replaces the agreement; the customer signs the new one | `QUOTED` |
| 7 | Staff | Checks the signature. If it's not acceptable, rejects it with a reason and the customer uploads again (stock stays held, ≥ 7 days) | `QUOTED` |
| 8 | Staff | Confirms the agreement is verified and records purchase-order numbers for each supplier | `PURCHASING` |
| 9 | Staff | Picks the **CIMH-stock lines only**. Supplier items are shipped **direct** to the customer and never enter stock | |
| 10 | Staff | Records each parcel: CIMH's stock items once picked, each supplier's direct shipment (carrier FedEx, DHL, UPS, Hand delivered or Other; tracking number); the customer gets an email per parcel | `SHIPPED` once every line is in a shipment |
| 11 | Staff | Marks delivered; the invoice is generated | `DELIVERED` |

Acceptance records **who, when, from which IP and the signed agreement file**. Only a copy signed for the latest quote version is accepted; earlier versions are kept. The signed total is what CIMH invoices.

### Paid request status flow

![Paid request status flow](images/11-paid-request-status.svg)

A request can be cancelled up to and including `ACCEPTED` (which releases any reserved stock). Once purchasing starts, it can't be cancelled.

## 5.4 Pro Bono request

![Pro Bono request status flow](images/12-probono-request-status.svg)

No quote and no customer acceptance step. Staff approve the request against stock (which reserves the units), then pick, ship and deliver. Staff can reject it with a reason. Cancelling an approved request releases its stock.

## 5.5 Stock reservation

![Stock reservation](images/15-stock-reservation.svg)

- Runs inside inventory-svc as a **MongoDB transaction** (possible because MongoDB runs as a replica set).
- A unit is only ever claimed if `reservedFor` is empty. If the number of units claimed is short, the whole transaction is rolled back.
- Temporary transaction conflicts are retried up to 3 times.
- Release is `reservedFor: orderId → null`, which is safe to repeat.

## 5.6 Stow and pick

![Stow and pick](images/16-stow-pick-flow.svg)

Every scan is sent with an **Idempotency-Key**, so a mobile scan replayed from the offline queue is never applied twice. Each stow or pick updates the unit, adds a `history` record and publishes events that update stock levels (and trigger low-stock emails).

## 5.7 Protected file download

![Protected download](images/17-protected-download.svg)

document-svc checks the caller's permission: staff and admins always have access; a customer must own the request or belong to the same organisation, which document-svc confirms with order-svc. If allowed, nginx streams the file from a hidden internal location. Files are never served from a path the user supplies. In the suite set-up files are in the database, and document-svc sends them itself after the same check.

## 5.8 Notifications (emails)

| Event | Recipients |
|---|---|
| Account registered | User (verification code) |
| Account verified (needs approval) | Admins (`registration` list) + user ("awaiting approval") |
| Account approved / rejected / suspended | User |
| Approval pending > 48 h | Admins |
| Request submitted | Staff (`order` list) + customer |
| Quote ready / reminder (3 days before expiry) / expired | Customer |
| Agreement ready to download and sign | Customer |
| Signed agreement uploaded (quote accepted) / quote declined | Staff |
| Signature rejected (upload again) | Customer |
| Reservation failed (stock gone) | Staff |
| Shipped (with carrier + tracking) / delivered (with invoice) | Customer |
| Cancelled | Customer + staff (`cancellation` list) |
| Low stock | Staff |

All emails are sent by notification-svc through the CIMH mail server, at most once per event, with retries and the DLQ if sending keeps failing. In the suite set-up notification-svc decides who gets which mail and publishes one event per mail (`notify.outbound`); the suite's mail service holds the templates and sends. The mails about registering and approving an account (the first four rows, except the suspension mail) then come from the sign-in service itself.
