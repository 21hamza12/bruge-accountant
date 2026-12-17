# Phase G: client accounts and invoices (plan)

Status: **started** (17 Dec 2026, owner: "start phases G and H"). Builds on
[06-partners-and-invoices.md](06-partners-and-invoices.md) §3–4 and replaces the old invoicing
software (decision 20). Partners stay on their running account (phase F); only the look of their Excel changes (G0).

## 1. What the old documents show

Read from the two PDFs in `intake/invoices/` (never committed):

- One reference per ticket; numbers run on from month to month (`IN<yymm>-<sequence>`).
- No VAT: the HT and TTC amounts are the same.
- **Situation de client:** every purchase (passenger, ticket no, reference, date, product, quantity,
  unit price, amount), every payment (reference, date, mode, account, amount), then total bought,
  total paid, total still owed, and totals per product with a "returned" quantity.
- **Factures impayées:** date, passenger, ticket no, amount, paid, remaining, and the totals.
- Agency block on both: names, phones, e-mail, address, NIF, bank account, wallet number.

## 2. Owner's answers (17 Dec 2026)

1. **How an invoice is made:** "the accountant chooses a client and their current system shows the
   clients tickets and creates the invoice the client may have paid some of the bill". So an invoice
   is made **on demand**, for **one client**, from the tickets the accountant **picks**.
2. **Payments** are recorded by the **accountant and the manager** only.
3. **Numbering:** a **new series**, with a prefix that cannot be confused with the old `IN…`.
4. **The two kinds of invoice** (17 Dec, same day): a direct client gets the documents of §1, which
   the owner sent again as the model; an **agency** that books through Bruge gets the **Excel sheet**
   ("their invoice is the one that is an excel sheet"), the BADI layout of
   [04-findings-first-files.md](04-findings-first-files.md) §3.

## 3. The rules

**A debt comes from the sale, not from the invoice.** A direct sale is owed as soon as it is
entered; an invoice is the document that lists some of it. Otherwise a client nobody invoiced yet
would seem to owe nothing.

**Client account** (positive = the client owes the agency):

| Line | Source | Sign |
|---|---|---|
| Sale | the current version of every active **direct** sale of the client: its P.B | + |
| Payment at the sale | a sale whose payment method is not « Crédit » is paid in full that day | − |
| Payment received later | recorded by the accountant or the manager: date, amount, method, reference | − |
| Opening balance | the unpaid invoices of the old software, on the switch-over day | + |

- A later payment is spread over the **oldest** unpaid sales first, unless the accountant picks the
  sales it pays. A part payment leaves the rest owed (decision 9). Money paid in excess stays as a
  credit on the account.
- Payments are append-only. A mistake is cancelled by a reversal with a reason, never edited.
- A sale corrected or voided after it was paid changes what is owed; the payment never moves.

**Client:** found by phone first, then by exact name; a new one is created otherwise. Two clients
found to be the same person are merged (accountant or manager), and the merge is recorded. A sale
under « CLIENT » (decision 25) with no phone belongs to nobody: it is listed apart, and the
accountant can attach it to a client. On credit, such a sale is shown as a debt **without a name**,
so it is never lost.

**Invoice:**
- Lines are the picked sales, one line per ticket. A sale with several tickets has one price, so
  it goes on an invoice whole, with the price on its first ticket (decision 21).
- It shows the total, what was already paid on those sales, and what remains.
- A sale is on at most one live invoice. An issued invoice is frozen and never changes; a mistake is
  fixed by a **credit note** that cancels it and a new invoice.
- Numbers, proposed: `FA<yymm>-<sequence>` for invoices, `AV…` for credit notes, `RG…` for payments.
  One unbroken sequence per agency and kind, given inside the same transaction, never reused.
- Due 15 days after the invoice date (decision 6).
- **Printable page (A4)**, printed or saved as PDF from the browser: no PDF library, and Arabic is
  drawn correctly.

Agents see nothing new. Nobody but the manager sees profit (decision 24): an invoice shows the P.B
only, never the cost.

## 4. Slices

Each one: tests first, security review, full local suite, GitHub tests, then the owner's OK to merge.

| Slice | Content | Needs |
|---|---|---|
| **G1** | Clients: records, matching from the sales, the list « Clients », one client's sales, attach and merge | – |
| **G2** | The account: payments, oldest first or chosen, reversals, balance | – |
| **G3** | Invoices: pick a client, pick the tickets, create, print, credit note | – |
| **G4** | « Factures impayées », « Situation de client », due-soon and overdue alerts, prepared reminders, chat lookups | – |
| **G0** | The agencies' Excel invoice in the layout they know: one tab per month, the two halves side by side, the same columns, the totals box and the payments with « Solde net ». Replaces the layout of slice F3; the figures and the frozen periods do not change | the owner's OK on the sample |
| **G5** | Switch-over: the unpaid invoices of the old software, entered once per client | the list, on that day |

## 5. G1 as built (17 Dec 2026)

Migration `0021` (three tables), the matching `app/client_links.py`, the person's side
`app/clients.py`, the pages `app/web/routes/clients.py` (`/clients`), one new check
`permissions.can_manage_clients` (manager, accountant). Tests: `tests/test_client_links.py`,
`tests/test_clients.py`, `tests/test_client_pages.py`, `tests/test_migration_0021.py`, and on
Postgres only `tests/test_clients_postgres.py` and the client cases of `tests/test_rls.py`.

- **Tables.** `clients` (code `CU<yymm>-<seq>`, `seq` one running number per agency, both unique
  per agency; `merged_into_id` NULL = active; one active client per phone), `client_merges`
  (append-only), `sale_clients` (one row per sale: the client, a status, and the sale version it
  was settled for). The sale versions are not touched: CLT and AP stay as typed. Nothing is ever
  deleted; a trigger keeps a client's id, agency, `seq`, `code` and `created_at`, and refuses an
  un-merge. FORCE RLS on all three, `GRANTS` extended.
- **Matching.** Phone first; then the exact normalised name (NFKC, case and spaces ignored) when
  one client has it and no phone conflicts; else a new client. Several clients with that name, or
  the same name with another phone: `ambiguous`, listed in « Ventes sans client ». « CLIENT »
  without a phone: `no_name`, never matched, never a client; with a phone, only the phone counts.
  A partner sale: `not_direct`. A matching that raises: `failed`, listed too.
- **Existing sales, and every change.** A sale whose `sale_clients` row is missing or behind
  `sales.current_version` is work to do. The migration reads no sale (it takes the same time
  whatever the data). `sync_sales` settles such sales in batches of 100, each batch one short
  transaction under the agency's advisory lock: right after a sale is saved on the form (that sale
  only, after its own commit), and when a « Clients » page is opened (up to 5 batches; the page
  says how many are still waiting). Repeating it is harmless. Edits, a switch direct/partner and a
  day move all bump the version, whoever made them, so they are picked up the same way. A price
  or day change keeps the client; a new name or phone is matched again (a client made by that one
  sale only is corrected in place). A link chosen by a person stays unless the sale stops being
  direct. A void keeps the link; every list counts active sales only.
- **Locks.** One advisory lock per agency (namespace 170021), always the first lock of its
  transaction, never asked for by a transaction holding a report-day, sale or partner lock. After
  a save it is only tried (`pg_try_advisory_xact_lock`): an agent never waits; a sale that lost the
  race is settled by the next sweep. Two sales of the same new client therefore give one client.
- **Merge.** Recorded in `client_merges`; the merged client points at the kept one (clients merged
  into it earlier are re-pointed, so it is one level deep); links are not rewritten, they are read
  through `merged_into_id`. Its code is never reused. G2 and G3 can keep the client id they were
  written with: « everything of client X » is X and the clients merged into X.
- **Privacy.** Searches are POSTs; URLs carry ids and fixed words; logs and audit details carry ids,
  codes and field names only. No cost and no profit on any client page.
