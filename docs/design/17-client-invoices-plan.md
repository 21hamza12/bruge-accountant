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

**Client** (owner, 17 Dec 2026, replacing "found by phone first"): **a link is made automatically
only when nothing contradicts it. Otherwise the sale waits in « Ventes sans client » with a
suggestion**, and a person confirms it.
- The same phone and the same name: linked. The same phone and another name (a family, a
  spelling): it waits, « Même téléphone que … ». A confirmation is remembered: the same name and
  phone pair then goes to that client by itself.
- The same name: linked only when neither the sale nor the client has a phone and exactly one
  client has that name; otherwise it waits, « Même nom que … ».
- Nobody fits: a new client. The automatic matching never writes a phone or a name onto an
  existing client.
- A phone of the agency (its details) or of one of its users never identifies a client.
- « CLIENT » and the like (« CLIENT DIRECT », « PASSAGER », « X », a single letter) are no name:
  without a phone the sale belongs to nobody; with one it waits; no client is created or renamed
  from it. On credit, such a sale is shown as a debt **without a name**, so it is never lost.
- A person's choice stays while the sale's name and phone stay; when they change, the sale waits
  again with the former client suggested. A switch to a partner sale clears the link.
- Two clients found to be the same person are merged (accountant or manager), and the merge is
  recorded. Every change of a link is kept in an append-only history.
- **A wrong confirmation can be undone** (review 3, 18 Dec 2026). The owner of the very name and
  phone always wins over a remembered pair. A pair is never edited, only retired: when the
  accountant forgets it (« Oublier » on the client's page), attaches it to another client or to
  its true owner, or removes or changes the phone of its client. The sales the pair linked by
  itself, that nobody confirmed, then wait again with a suggestion; a sale can also be put back
  by hand (« Remettre à vérifier »). A renamed client keeps its former name, which only suggests
  it. A re-check never creates a client.
- **A debt never vanishes while a sale waits. The rule G2 follows:** an active direct sale that
  waits counts on the account of its **former client** (the client it belonged to before it
  started waiting, `sale_clients.former_client_id`, read through merges), else on that of its
  **suggested client**, else as a **debt without a name**. It moves to its real client the moment
  a person or the matching links it. The former client is kept however often the sale changes
  while it waits; only a link clears it.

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

## G0 as built (17 Dec 2026)

The owner: « their invoice is the one that is an excel sheet »; on the sample (invented data,
`intake/`, never committed): « yes it looks right ». Code: `app/partner_statement.py` (the
workbook), `report_seq_numbers` in `app/partner_accounts.py`, `_snapshot` in `app/partner_book.py`.
Tests: `tests/test_partner_statement.py`. No migration: the new fields live in the snapshot JSON.

- **One tab per month** (« JAN » … « DEC »), title « <agency> — Compte : <partner> — <Mois année> ».
  Each half is a block: its title (« Du 1 au 15 octobre », « — PROVISOIRE » for an open half),
  the ticket table (DATE, SEQ NO, A/L, DOC NM, TOTAL DOC, PAX NAME, AS, TRNC, RLOC, Frais BRG,
  P.T; the fee column is « Frais », not the sample's « Frais BRG », because several agencies use
  the application) with its « Total » row, then two columns further the box TT PT / TT DOC and the ledger
  (Date, Credit, Debit; « Solde précédent », the payments with their method and reference, Total,
  Solde, « Solde net », the sentence). The second block starts 19 columns after the first, as in
  the sample. Colours, number formats (`#,##0`, `#,##0.00` when there are cents) and `d-mmm`
  dates are the sample's.
- **Which halves:** the first half's file has the left block only; the second half's file has
  both, the first on the left. A half the account does not have (an account that starts on the
  16th) is left out and the other takes the left place. The second half must open on the first
  one's closing balance, or nothing is printed (`StatementError`, the 409 page).
- **Figures unchanged:** a closed half still comes only from its frozen row and snapshot, checked
  to add up; only the snapshots of the halves printed are read (one or two queries by id). An open
  half is live. File name, permission and rate limit are F3's; the file name follows the half
  asked for (the right-hand one). The audit event keeps F3's keys for that half and adds
  `halves`: every half printed, as start, end, period id and provisional (ids and dates only).
  The 409 page names the half that cannot be printed (« Demi-mois qui ne peut pas être
  imprimé : du 1 au 15 octobre 2026. »).
- **Signs, the partners' way:** « Solde précédent » is in Debit (a credit in the partner's favour
  is a negative debit), « Solde » = payments − previous balance, « Solde net » = Solde − TT PT,
  i.e. minus the application's balance: negative when the partner owes. The last line: « Reste à
  payer à <agency> : … MRU », « Crédit en faveur de <partner> : … MRU » or « Compte soldé ». The
  agency is the French name of « Coordonnées de l'agence », else `agencies.name`.
- **« Pour payer »** (review, 17 Dec): under the last sentence of the newest half only, one line
  each for bank, account, Bankily, Masrvi, Sedad, phones and NIF from « Coordonnées de l'agence »;
  only what is filled in, and no block at all when nothing is. It sits below everything else of
  its block, so nothing of the approved layout moves. The Arabic name, the address and the e-mail
  are not on this sheet; the help text of the details page says what is printed where.
- **Correction lines** never show the sale's internal id: « Vente #12 modifiée après … » becomes
  « Billet 3940000001 : vente modifiée après … » (« Billets a, b : … » for several). The ticket
  numbers come from the sale's latest version with tickets (`sale_doc_numbers`): frozen as
  `doc_numbers` in the snapshot by a close since this change, read live for an open half. Without
  them (an older snapshot) the text is neutral: « Vente modifiée après … ». The stored reason is
  unchanged (the application's pages keep « Vente #12 »).
- **The line form** says under « Motif » that the reason is printed on the sheet sent to the
  partner.
- **Manual lines** are rows of the ticket table after the tickets: date, the label under PAX NAME
  (« Pénalité compagnie (ADM) : <reason> », « Remboursement … », « Frais de changement : … », a
  correction's own text), the kind's code under TRNC, the signed amount under TOTAL DOC and P.T,
  no fee. So TT DOC = Σ TOTAL DOC (lines included), Frais BRG total = Σ fees, TT PT = TT DOC +
  fees, as in the sample. A rejected or still pending line is not printed at all (the totals never
  counted it).
- **SEQ NO and AS:** AS is the sale's agent sign; SEQ NO is the SEQ NO of the ticket's line in the
  latest Amadeus report uploaded for the sale's day (`report_seq_numbers`, one query; an identical
  re-upload is followed to the upload holding the lines). A ticket the report does not hold, or
  holds only as RFND/CANX, has a blank SEQ NO. A close since G0 writes `staff_sign` per sale and
  `seq_no` per ticket into the snapshot; an open half reads them live. A snapshot closed before G0
  has neither: those cells stay blank, never filled from live data.
- **Unchanged guards:** every typed text goes through `clean_text` then `neutralise` and is a
  string cell; a typed part joined into a longer text (the title, the payment note, the label, the
  sentence) is cleaned on its own first. Amounts are `Decimal`, dates real dates, nothing is a
  formula.
- **Size and printing:** tested with 200 tickets and 30 payments in a half. Landscape A4, one page
  wide, as many pages long as needed, rows 1–4 repeated on each page.

Only Postgres on GitHub can verify: the `report_seq_numbers` and `sale_doc_numbers` queries
under FORCE RLS (both also filter on the agency explicitly), and the close writing the new
snapshot fields there.

## 5. G1 as built (17 Dec 2026, review 3 on 18 Dec)

Migration `0021` (six tables), the matching `app/client_links.py`, the person's side
`app/clients.py`, the pages `app/web/routes/clients.py` (`/clients`), one new check
`permissions.can_manage_clients` (manager, accountant), one command `link-clients`. Tests:
`tests/test_client_links.py`, `tests/test_clients.py`, `tests/test_client_corrections.py` (the
wrong-person scenarios), `tests/test_client_pages.py`, `tests/test_migration_0021.py`,
`tests/test_cli_link_clients.py`, and on Postgres only `tests/test_clients_postgres.py` and the
client cases of `tests/test_rls.py`.

- **Tables.** `clients` (code `CU<yymm>-<seq>`, `seq` one running number per agency, both unique
  per agency; `merged_into_id` NULL = active; one active client per phone), `client_merges`
  (append-only), `sale_clients` (one row per sale: the client, a status, the sale version it was
  settled for, the remembered pair it came through `via_alias_id`, and while it waits its
  `former_client_id`). The sale versions are not touched: CLT and AP stay as typed. Nothing is
  ever deleted; a trigger keeps a client's id, agency, `seq`, `code` and `created_at`, and refuses
  an un-merge. `client_aliases`: the names a client is remembered by, a pair (name, phone) a
  person confirmed or a former name (no phone); never edited, only retired once
  (`retired_at`, `retired_by_user_id`, a trigger), one live pair per (name, phone) and one live
  former name per client and name (partial unique indexes). `sale_client_events` and
  `client_alias_events` (the histories, append-only: ids, a reason or an action, who, when).
  FORCE RLS on all six, composite foreign keys, `GRANTS` extended.
- **Matching** (rule of §3): the same phone with the same name (the client's or one merged into
  it) first, so the owner of the very pair always wins; then a live remembered pair (the link
  records it, reason `via_alias`); the name alone when no phone is on either side and one client
  has it; else a new client. Everything else waits with a status (`same_phone`, `same_name`,
  `ambiguous`, `changed`, `no_name`, `failed`, `recheck`) and a suggested client. A former name
  only suggests its client (`same_name`). The agency's numbers (users, details, wallets) are
  ignored. Placeholders: « CLIENT », « CLIENT DIRECT », « PASSAGER », « INCONNU », « X », one
  letter, no letter at all.
- **Undoing a wrong confirmation.** A pair is withdrawn (`client_links.withdraw_alias`) when the
  accountant forgets it (« Oublier », on the client's page, which lists the live names of the
  client and of those merged into it), when the same pair is attached to another client (action
  `moved`; remembered again for that client only when asked), when its client's phone is removed
  or changed (`phone_changed`), and when a person's change (an edit, a merge, a new client with a
  phone) makes a client the owner of that very name and phone (`claim_pairs`, `moved`). The
  sales it linked by itself that nobody confirmed then wait as `recheck`, with a suggestion: the
  client it moved to, else what the matching says now, else the client they were on. A sale
  whose client may no longer change (`may_change_client`) stays. « Remettre à vérifier » on a
  client's page puts one sale back the same way (reason `detached`), and forgets the pair of its
  name and phone when it leads to that client, so the next sale does not go there by itself.
- **Existing sales, and every change.** A sale whose `sale_clients` row is missing or behind
  `sales.current_version` is work to do (version 0: look again). The migration reads no sale.
  `sync_sales` settles such sales in batches of 100, each batch one short transaction: right after
  a sale is saved on the form (that sale only, after its own commit), when a « Clients » page is
  opened (up to 5 batches; the page says how many are still waiting), and with
  `python -m app link-clients --agency <slug>` (every batch until none is left; counts only; the
  runbook says when). Repeating it is harmless. A price or day change keeps the link. A new name
  or phone is matched again; a person's choice then waits as `changed`. A client created by one
  sale alone follows a typo correction, only when `may_change_client` says yes for that sale; when
  the corrected sale goes to somebody else, that client loses its phone. One sale that raises
  anything is marked `failed` and the page still opens.
- **A person's correction** (edit, merge, attach, forget) makes only the waiting sales that name,
  suggest or share a phone with the clients touched look again (`same_phone`, `same_name`,
  `ambiguous`, `failed`), under the same rule. **A re-check never creates a client**: it links, or
  the sale keeps waiting with its suggestion. A rename remembers the former name. `changed`,
  `no_name` and `recheck` still wait for a person.
- **Attaching by hand** changes the client's record only when the person ticks « Ajouter le
  numéro » or « Prendre le nom », audited by field name. « Ventes sans client » shows groups (one
  status, one suggested client, one name and phone), the same phone first, then former choices,
  the same name, the rest. Only `same_phone` and `same_name` groups have the one-click button
  (up to 50 sales, the count on it); the post carries the status, the client and each sale's
  version that the page showed, and a sale that no longer matches all of them, or has another
  name and phone than the others, is left out and the page says so. The pair is remembered only
  when the visible box « Retenir ce nom et ce numéro » is ticked (unticked by default). `changed`,
  `no_name`, `ambiguous`, `failed` and `recheck` are settled sale by sale.
- **History and G2/G3.** `sale_client_events`: every change of status or client, with the sale
  version, a reason code (`first`, `sale_changed`, `retry`, `attached`, `attached_new`, `error`,
  `via_alias`, `pair_withdrawn`, `detached`), the person or NULL for the matching, the time.
  `client_alias_events`: `remembered`, `former_name`, `forgotten`, `moved`, `phone_changed`,
  `renamed`, always by a person. `client_links.may_change_client` (yes for now) is asked by every
  path that changes the client of a sale, the in-place correction of a client included; G2 and
  G3 make it say no for a sale invoiced or paid. The former client of a waiting sale is never
  lost: the rule G2 follows is in §3.
- **Locks.** One advisory lock per agency (namespace 170021), always the first lock of its
  transaction, never asked for by a transaction holding a report-day, sale or partner lock. After
  a save it is only tried (`pg_try_advisory_xact_lock`): an agent never waits; a sale that lost the
  race is settled by the next sweep. Two sales of the same new client therefore give one client.
  A batch then takes KEY SHARE on its sales with SKIP LOCKED (a sale being edited is left for the
  next batch) and sets `lock_timeout` to 2 s; a timeout counts as a lost lock. `link-clients`
  waits for the lock like a page does, pauses between batches and tries a lost batch again three
  times. The migration sets `lock_timeout` to 5 s. A trigger refuses a merge into a client that is
  itself merged.
- **Merge.** Recorded in `client_merges`; the merged client points at the kept one (clients merged
  into it earlier are re-pointed, so it is one level deep); links and pairs are not rewritten,
  they are read through `merged_into_id`. Its code is never reused. G2 and G3 can keep the client
  id they were written with: « everything of client X » is X and the clients merged into X.
- **Rollback.** `init-db` on a database whose revision is a later one of ours leaves it alone,
  exit 0, and sends an alert; a database that says it is later but lacks tables of this release
  (core ones or those of our head) is refused, exit 1. From 0021 on, a test refuses any migration
  that adds a NOT NULL column without a default to an existing table, so the previous release
  keeps working on the newer database.
- **Privacy.** Searches are POSTs; URLs carry ids and fixed words; logs, audit details and the
  command's output carry ids, codes, counts and field names only. No cost and no profit on any
  client page.

## 6. G2 as built (18 Dec 2026)

Migration `0022` (six tables), the arithmetic `app/client_ledger.py` (pure), the service
`app/client_accounts.py`, the pages `app/web/routes/client_accounts.py` (`/client-accounts`),
two checks `permissions.can_record_client_payment` (manager, accountant) and
`can_approve_client_correction` (manager), and `client_links.may_change_client` with its real
rule. Tests: `tests/test_client_ledger.py` (hand-checked examples and random accounts (1 300 seeds)),
`tests/test_client_accounts.py`, `tests/test_client_account_rules.py` (the review's cases),
`tests/test_client_account_pages.py`,
`tests/test_migration_0022.py`, and on Postgres only `tests/test_client_accounts_postgres.py` and
the G2 cases of `tests/test_rls.py`.

- **Tables.** `client_payments` (append-only; `seq` one running number per agency, `number`
  `RG<yymm>-<seq>` from the month of recording, both unique; amount, method without `credit`,
  reference, received by, recorded by, `request_key`), `client_payment_choices` (a sale ticked
  on a payment; only withdrawn once, by whom, why: `undone` or `payment_cancelled`; its foreign
  key names the sale's link `sale_clients`, not the sale, so a payment never locks a sale),
  `client_refunds` and `client_payment_cancellations` (append-only, a reason of 5 characters,
  `needs_approval`), `client_account_decisions` (append-only, the manager's one decision on
  either), `client_counter_answers` (append-only, review 2: a person's answer on a sale whose
  counter history contradicts itself, with the figures it was given on; no number, never a
  payment). `confirmed_moved` on a refund and on the decision approving one: the manager
  confirmed a credit that came from a sale that moved. Triggers refuse UPDATE and DELETE on
  both databases; FORCE RLS, composite keys, `GRANTS` (UPDATE on the choices only).
- **The balance** is never stored. Owed: every counted direct sale at its P.B (the current
  version, active); a sale not on « Crédit » is paid in full that day, so it never takes money;
  money given back from the credit is owed back like a sale. Minus every payment that counts.
  Positive: the client owes. The account of a client is that of its group (merged clients).
  A waiting sale counts on its former client, else its suggested client, else in « Dettes sans
  nom » (with the sales whose link is missing or not yet re-settled).
- **The spread.** Only the ticks are stored. Reading, payments in date order: each pays its
  ticked sales first (oldest first among them), then whatever every payment has left pays the
  oldest unpaid lines; the rest is the credit. So a choice says which sales are paid first,
  never how much; a sale corrected, voided or moved rebalances the account by itself; a credit
  and a debt never stand side by side; every line is P.B = paid at the sale + paid since +
  still owed, and the lines minus the credit are the balance (checked on every computation, a
  mismatch raises). An excess over the ticked sales goes to the oldest others before it becomes
  a credit (choice made here: a credit while sales are unpaid would confuse a reminder).
- **Decision 31 on the account.** A direct sale holding a `CANX` ticket counts nothing (neither
  its P.B nor what was paid at the counter) until its price is corrected, as the reports do; it
  is listed under « Prix à corriger » on the account and counted on « Comptes clients », on
  credit or paid at the counter (the list narrows the rows it reads with a text search for
  `CANX` in the tickets, then decides on each one) (`client_ledger.KEEP_PRICE_WITH_CANCELLED`,
  the one place to change).
- **Money given back** (rules in `client_ledger`, checked when asked and again, on the account
  as it is then, when the manager approves: `client_accounts._check_refund`):
  - **from the credit** (`refundable_credit`): at most the credit left once the other refunds
    waiting are counted, **less what a sale waiting for its price could still take**
    (`AccountTotals.held_for_prices`: the account computed with each such sale counted at its
    P.B, since its corrected price is at most that; review 2, it blocked every credit refund
    before); the message names the sales and the amount held.
    A **paid credit sale that moved** (switched to another payment method, voided, made a
    partner sale: `ClientAccount.moved`, the account computed as if it still were at its last
    « Crédit » version) is shown on the account, on the payment concerned and on the form; while
    its money is in the credit, only the manager gives credit back, ticking a confirmation
    (stored `confirmed_moved`, audited `confirmed_moved_credit`; the same box on « À
    approuver »). What was given back so is taken off what still asks (review 2: it never
    cleared).
  - **at the counter, for one sale** (`counter_room`): counted and waiting together, at most
    what the sale said was received at the counter (the highest P.B it had while direct and not
    on « Crédit », `SaleItem.counter_received`) minus what it still keeps (`SaleItem.keeps`)
    minus what was given back. It keeps its current P.B; **nothing once voided or once every
    ticket is cancelled** (decision 31 « A »: the agency gives the money back; review 2 found
    that main case impossible); while its price waits with a live ticket left, at most its
    current P.B (chosen: one P.B covers every ticket, so the live ones never take more; the
    accountant can give back what the P.B already dropped, and the rest once it is corrected).
    It moves no balance. A **voided** sale stays reachable from the account while something
    could still be given back or was (« Ventes annulées payées au comptoir »: the group's voided
    direct sales paid at the counter, one more query); the refund is recorded on the client it
    belonged to. A sale on « Crédit » gives nothing back unless a person answered that its cash
    was received (then the received cash beyond its P.B and what went back). A sale that
    became a partner sale is no longer the client's: refused (for the owner, below).
- **When a sale's history contradicts itself** (review 2, `client_ledger.counter_doubt`). The
  application does not know what cash crossed the counter, only what the sale said each time;
  it never invents a debt. Two cases, with their amounts: **on « Crédit » now, paid at the
  counter before** (what it said was received, what was given back since), and **paid at the
  counter, P.B raised after cash went back** beyond what it said was received (the excess).
  Until a person answers, the line counts what the sale says now (on « Crédit »: its P.B, none
  of it paid; at the counter: paid), what was given back is no debt, and it is `provisional`
  (left out of reminders); the account lists it under « Ventes payées au comptoir à
  vérifier », « Comptes clients » flags it. The accountant or the manager answers
  (`client_accounts.answer_counter`, a form on the account that posts the figures it showed,
  refused if they changed; audited `client_counter_answered`): **received** (on « Crédit »:
  it counts as paid at the sale, less what was given back, so 1 000 cash, 400 back, now 800
  on credit owes 200; a raised P.B: paid at the counter) or **owed** (on « Crédit »: the P.B is
  owed and what was given back is owed back, a refund line, 1 200; a raised P.B: the excess is
  owed, `Line.counter_excess`). The last answer on a sale holds while the kind, what was
  received, what was given back and the P.B are the ones it was given on; a later answer
  replaces it; another edit brings the doubt back. Properties (`tests/test_client_ledger.py`):
  no line is a plain debt while its sale's history may say it was paid, what went back at the
  counter is owed only on an « owed » answer, given back never exceeds what was received, the
  parts add up.
- **Approvals.** The accountant's refund or cancellation waits on « À approuver » and counts
  once the manager approves it (a rejection needs a reason); the manager's counts at once. The
  accountant may enter one only while an active manager could approve it. A cancellation that
  counts withdraws the payment's ticks. One cancellation pending or counted per payment.
- **`may_change_client`**: no while a live tick is on the sale. Attach and « Remettre à
  vérifier » then answer « Un paiement a été mis sur cette vente (RG…) : … « Retirer ce choix »
  »; the client's page shows « Payée par RG… » instead of the two buttons, with a link to the
  account. Only a sale linked to the client and still owing may be ticked (a waiting sale may
  not: it could move without asking). While a tick freezes a sale, the matching only moves the
  link's version forward and keeps what it was settled for; once nothing freezes it (« Retirer
  ce choix », or its payment's cancellation counting), `client_links.recheck_released` puts a
  sale that changed meanwhile (another name or phone, or no longer direct) back to « look
  again » (version 0) and the next sweep matches it by G1's rules. Meanwhile a ticked sale
  switched to a partner sale stays linked but counts on no account (only direct sales do): its
  tick is ignored, the money goes to the oldest unpaid lines or the credit, and if it was a paid
  credit sale that credit is flagged as moved.
- **Money on a sale that moves.** « Rattacher » (one sale or a group) and « Remettre à vérifier »
  say when payments are already on the sale (`client_accounts.money_on_sales`, a fixed number of
  queries): both accounts change. A line counted only because its sale waits (former or
  suggested client) is `provisional` (`SaleRow`, `SaleItem`, `Line`): marked on the account, and
  the flag a reminder (G3, G4) uses to leave it out.
- **« À approuver »** says before the click why a refund can no longer be approved, when it
  needs the confirmation above, and when approving a cancellation would leave the client owing
  money already given back from its credit (`cancellation_leaves_owing`; also on « Annuler ce
  paiement »).
- **Locks.** Every write takes the clients' advisory lock first (waited for, like G1's pages),
  then re-reads the request key (a double click that waited behind the first returns its row),
  computes the account under the lock and writes. No sale, report day or partner lock is ever
  taken; an agent's save that then tries `link_after_save` does not wait (it is settled by the
  next sweep).
- **Pages.** « Comptes clients » (from « Clients »), the account (`/client-accounts/<id>`,
  from the client's page « Compte et paiements »), « Enregistrer un paiement », « Rembourser »,
  « Annuler ce paiement », « Retirer ce choix », « À approuver », « Dettes sans nom ». P.B only,
  no cost and no profit; searches are POSTs; rate limits `CLIENT_READ_USER` and
  `CLIENT_WRITE_USER`; every form carries a `request_key`. « Comptes clients » reads the whole
  agency in six queries plus the page's clients (only the sales on credit, or given back on,
  can move a balance), whatever the number of clients.
- **For G3 and G5.** `client_ledger.compute_account` takes `openings` (G5's unpaid invoices,
  owed like the oldest sale) and returns every line's price, paid and remaining, and each
  payment's allocations: an invoice can show what is already paid on its sales from them.
  `may_change_client` is where G3 adds « on a live invoice ».
- **For the owner.** Refunds have no number (only payments are `RG`); a cash refund for a sale
  paid at the counter is a record, not a balance (unless the P.B goes back up); a payment in
  excess first pays other unpaid sales; decision 31 leaves a sale holding a cancelled ticket out
  of the balance and holds the credit it could take meanwhile; a sale whose counter history
  contradicts itself waits for a person's answer and is no plain debt meanwhile (it shows what
  the sale says now). Cash received at the counter on a sale later voided, or whose tickets are
  all cancelled, can now be given back. To decide: a sale paid at the counter that later
  **became a partner sale** still cannot get a counter refund recorded (the link is cleared,
  the sale is on no client's account); and whether a sale switched from cash to « Crédit » by
  a mere correction (nothing given back) should need an answer at all (it does now, to be
  safe: it is provisional until answered).

Only Postgres on GitHub can verify: RLS and grants on the six tables, the plpgsql triggers, six
payments recorded at once getting 1 to 6, a double click racing itself, an agent's edit
finishing while a payment holds the lock, and a move that waited for a payment being
refused with its number.
