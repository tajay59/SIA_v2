# ADR-0017: Sign-in through the suite's sign-in service; identity-svc keeps the sessions

- Status: Accepted (2026-12-23); built, not deployed
- Related: TAD §3.1, §8.1, §8.1.1, SECURITY §4.1 and §7, API README §2, BSD §5.1, ADR-0007, ADR-0018

## Context
CIMH runs several applications and wants one account for all of them: one password, one second factor, one place where access is given and taken away. The suite has a sign-in service for this (OpenID Connect). It issues short-lived ES256 tokens and replaces its refresh token on every use; a refresh token that is used twice counts as stolen and ends the sign-in.

The platform already had its own sign-in (ADR-0007). Development, CI and the staging demo must keep working without the suite.

## Options
1. **The browser holds the tokens** and refreshes them itself: no server-side session, but tokens are within reach of a script, and two tabs that refresh at the same moment end the sign-in.
2. **The gateway keeps the session** with an extra proxy product in front of the services: one more component to run, and no place for approvals, the directory and the phone.
3. **identity-svc keeps the session on the server**; browsers and phones hold a random handle only; the gateway asks identity-svc about every API call and passes the token on.

## Decision
Option 3, behind the setting `AUTH_MODE`:

- `own`: identity-svc signs people in and issues the tokens, as in ADR-0007.
- `suite`: identity-svc is the only client of the sign-in service. It runs the sign-in (authorization code with PKCE, `state`, `nonce`), stores the tokens encrypted in `sessions`, refreshes them one process at a time, and keeps `accounts` as a directory of names, emails and roles.

The setting has **no default**; a service without it does not start. The tokens have the same shape in both modes, so the other services verify them with the same code and do not know who signed the person in. Services identify themselves to each other with client-credentials tokens in both modes.

The mobile app signs in in the phone's browser and receives a session handle for a one-time code, tied to the app by PKCE.

## Consequences
- A stolen handle can be ended on the server; no token ever reaches a browser or a phone.
- identity-svc is asked about every API call (ADR-0007 had avoided that). It has one small answer to give; a host on which it is not ready leaves the load balancer's pool.
- The sign-in service is on the path of all signed-in work. Its outage is felt after at most 15 minutes, when tokens run out (TAD §12, R9).
- Account ids are the sign-in service's ids. Data imported from the legacy system needs a map from old accounts to new ids (MIGRATION_PLAN §4.1).
- Sign-up, passwords, the second factor, roles and suspension leave SHOP and SIA. Approving a sign-up stays in SIA and is passed on.
- A person signs in once a week; use does not extend the session.
- Two ways to sign in must be kept working and tested for as long as `own` exists.
