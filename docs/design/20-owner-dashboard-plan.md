# Phase I, slice I1: the product owner's dashboard (LYAM)

The person who sells LYAM to travel agencies gets a private area under `/owner`: the list of
agencies with counts and dates, adding an agency with its first manager, suspending and
reactivating an agency, and the payments agencies make to the owner, recorded by hand (decision of
the owner, 18 Dec 2026: agencies pay outside the app — cash, transfer, mobile money; no card
processing, no automatic monthly fee).

## 1. The owner account: a platform account, outside every agency

* **Its own tables.** `platform_owners` (phone, display name, Argon2 hash, must-change flag,
  active flag) and `owner_sessions` (sha256 of the cookie token, CSRF secret, idle and absolute
  expiry, revocation). Not a role in `users`: `users.agency_id` is NOT NULL and every composite
  foreign key, policy and session function assumes a user belongs to an agency. A separate table
  means no code path can ever read an agency user as an owner or the reverse.
* **Its own sign-in page, `/owner/login`, and its own cookie** (`__Host-owner_session`). The
  agency pages read only `__Host-session`, the owner pages only `__Host-owner_session`: an owner
  is anonymous to every agency page (sent to `/login`), and an agency session never reaches an
  owner page (404). Both can live in one browser without touching each other.
* **The same machinery**: Argon2id and its concurrency slots (`app.auth.passwords`), the password
  policy, the same token and hash functions and session lifetimes (`app.auth.sessions`), the
  login CSRF double-submit cookie and the synchronizer token (`app.web.csrf`), the per-IP login
  limit (`LOGIN_IP`) plus two owner limits: `OWNER_LOGIN_PHONE`, 5 failures in 15 min per
  phone **and client address** (so somebody who knows the phone and guesses from one address
  cannot keep the owner out of another one), and `OWNER_LOGIN_PHONE_ALL`, 100 in 15 min per phone
  across every address (spread-out guessing stays bounded); the dummy verification on every
  failure (no timing difference), one generic message. `unlock-owner --phone ...` (owner
  connection, audited with the masked phone) clears both for one phone.
* **Created by the CLI only**: `python -m app create-owner --phone ... --name ...`, run with the
  owner database connection like `bootstrap-agency`. The password is read from two hidden
  prompts or `--password-stdin`, never an argument, never echoed or logged; the account must
  change it at its first sign-in (`must_change_password`, a 30-minute session that only reaches
  `/owner/password`). No web route can create an owner: the application role has no INSERT on
  `platform_owners`. A forgotten password: `reset-owner-password --phone ...` (same prompt or
  `--password-stdin`, forced change at the next sign-in, every owner session revoked).

## 2. Row-level security: a second, separate binding

`app/tenancy.py` gains an **owner binding** next to the tenant binding, built the same way: the
owner's id in `session.info`, `set_config('app.owner_id', id, true)` re-applied by the same
`after_begin` listener, transaction-local, never inside a savepoint. Two narrow lookups join
`LOOKUP_KEYS`: `app.owner_login_phone` (exact phone) and `app.owner_session_token_hash`.

* `bind_tenant` refuses a session that has an owner bound, and `bind_owner` refuses one that
  has a tenant bound: an agency request can never carry the owner setting. Only the owner's
  "add an agency" step rebinds a tenant (`rebind_tenant`, the admin path) for the time of its
  own transaction, to write the agency and its manager through the tenant's own policies.
* Migration 0026 adds `app_current_owner_id()` (NULL when unset or empty: fails closed).

| Table | Policies added | App-role grants |
|---|---|---|
| `platform_owners` | `owner_login_lookup` (SELECT, exact phone), `owner_self` (ALL, own row) | SELECT, UPDATE |
| `owner_sessions` | `owner_session_lookup` (SELECT, exact hash), `owner_self` (ALL, own rows) | SELECT, INSERT, UPDATE |
| `owner_payments` | `owner_read` (SELECT), `owner_insert` (INSERT, recorded by the bound owner) | SELECT, INSERT |
| `owner_payment_cancellations` | `owner_read` (SELECT), `owner_insert` (INSERT, by the bound owner) | SELECT, INSERT |
| `agencies` | `owner_read` (SELECT), `owner_update` (UPDATE), `owner_only_update` (RESTRICTIVE, UPDATE), `owner_only_insert` (RESTRICTIVE, INSERT, for the app role) | SELECT, **INSERT, UPDATE** (was SELECT) |
| `users` | `owner_read` (SELECT) | unchanged |
| `user_sessions` | `owner_read` (SELECT) | unchanged |

No agency policy exists on the owner tables, so under a tenant binding they show zero rows and
refuse every write. FORCE ROW LEVEL SECURITY stays on everywhere; nothing connects as the table
owner to get around it. The owner tables are append-only where they hold money (no UPDATE or
DELETE policy or grant, plus triggers on both databases).

**Why agencies gets INSERT and UPDATE.** Adding an agency from the web needs the application
role to insert it (the CLI used the owner connection). The INSERT still has to pass
`tenant_isolation` (`id = app_current_agency_id()`), so only the "take the id, bind it, insert"
sequence of `repository.add_agency_with_manager` can write one. The restrictive
`owner_only_update` policy means only an owner binding can change an agency row (suspension):
an agency cannot un-suspend or rename itself even though UPDATE is granted. Likewise the
restrictive `owner_only_insert` policy, for the app role, lets it insert an agency only under
the owner binding. Migration 0026 creates it for the role that exists then; `grant-app-role`
(`db_roles.apply_grants`) creates or refreshes it for the role it grants, so a role created
later is held back too.

**What the owner reads across agencies, and nothing else.** `agencies` (metadata), `users`
(counted: active accounts per agency; and, on one agency's page, the id, name, phone and role of
its managers who never chose a password, so the owner can issue them a new temporary password)
and `user_sessions` (the latest `last_seen_at` per agency: the "last activity" date). These
three SELECT policies exist only for the owner binding. The row policy cannot hide columns, so
the owner code is kept minimal and guard tests check that the overview selects only aggregate
columns of `users` and `user_sessions` (never a phone, name, hash or token), that the
pending-managers query selects only those four columns (never a hash or a token), and that
`app/owner/` imports no business model (sales, tickets, clients, partners, invoices, payments of
clients, chat). Under the owner binding every business table shows zero rows (a Postgres test
checks each one).

*Possible later hardening* (not done): replace the owner's SELECT policies on `users` and
`user_sessions` by SECURITY DEFINER functions that return only the counts, dates and the
pending-manager columns, so even a mistake in the owner code could not read other columns.

## 3. Suspension

`agencies.suspended_at` (NULL = active). Enforced where sessions are resolved:
`sessions.lookup_session` reads the user together with its agency's `suspended_at` (one query,
as before) and treats a suspended agency like a deactivated user (no session, the request stays
unscoped); `auth.login.authenticate` refuses with the same generic message and the same cost.
Existing sessions are not revoked: they stop working at once and work again after a
reactivation if they have not expired. Reactivation sets `suspended_at` back to NULL. Both are
audited.

## 4. Payments to the owner (append-only)

`owner_payments`: agency, amount (`Numeric(14,2)`, > 0, `money.parse_amount`), currency (3
capital letters; the agency's by default), date paid (not in the future, not before 2020),
method (`cash`, `transfer`, `mobile_money`, `other`), optional period covered (both dates or
neither, from ≤ to), optional note (≤ 200 characters), who recorded it, `request_key`. A wrong
payment is cancelled by `owner_payment_cancellations` (who, when, why: at least 5 characters),
once per payment; nothing is updated or deleted. **Double submits**: the form's `request_key` is
unique per owner; the same form posted again returns the payment already stored; the key reused
with other values is refused. A cancellation posted twice returns the first.

Totals are per currency (never added across currencies), counting non-cancelled payments only:
per agency on its page, overall on `/owner`, and for the filter on `/owner/payments`.

## 5. Routes

| Route | Who |
|---|---|
| `GET/POST /owner/login` | public (the only one) |
| `POST /owner/logout` | anyone (idempotent) |
| `GET/POST /owner/password` | a signed-in owner, also during the forced change |
| `GET /owner` | signed-in owner: agencies table and totals |
| `GET /owner/agencies/new`, `POST /owner/agencies` | add an agency and its manager |
| `GET /owner/agencies/{id}` | details, suspend/reactivate, payments, record, cancel |
| `POST /owner/agencies/{id}/suspend`, `/reactivate` | |
| `POST /owner/agencies/{id}/payments`, `/payments/{pid}/cancel` | |
| `GET /owner/payments` | all payments, filter by agency and dates |
| anything else under `/owner` | 404 |

Everyone who is not a signed-in owner gets **404, not 403**, on every route but the login page:
anonymous visitors, agents, accountants and managers alike, for every method and every path
under `/owner` (a catch-all route turns a method mismatch into a 404 too, so no 405 reveals a
route). The owner check runs before CSRF and before the form is validated, so a POST does not
answer differently either. In front of the routing, `OwnerAreaGuardMiddleware`
(`app/web/security.py`) answers the same standard 404 (same body and security headers) for every
`/owner` path but the sign-in page when the request has no owner cookie or one that cannot be a
token, and for any method no owner route uses (TRACE, CONNECT, ...) on every `/owner` path: so a
body that cannot be parsed (a multipart without boundary) is never parsed, and no 405 or `Allow`
header names a route. With a plausible but unknown cookie, a 400 that comes back before the
session lookup ran (a body-parse error) becomes the same 404. A signed-in owner who still has to
change the password is sent to `/owner/password`.

## 6. What the owner sees, and does not

Sees: each agency's name, slug, currency, active or suspended, creation date, number of active
accounts, date of last activity, payments made to the owner (last date and amount, totals). Does
not see and never queries: sales, tickets, clients, partners, invoices, amounts of the agency's
business, client names, the agency's audit rows, chat. An owner who opens an agency page (`/`,
`/sales`, ...) is anonymous there (redirected to `/login`).

## 7. Threats and answers

| Threat | Answer |
|---|---|
| IDOR across agencies (owner side) | The owner is meant to see every agency's metadata; ids are BIGINT-range checked; an unknown agency or a payment of another agency is a 404 (`payment.agency_id` checked against the path). |
| IDOR across agencies (agency side) | Owner tables have no agency policy; agency-bound sessions see zero rows (Postgres tests). |
| Privilege escalation agency → owner | Separate tables, cookie and binding; `bind_tenant`/`bind_owner` refuse each other; no web path creates an owner; an agency manager's session is never read by the owner pages. SQL injection remains out of scope of RLS, as for tenants (ORM only, code guard on `set_config`). |
| CSRF | Login: double-submit cookie + Origin. Signed-in owner: synchronizer token on `owner_sessions` + Origin, on every unsafe method. |
| Enumeration via 404/403 | Same 404 page for every non-owner, every method, every sub-path; the owner check runs first. `/owner/login` itself exists and says so (as `/login` does). |
| Brute force | `LOGIN_IP` (shared with agencies) + `OWNER_LOGIN_PHONE` (per phone and address) + `OWNER_LOGIN_PHONE_ALL` (per phone, every address); failures only; dummy Argon2 on every failure; one generic message. |
| Owner lock-out by somebody who knows the phone | The tight limit is per address: failures from one address do not block the owner elsewhere. If the ceiling across addresses is reached, `unlock-owner` clears it (owner connection). |
| Double submit | Payment `request_key`; one cancellation per payment; suspending a suspended agency changes nothing; the temporary-password page is the POST response only; re-issuing a manager's temporary password carries the id of the latest one (`temp_passwords.latest_id`, the staff pages' guard), so a reload or double click issues nothing and keeps the password just shown. |
| Temporary password exposure | Shown once in the POST response, `Cache-Control: no-store`, never in a URL, redirect, log or audit row; valid 30 minutes, single use, forced change (the existing flow). |
| Flooding writes | `OWNER_WRITE` (120 an hour per owner) on every owner write, counted and committed before the write. |
| Audit | Every owner write and sign-in is an audit event with no agency (`agency_id` NULL: no tenant can read it) and goes to the JSON log; ids, amounts and dates only. Creating an agency also writes `agency_bootstrapped` and `temp_password_issued` in the new agency. |

## 8. Not in this slice

Purging expired owner sessions (few rows: one owner), editing an agency's name or currency, invoices or receipts for the payments, any
automatic fee.
