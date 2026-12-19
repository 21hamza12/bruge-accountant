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
| Payment at the sale | a **counter sale** (never on « Crédit » in any of its versions) is paid in full that day | − |
| Payment received later | recorded by the accountant or the manager: date, amount, method, reference | − |
| Opening balance | what the client owed before the application: one total and its date, typed once (decision 32, G6) | + |

- A later payment is spread over the **oldest** unpaid sales first, unless the accountant picks the
  sales it pays. A part payment leaves the rest owed (decision 9). Money paid in excess stays as a
  credit on the account.
- Payments are append-only. A mistake is cancelled by a reversal with a reason, never edited.
- A sale corrected or voided after it was paid changes what is owed; the payment never moves.
- **A credit sale** (on « Crédit » in at least one version, whatever its method now) is owed at
  its current P.B and paid only by recorded payments: its payment method is never taken as
  money. If its method is now not « Crédit », it says it was paid at the counter while nothing
  was recorded: it is flagged « Dite payée au comptoir : enregistrez le paiement reçu » (the
  flag travels with the line, a reminder prints it) and owed like any debt until a payment is
  recorded or the sale is corrected (G2 review 3, 18 Dec 2026: taking a changed method as proof
  of cash let money go back twice; review 4: it is not left out of reminders, since one edit
  by an agent would then hide a debt).
- **Money given back.** From the credit: at most the credit, with the manager's approval for
  the accountant's. For a counter sale, in cash at the counter: at most the highest P.B it had,
  minus what it keeps (its P.B; nothing once voided or once every ticket is cancelled), minus
  everything already given back on it or waiting, on any client. Only the manager may go
  beyond, confirming it, and never beyond the sum of its price rises (its first P.B plus each
  later increase). Nothing goes back at the counter on a credit sale. The person who decides
  sees the sale's price history.
- **Only the price that stood at the end of a day counts** for the limit and the manager's cap
  (review 4): the till is counted on it. A price corrected the same day is a typo and never
  justifies cash (100 000 typed, corrected to 1 000 the same day: nothing goes back); the price
  history marks it « corrigé le même jour : ne compte pas ». A cancellation is not a typo: the
  price of a day is that of its last version still a live sale (active, no cancelled ticket),
  so a version voided or holding a cancelled ticket never lowers what its day received (1 000
  cash, the ticket cancelled at P.B 0 the same day: 1 000 goes back); it only says what the
  sale keeps now. A day with no such version adds nothing. The history marks those versions
  « billet annulé » or « vente annulée » : « ne réduit pas ce que la journée a reçu ».
- **Cash given back beyond what the sale allows is owed** (review 4, one rule, the arithmetic of
  the limit): for each sale, the counted cash given back on it at the counter (on any client)
  minus what the sale allows now is owed by its current client, on the sale's line. A counter
  sale allows what it received (the sum of its price rises) minus what it keeps; a credit sale
  allows nothing, so all of it is owed on top of its P.B. A ticket restored after its cash went
  back, or a sale put on « Crédit » after it, then shows the debt; if the cash was really paid
  again, the accountant records the payment. Within what the sale allows, cash given back moves
  no balance. A refund waiting for the manager is not owed.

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
| **G5** | Prepared reminders and the review points of G4 | – |
| **G6** | Opening balances: one total per client owed before the application (decision 32; replaces the import of the old software's unpaid invoices, which cannot be listed) | the totals, on the first day |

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

## 6. G2 as built (18 Dec 2026, refund rules replaced after review 3)

Migration `0022` (five tables), the arithmetic `app/client_ledger.py` (pure), the service
`app/client_accounts.py`, the pages `app/web/routes/client_accounts.py` (`/client-accounts`),
two checks `permissions.can_record_client_payment` (manager, accountant) and
`can_approve_client_correction` (manager), and `client_links.may_change_client` with its real
rule. Tests: `tests/test_client_ledger.py` (hand-checked examples, random accounts, and random
histories of versions, payments, refunds and approvals), `tests/test_client_accounts.py`,
`tests/test_client_account_rules.py` (the reviews' sequences, among them p1 to p11 of review 3
with their true figures, and the honest cases), `tests/test_client_account_pages.py`,
`tests/test_migration_0022.py`, and on Postgres only `tests/test_client_accounts_postgres.py` and
the G2 cases of `tests/test_rls.py`.

**Why the refund rules were replaced.** Three reviews each found a way to hand cash back twice,
and each fix added machinery (two kinds of « doubt », recorded answers, a shadow account for a
paid credit sale that moved) whose interactions caused the next loss. The root cause: the app
took « the method is not « Crédit » » as proof that cash was received, even on a sale whose
method had changed, and let that assumed cash go back beside the recorded payments. The
machinery is gone (`client_counter_answers`, the doubts, `Line.counter_excess`, a counter refund
turned into a debt, the moved-credit shadow and its confirmation); the two kinds of sale below
replace it. Review 4 (18 Dec 2026) found that cash given back at the counter moved no balance,
so when the sale later stopped justifying it the debt was invisible: one rule now owes the
excess, with the arithmetic of the limit itself (no answer, no doubt, no shadow computation),
and only the price that stood at the end of a day counts for the limit.

- **Tables.** `client_payments` (append-only; `seq` one running number per agency, `number`
  `RG<yymm>-<seq>` from the month of recording, both unique; amount, method without `credit`,
  reference, received by, recorded by, `request_key`), `client_payment_choices` (a sale ticked
  on a payment; only withdrawn once, by whom, why: `undone` or `payment_cancelled`; its foreign
  key names the sale's link `sale_clients`, not the sale, so a payment never locks a sale),
  `client_refunds` and `client_payment_cancellations` (append-only, a reason of 5 characters,
  `needs_approval`; a refund's `beyond_limit`: the manager went beyond the counter limit,
  only on a refund at the counter), `client_account_decisions` (append-only, the manager's one
  decision on either). Triggers refuse UPDATE and DELETE on both databases; FORCE RLS,
  composite keys, `GRANTS` (UPDATE on the choices only).
- **Two kinds of sale**, from all its direct versions (`SaleItem.history`; a version while it
  was a partner sale is not the client's money and does not count):
  - **a counter sale**, never on « Crédit »: paid in full at the sale, owes nothing, takes no
    payment;
  - **a credit sale**, on « Crédit » in at least one version: owed at its current P.B, paid
    only by recorded payments, its method never counts as money. On « Crédit » now: a plain
    debt, even if an earlier version said cash (cash typed by mistake, then corrected). Not on
    « Crédit » now (`SaleItem.said_paid`): flagged « Dite payée au comptoir : enregistrez le
    paiement reçu » (`Line.said_paid`; the reminders show it beside the line on the page only,
    §9), counted
    in the balance and **not** `provisional` (review 4: an agent's one edit of the method must
    not take a debt out of the reminders); settled by recording an ordinary payment or by the
    agent correcting the sale; « Comptes clients » counts these sales per client. No answer, no
    special button.
- **The balance** is never stored. Owed: every counted direct sale at its P.B (the current
  version, active), plus the cash given back at the counter on it beyond what it allows
  (`Line.counter_owed`, below); a counter sale's P.B is paid that day; money given back from
  the credit is owed back like a sale. Minus every payment that counts. Positive: the client owes. The account of
  a client is that of its group (merged clients). A waiting sale counts on its former client,
  else its suggested client, else in « Dettes sans nom » (the credit sales with no client).
- **The spread.** Only the ticks are stored. Reading, payments in date order: each pays its
  ticked sales first (oldest first among them), then whatever every payment has left pays the
  oldest unpaid lines; the rest is the credit. So a choice says which sales are paid first,
  never how much; a sale corrected, voided or moved rebalances the account by itself; a credit
  and a debt never stand side by side; every line is P.B + its counter debt = paid at the sale
  + paid since + still owed, and the lines minus the credit are the balance (checked on every computation, a
  mismatch raises). An excess over the ticked sales goes to the oldest others before it becomes
  a credit (choice made here: a credit while sales are unpaid would confuse a reminder).
- **Decision 31 on the account.** A direct sale holding a `CANX` ticket counts nothing (neither
  its P.B nor what was paid at the counter) until its price is corrected, as the reports do; it
  is listed under « Prix à corriger » on the account and counted on « Comptes clients » (the
  list narrows the rows it reads with a text search for `CANX` in the tickets, then decides on
  each one) (`client_ledger.KEEP_PRICE_WITH_CANCELLED`, the one place to change).
- **Money given back** (`client_ledger`, checked when asked and again, on the account as it is
  then, when the manager approves: `client_accounts._check_refund`):
  - **from the credit** (`refundable_credit`): at most the credit left once the other refunds
    waiting are counted, **less what a credit sale waiting for its price could still take**
    (`AccountTotals.held_for_prices`, `SaleItem.could_take`: the smaller of the credit and,
    for a credit sale, its P.B plus the cash given back on it at the counter, since a corrected
    price is at most that; for a counter sale, the counter debt its correction could open,
    `given - (rises - P.B)`, usually nothing). The message names the sales and the amount
    held.
  - **at the counter, for a counter sale** (`counter_room`), counted and waiting together on
    every client (the refund form shows that same per-sale figure, also on the account a sale
    moved to): at most its highest P.B, minus what it keeps (`SaleItem.keeps`: its current
    P.B, also while its price waits with a live ticket left; nothing once voided or once every
    ticket is cancelled, decision 31 « A »), minus what was given back. Within that it moves no
    balance.
    **The manager alone** may go beyond, ticking « Je confirme rendre plus que la limite » and
    giving the reason, up to the sum of its price rises (`SaleItem.rises`: first P.B plus each
    later increase) minus what it keeps and what was given back: the rare honest case of a
    price that went down, up (the client paid again) and down again. Stored `beyond_limit`,
    audited. An approval never goes beyond: the manager rejects the accountant's request and
    enters his own. A **voided** counter sale stays reachable from the account while something
    could still be given back or was (« Ventes annulées payées au comptoir »); the refund is
    recorded on the client it belonged to.
  - **never at the counter on a credit sale**, whatever its method now: its money is only ever
    the recorded payments, so it can only come back from the credit.
  - **The till: the last version of each day still a live sale** (`client_ledger.standing`,
    `SaleItem.till`, `SaleItem.live`, `Version.counts`). The limit, the cap, the counter debt
    and the credit held for a price waiting read the sale's direct versions reduced to the last
    one of each day (the UTC day the version was saved, as the app computes days elsewhere)
    that is neither voided nor holding a cancelled ticket (`Version.gone`): a price changed
    again the same day never reached the till, and a cancellation never lowers what its day
    received; the current version is in the till only if it is live, and a day whose versions
    are all cancellations adds nothing (a sale never live received nothing). A partner version
    is not a cancellation: it still ends its day as a correction does (as before). A waiting
    counter sale holds credit as if corrected at its P.B the same day as the last price of its
    till (`SaleItem.could_take`). Whether a sale is a credit sale still reads every version.
    The price history on the refund form and « À approuver » keeps every version and marks
    « corrigé le même jour : ne compte pas » those that do not count, are not a cancellation,
    and say something else than the one that stood that day (`Version.corrected`); a
    cancellation is marked « vente annulée » or « billet annulé » : « ne réduit pas ce que la
    journée a reçu ».
  - **Cash given back beyond what the sale allows now is owed** (`SaleItem.counter_owed`,
    `Line.counter_owed`, in the line's « Reste dû »): `max(0, given - allowed)`, `given` the
    counted cash given back at the counter on the sale on any client (`SaleRow.counter_given`,
    read per sale across the agency: one more query for one account, none for the list),
    `allowed` the sum of its price rises minus what it keeps for a counter sale, nothing for a
    credit sale. The line shows « Rendu au comptoir : …, dont … dû ». Nothing while the sale
    does not count (its price waits, or voided); a refund waiting for the manager is not owed.
    The review's sequences, with their figures in `tests/test_client_account_rules.py` (q1 to
    q7, p10): cash 1 000, its ticket cancelled, 1 000 back, the ticket restored: owes 1 000;
    two tickets cancelled, 1 000 back, one restored at 500: owes 500; cash 1 000 beside a credit
    sale of 300, lowered to 600, 400 back, « Crédit » then cash again, 1 000 recorded: owes the
    300, no credit; p10 (400 back, then « Crédit » at 650, 1 000 paid): owes 50.
  - The refund form and « À approuver » show **each sale's price history** (date, P.B, method
    of every version), so a price typed then corrected is visible to whoever decides.
- **A credit sale that is voided or becomes a partner sale** is on no account any more: its
  payments fall into the client's credit, real credit that may be given back (with approval).
  This is right: the client paid that money for a sale it no longer owes (voided), or that a
  partner now owes (partner). If the sale is put back later, it is owed again and the account
  shows the debt; nothing is lost. A **credit sale whose method changes** stays owed, so its
  payments never turn into credit.
- **A counter sale that becomes a partner sale** is no longer the client's (the link is
  cleared, the sale is on no client's account): no cash is given back on it here, and a request
  waiting since before is refused at approval. Its money is a matter between the agency and the
  partner, whose account now carries the sale; if the switch was a mistake, putting the sale
  back as direct brings it back on the client's account with its history.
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
  tick is ignored and the money goes to the oldest unpaid lines or the credit.
- **Money on a sale that moves.** « Rattacher » (one sale or a group) and « Remettre à vérifier »
  say when payments are already on the sale (`client_accounts.money_on_sales`, a fixed number of
  queries): both accounts change. A line counted only because its sale waits (former or
  suggested client) is `provisional` (`SaleRow`, `SaleItem`, `Line`): marked on the account, and
  the flag a reminder (G3, G4) uses to leave it out.
- **« À approuver »** says before the click why a refund can no longer be approved, shows the
  sale's price history for a refund at the counter, and says when approving a cancellation
  would leave the client owing money already given back from its credit
  (`cancellation_leaves_owing`; also on « Annuler ce paiement »).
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
  agency in six queries plus the page's clients (only the sales ever on credit, given back
  on, or holding a cancelled ticket can move a balance, and their versions), whatever the
  number of clients.
- **For G3 and G6.** `client_ledger.compute_account` takes `openings` (G6's opening balances,
  owed like the oldest debt) and returns every line's price, paid and remaining, and each
  payment's allocations: an invoice can show what is already paid on its sales from them.
  `may_change_client` is where G3 adds « on a live invoice ».
- **What the rules guarantee** (`tests/test_client_ledger.py`, over random histories with
  versions sometimes corrected the same day): the moment money leaves from the credit, all of
  it was the client's (no refund line left unpaid); everything given back never exceeds the
  payments recorded plus what the counter sales lost in price (rises minus what they keep);
  after any history, cash given back at the counter on a sale never exceeds what it allows
  without the excess being owed; a credit sale is never paid by its method; only a sale
  waiting for a person is provisional; the parts add up; no debt beside a credit.
- **For the owner.** Refunds have no number (only payments are `RG`); a cash refund at the
  counter is a record, not a balance; a payment in excess first pays other unpaid sales;
  decision 31 leaves a sale holding a cancelled ticket out of the balance and holds the credit
  it could take meanwhile. **Still trusted to the person who decides:** a counter sale's
  highest P.B that stood at the end of a day is taken as cash received; a price typed too high
  and left overnight (10 000 instead of 1 000, corrected the next day) still lets 9 000 go back
  once, and a price raised on a later day is taken as cash paid again: the form and « À
  approuver » show every price so it is seen. Cash given back at the counter before a sale was
  switched to « Crédit » is now owed on its line, shown « rendu au comptoir » (decided in review
  4). The day is the UTC day (Mauritania is UTC+0). To decide: whether a counter refund above
  the current P.B by more than a set amount should always need the manager. The database
  checks a rejection's note and that a refund beyond the limit never waits for approval; that
  the manager deciding is not the author of the item is checked by the service only (a CHECK
  cannot read the other table; a trigger or a copied author column would be needed).

Only Postgres on GitHub can verify: RLS and grants on the five tables, the plpgsql triggers, six
payments recorded at once getting 1 to 6, a double click racing itself, an agent's edit
finishing while a payment holds the lock, and a move that waited for a payment being
refused with its number.

## 7. G3 as built (18 Dec 2026)

Migration `0023` (six tables), the arithmetic `client_ledger.invoice_figures` (pure), the service
`app/client_invoices.py`, the pages `app/web/routes/client_invoices.py` (`/client-invoices`).
No new permission: `can_record_client_payment` (manager, accountant) issues and asks,
`can_approve_client_correction` (manager) approves. Tests: `tests/test_client_invoice_figures.py`
(hand-checked figures and random accounts), `tests/test_client_invoices.py`,
`tests/test_client_invoice_pages.py`, `tests/test_migration_0023.py`, and on Postgres only
`tests/test_client_invoices_postgres.py` and the G3 cases of `tests/test_rls.py`.

**First, four display points from the review of G2** (no arithmetic changed):
- a price that stood at the end of a day and was followed the same day by a version voided or
  holding a cancelled ticket with another, non-zero P.B is marked « prix corrigé avec
  l'annulation » (`Version.cancel_price`); without the manager's « beyond the limit »
  confirmation, the cash given back on that sale stays within that later P.B in all
  (`SaleItem.cancel_price`, `counter_room`);
- « prix remonté après un remboursement : vérifiez que la différence a été encaissée » on a
  line whose price rose on a day after cash went back at the counter
  (`SaleRow.rose_after_refund`), counted on « Comptes clients » (such a client is listed even
  with a settled account). The sale edit that lowers `counter_owed` is **not audited**: the
  accounts are computed when read, never in the agent's save, so it is not cheap there; the
  sale's version keeps who, when and why;
- « rendu quand la vente était sur un autre client » with a link to that client
  (`SaleRow.given_elsewhere`);
- the guide: a price lowered the day of the sale goes back from the till that day, never later.

**The rules.**
- **An invoice moves no balance.** Nothing of an invoice or a credit note is an input of
  `compute_account`; the debt comes from the sale (§3). Cancelling one can never change what a
  client owes (tested: the balance before, after the invoice and after its credit note).
- **What may be invoiced** (`client_invoices.candidates`, checked again under the lock): a sale
  of the client's account (its group), **linked** to it (a waiting or provisional line could
  move), a **credit sale** that still owes something, whose price counts (no cancelled ticket
  waiting for its price, decision 31), not on another live invoice. Refused, with the reason on
  « Créer une facture »: **said paid** (`said_paid`: the sale itself says the money was received;
  a document seen outside the agency must not ask for it: record the payment or have the sale
  put back on « Crédit »); a **counter debt** (`counter_owed`: cash given back beyond what the
  sale allows is not a ticket's price, and printing it as one would be wrong; it stays on the
  account and, in G4, on a reminder); a counter sale (paid at the counter). A paid sale is not
  offered.
- **Figures**: `invoice_figures` reads the very lines of the account at issue: per sale its P.B,
  what was paid on it (at the sale and by payments since) and what remains; the total, paid
  and remaining are their sums (`paid + remaining = total`, also a CHECK). Property tests over
  random accounts: the invoice adds up and equals the account's lines.
- **Lines**: one per ticket, from the very version the account read; a sale's one price on its
  first ticket, 0 on the others (decision 21), paid and remaining on the first; the version
  invoiced is kept (`sale_version`).
- **Frozen**: `client_invoices` keeps the client's name, phone and code and the agency's details
  (`agency_block`, « Coordonnées de l'agence » as they were) as printed; nothing is ever
  updated (triggers). The invoice page shows « Aujourd'hui, selon le compte du client » apart.
- **Numbers**: `FA<yymm>-<seq>` and `AV<yymm>-<seq>`, one sequence per agency and kind, `max+1`
  under `lock_clients` in the transaction that writes the row (as `RG`), unique per agency;
  the month of issue. Due 15 days after the invoice date (decision 6, `INVOICE_DUE_DAYS`).
- **One live invoice per sale**: `client_invoice_sales` holds the sales (released once, when the
  credit note counts), with a partial unique index on the live rows: the database refuses a
  second live invoice even if the lock were bypassed. `may_change_client` says no while a sale
  is held; attach and « Remettre à vérifier » then answer « Cette vente est sur la facture FA… :
  … « Annuler par un avoir » … »; the client's page shows « Sur une facture » with a link.
- **Credit note**: « Annuler par un avoir », a reason (printed on it). The accountant's request
  waits on « À approuver » (beside the G2 items, counted in « À approuver (n) »), the manager's
  counts at once; a rejection needs a reason; nobody decides their own. When it counts: the
  credit note (its own copy of the client and of the agency's details, the invoice's total),
  the sales released and re-checked as after a tick (`recheck_released`). One per invoice; one
  request pending at a time.
- **A sale changed after it was invoiced** (`client_invoices.differences`): voided, turned
  partner, a cancelled ticket, P.B, tickets or passengers, day, no longer on this client's
  account, said paid since, **another client typed on it** (« client changé sur la vente »:
  `SaleRow.client_changed`, the name key and phone the link was settled on against those of the
  sale's current version, by `client_links.settled_for`, the comparison `recheck_released`
  uses; read from the columns the account loads already, no query more). The invoice keeps its
  lines and is flagged « ne correspond plus aux ventes » with what differs, on the invoice, the
  client's account and « Factures » (only for a live invoice).
- **An invoice to cancel** (`InvoiceView.to_cancel`, status « À annuler par un avoir », amber,
  never « Payée »): a live invoice holding a sale that no longer counts on the client's account
  today (voided, turned partner, waiting for its price after a cancelled ticket, or off the
  account), **or** whose sales ask today for less than it printed: paid today plus remaining
  today below its total (printed 5 000, P.B lowered to 3 000: the document asks for 5 000,
  whether nothing, 1 000 or 3 000 is paid; G4 review: a part-paid or unpaid invoice was missed
  before). A normal invoice keeps `paid + remaining == total` however much is paid, and a
  price raised or a counter debt only adds: never caught (tested). The same
  status for both, the simplest: one flag, computed in `_views` from the account already read
  (no query more), so « Factures » ranks it with the unpaid (before the paid ones) on every
  page. A price raised then paid stays « Payée » with « ne correspond plus aux ventes ». A
  pending cancellation keeps « Annulation en attente du gérant » (`to_cancel` stays True).

**Pages.** « Factures » (from « Comptes clients »; unpaid first by due date, then paid, then
cancelled; status « Impayée », « Payée en partie », « Payée », « Annulation en attente du
gérant », « Annulée », plus « Échue » and « ne correspond plus aux ventes »; search POST by FA or
AV number, or the client's name, code or phone; pages of 50), the invoice, « Créer une facture »
(from the account), « Annuler par un avoir », the decision on « À approuver », and the two
printable pages. P.B only; agents get the 403 page.

**Printable page.** `client_invoices/print.html`: a whole document with `app.css` only, no
script, nothing inline (strict CSP). A4 `@page` with margins and « Page n / N » in the bottom
margin box, the table head repeated on each page, rows never split. French; every name
(client, passengers, address) has `dir="auto"` and `unicode-bidi: plaintext`; the Arabic agency
name is `lang="ar" dir="rtl"`; fonts fall back to Segoe UI, Tahoma, Noto Sans or Naskh Arabic
and Arial for Arabic letters (Geist has none). Header from the agency's details, client block,
lines, total, paid at issue, remaining, due date, « Pour payer » (bank and account, Bankily,
Masrvi, Sedad, and the invoice number to quote). A cancelled invoice prints « Facture annulée
par l'avoir AV… ». A credit note prints the same way, with the invoice it cancels and the reason.

**Locks.** As G2: every write waits for `lock_clients` first, re-reads the request key, reads
the account under it and writes; no sale, report day or partner lock is ever taken; the new
rows point at `sale_clients`, so an agent saving a sale never waits. A sale saved while an
invoice is being created is invoiced at the version read and flagged next time.

**Queries.** « Factures » reads the agency in a fixed number of queries (its invoices with their
client's root, the sales they hold, credit notes, pending requests, the accounts as « Comptes
clients » does, then the page's lines and its sales now); the account page adds a fixed number.
Indexes: `ix_client_invoices_agency_client`, the live-sale partial unique index, the unique
`(agency_id, invoice_id, …)` keys. **Audit**: `client_invoice_issued`,
`client_credit_note_requested`, `client_credit_note_decided`, `client_credit_note_issued`
(ids, numbers, amounts, dates only).

**For G4 and G5.** `InvoiceView.paid_today`, `remaining_today` and `overdue()` are the state of
each live invoice from the account; « Factures impayées », « Situation de client », alerts and
reminders read them (and `Line.said_paid` and `provisional`). **`InvoiceView.to_cancel`**: the
invoice asks for what its sales no longer owe (above); a reminder must leave it out, or show it
apart as « À annuler par un avoir », until its credit note. Its `remaining_today` counts only
the sales that still count (a price lowered and only partly paid is covered since G4). G6's opening balances are
`openings` of `compute_account`: never invoiced here (`invoice_figures` takes sale lines only).

**For the owner to decide.** Whether a said-paid sale should rather be invoiceable with a
warning; whether a credit sale carrying a counter debt should be invoiced at its P.B with the
counter debt left on the account; whether the reason of a credit note should be printed (it is
now, and the form says so); whether an invoice should also be offered for sales already paid
(a receipt); whether a payment recorded « for an invoice » should tick its sales by itself.

Only Postgres on GitHub can verify: RLS and grants on the six tables, the plpgsql triggers, two
people invoicing the same sale, six invoices numbered at once, a double click racing itself, an
agent's edit finishing while an invoice holds the lock, and a move waiting for an invoice then
refused with its number. Not checked by any test: how the page prints in a real browser (A4,
the page numbers in the margin box need a recent Chromium; Firefox may leave them out), and
the Arabic glyphs, which depend on the fonts of the computer.

## 8. G4 as built (18 Dec 2026)

No migration, no new table, no new permission: everything is read from G2's and G3's tables
with `can_record_client_payment` (manager, accountant). Code: the statement arithmetic
`app/client_situation.py` (pure), the two documents `app/client_reports.py`, their Excel
`app/export_client_reports.py`, the home page counts `app/client_alerts.py`, the chat lookups
`app/chat/client_tools.py`, the pages `app/web/routes/client_reports.py` (`/client-reports`).
Tests: `tests/test_client_situation.py` (hand-checked statements and 60 random histories),
`tests/test_client_reports.py`, `tests/test_client_report_pages.py`,
`tests/test_client_chat_tools.py`, `tests/test_client_review_g4.py` (part 1).

**First, three carry-overs from the reviews.**
- The account shows « client changé sur la vente (un autre nom ou téléphone) : elle reste sur ce
  compte tant que le paiement coché ou la facture compte » on a sale kept by a live tick or a
  live invoice whose current name or phone is not the one its link was settled for
  (`SaleRow.client_changed`, computed in the route from what the page reads already). Display
  only.
- `InvoiceView.to_cancel` also when `paid_today + remaining_today < total` (G3 as built, above).
- « Créer une facture » warns when a ticket of a sale is already printed on another **live**
  invoice of the agency (a voided sale entered again as a new sale): « Le billet … est déjà sur
  la facture FA…, pour une autre vente », a pill on the sale, and a visible box « Je confirme
  facturer ce billet de nouveau ». `create_invoice(confirm_duplicates=...)` checks it again
  under the lock and refuses without it (409, the page says why); the audit event then carries
  `duplicate_sale_ids`. A cancelled invoice does not warn. One query
  (`client_invoices.printed_tickets`, on `client_invoice_lines.doc_number`).

**« Factures impayées »** (`client_reports.unpaid_invoices`, `/client-reports/unpaid`, `/print`,
`.xlsx`). The live invoices that still ask for money today, grouped by client (name order),
the oldest due first: number, date, due date, total, paid today, remaining today, days overdue;
a subtotal per client and the total. What is owed is the account's figure today, line by line
(`Line.remaining` of each sale the invoice holds), never the printed total; a sale's line that
is `provisional` (counted there only while it waits for a person) is left out of the paid and
the remaining; a `said_paid` sale prints « Dite payée au comptoir : enregistrez le paiement
reçu » on its invoice's row. An invoice `to_cancel`, **or whose credit note waits for the
manager** (choice made here: it is about to be cancelled, a reminder must not ask for it), is
shown apart under « À annuler par un avoir », with its status, out of every total. Reads the
agency with `client_invoices.agency_invoices(live_only=True)` (the invoices without a credit
note with their client's root, then only the accounts of their clients' groups, as each account
page reads its own, credit notes, requests, holds) and one query for the clients: a fixed number
of queries. The clients and their groups are selected in SQL (`client_invoices.live_owners`,
`client_accounts._sale_ids` for the counter refunds of their sales), never through a list of
ids, which would grow with the agency's history (Postgres refuses more than 65 535 bound values
in a statement; tested: the home page sends the same bound values with 1 or 7 clients
invoiced, and the narrowed load gives the same accounts as the agency-wide one and as each
account page, merged clients and counter refunds included). A row whose remaining today is
more than the invoice printed as remaining (`UnpaidRow.owes_more`: a price raised since, a
payment it had counted cancelled, or an older credit sale linked to the client since that took
a payment first) says « reste plus élevé que sur la facture » on the page, the print and the
Excel file; the totals keep today's figure. Such a row also says « prix modifié » only when the
invoice's own comparison with its sales (`InvoiceView.differences`) says a P.B changed
(`UnpaidRow.price_changed`): the documents read the lines and sales of those invoices alone
(three queries when there is one, none otherwise; « four » until G5); the home page and the chat show no flag and
skip it (`unpaid_invoices(details=False)`). A row whose provisional lines were left out says
how many.

**« Situation de client »** (`client_reports.client_situation`,
`/client-reports/clients/<id>/situation?du=…&au=…`, `/print`, `.xlsx`). One client's group
(merged clients included) over a period, by default from the first line of the account to
today; a period ending after today or ending before it starts is refused with a French message
(400). Lines in date order with the running balance:
- a sale: its P.B (debit); a counter sale also « Payé au comptoir le jour de la vente » (credit);
- cash given back at the counter beyond what the sale allows: on the day of each counted counter
  refund (on any client), the part of the counter debt it opens (debit); within what the sale
  allows, no line (it moves no balance);
- money given back from the credit (debit), on the day it counted: the manager's approval when
  it needed one, else the day it was entered (UTC), never before its typed day
  (`client_accounts.counted_day`; `client_situation.RefundEntry`, from
  `client_accounts.Refund.counted_on`): a refund with no approval typed in the past, as a
  payment cancelled with no approval, never changes a period already printed; the account
  (`compute_account`) and its page still count it on its typed day. Cash given back at the
  counter is dated the same way (`SaleRow.counter_refunds`);
- a payment (credit) and, when its cancellation counted, « Annulation du paiement » (debit) on
  the day it counted (the manager's decision, or the manager's own cancellation);
- on one day: sales, then what was paid at the counter, the counter debt, the payments, the
  money given back from the credit, the cancellations (a payment before a refund of the same
  day: the running balance never shows a debt the client did not have);
- a sale holding a cancelled ticket is no line until its price is corrected (the page says how
  many); a provisional or said-paid line carries its mention.
**Agreement with the account.** The balance at a date `D` is `compute_account` over the account
**as it is today**, cut at the end of `D` (`client_situation.as_of`: the sales of a day up to
`D`, the counter refunds that counted by `D`, the payments up to `D` counted unless their
cancellation counted by `D`, the refunds that counted by `D`); since the account's balance is a
sum whatever the spread, every line moves it by its own amount. Money given back and
cancellations count on the day they counted, so a statement of a closed period printed before
a manager's approval, or before money given back was entered with a past date, and one printed
after it agree. **What is not frozen**: the sales are read
as they are today, so a price corrected, a sale cancelled or moved to another client later
changes the periods before it; the statement agrees with today's account at every date, not
with what an earlier print showed. The page, the A4 page and the Excel file say so
(`client_reports.RECOMPUTED_NOTE`). `situation` checks the opening (the day before the period) and the closing against
`compute_account` and raises on a mismatch. Tested by hand, over 60 random histories at every
date, and through the services on a history with two clients merged, payments on several days,
a refund from the credit, a payment cancelled later and a period starting mid-history (opening
12 000, closing 1 500 = the account page's balance). The client's live invoices follow, with
today's remaining and status (the Excel file has a « Statut » column). Pages show the P.B only.
**Limits.** A period ending before 2020-01-01 (the floor is applied before the
« ends before it starts » check) is the French 400; at most `client_reports.MAX_LINES` (2 000)
lines: a period asked with more is the French 400 « choisissez une période plus courte »;
without a start, the default period starts late enough to hold them (`SituationPage.narrowed`,
the page says so; on the single-day edge where one day holds more, that day alone is shown).
The print and Excel links of a narrowed default page carry no start (`au=` only), so they
narrow the same way and give the same statement (tested with the cap lowered: never a 400).
**What the client receives.** On the A4 page and the Excel file a provisional sale (waiting for
a person to confirm its client: it may be someone else's) keeps its line and amount but shows
« vente à vérifier » instead of its tickets and passengers (`statement_lines(for_client=True)`);
the screen keeps the details, marked « provisoire ».

**Printable pages** follow G3's: a whole document with `app.css` only, no script, nothing
inline, A4 with the page numbers, the table head repeated, every name `dir="auto"`, the Arabic
agency name `lang="ar" dir="rtl"`. Three classes were added to the stylesheet (`.doc-apart`, its
heading, and the client's heading row). **Excel**: one sheet each, amounts as numbers, dates as
dates, every typed text (client and passenger names, payment references, the agency's name)
through `clean_text` and `neutralise` in a string cell; file names hold dates and the client's
code only. A download is audited: `client_report_downloaded` (which document, the client's id,
the dates).

**Alerts** (`client_alerts.client_alerts`, on the home page of the manager and the accountant,
`_client_alerts.html`): the number of invoices overdue, due within 3 days (decision 7), to cancel
by a credit note, and of refunds, payment cancellations and credit notes waiting for the manager,
with the remaining of the overdue ones. Counts only, no name; shown only when one is not zero.
Only the accounts of the clients with a live invoice are read (never the agency's whole client
accounts, tested). One query when the agency has no live invoice (plus one for the three
waiting counts, in one statement); a fixed number otherwise (tested: the home page sends the
same number of statements with 1 or 5 invoices). A `ValueError` or `ClientAccountError` from an
account, or a `DBAPIError` (a statement the database refused), leaves the home page without
client alerts, logged by the error's type and the agency's id only; after a `DBAPIError` the
tenant binding is put back and the failed transaction rolled back (as
`repository._abandon`), so the rest of the page reads again with the agency applied.

**Chat** (`app/chat/client_tools.py`, registered in `tools.TOOLS` before « help »):
`client_balance` (« solde du client … »), `client_unpaid_invoices` (« factures impayées »,
« factures en retard »: `late` keeps the overdue ones) and `client_statement` (« situation de … »,
optional `start` and `end`). Manager and accountant only (an agent gets « pas disponible pour
votre rôle », a handler called directly checks again); P.B figures only. A client is named by
text (`client`, at most 80 characters) matched in Python against the agency's clients' names and
codes, a merged client standing for the one kept (two queries; the text never reaches a query);
no match or several are said so, the candidates listed (at most 20). Lists are bounded to 20
rows, the rest is a link. « impayés » alone still asks about partners. **What a model receives**
(the existing allowlist, `ai_prompt._TOOL_FIELDS`; nothing else of a reply leaves):
- `client_balance`: `found`, `matches`, `balance`, `credit`, `oldest_unpaid`, `days_old`,
  `invoices_unpaid`, `invoices_overdue`, `said_paid`, `to_correct`;
- `client_unpaid_invoices`: `count`, `overdue`, `to_cancel`, `remaining`, and per invoice
  `remaining`, `due`, `days_late`;
- `client_statement`: `found`, `matches`, `start`, `end`, `opening`, `debits`, `credits`,
  `closing`, `lines`, `invoices`.
Counts, ISO dates and two-decimal amounts only: never a name, a phone, a client code, an
invoice number, a typed reference, nor a client or invoice id (nothing in the code needs them:
a model names a client by text, and no tool takes an id; review of 18 Dec). Tested with a client
whose name is an instruction. A `ClientAccountError` from the services is the tool's normal
refusal in all three tools. **The context sent to a model** (`store.recent_user_texts`) leaves
out every earlier message the rules answered by themselves (« solde du client … », « aide »…):
the table keeps no outcome, so the router's pure matching (`router.parse_message`) is run again
on each stored text (`store.answered_by_rules`); no column, no migration. One query, of at most
`store.HISTORY` rows.

**For the owner to decide.** Whether an invoice whose credit note waits should stay in
« Factures impayées » (it is apart now); whether the home page should also count invoices not
yet due; whether « Situation de client » should leave out the counter sales (paid the same day,
they add two lines that cancel out; the old document listed every purchase); whether a
provisional sale should be on a statement the client receives at all (its line and amount are,
the balance must agree with the account; since the review of 18 Dec its tickets and passengers
are not: « vente à vérifier »); the prepared reminders of the
G4 slice (decision 8: the app prepares the message, a person sends it) are **not built**: the
brief of this slice did not ask for them; « Factures impayées » without its « à annuler » part
is what they would be built on. (Built in G5, §9.)

Only Postgres on GitHub can verify: the new queries under FORCE RLS (each also filters on the
agency explicitly), in particular `printed_tickets` and the three counts of `waiting_count` in
one statement. Not checked by any test: how the printable pages print in a real browser, and the
Arabic glyphs, which depend on the fonts of the computer.

## 9. G5 as built (18 Dec 2026)

This slice is the prepared reminders G4 left out and the points the review of G4 deferred. The
debt from before the application is not in it: it is G6 (§10, opening balances). No
migration, no new table, no new permission (`can_record_client_payment`: manager, accountant).

**Prepared reminders** (decision 8; `app/client_reminders.py`, `/client-reports/clients/<id>/reminder`
and `/reminder/print`, templates `client_reports/reminder.html`, `reminder_print.html` and
`reminder_table` in `_parts.html`). The application **sends nothing**: no e-mail, no SMS, no
call; the page has no form. « Préparer une relance » on the client's account and beside each
client of « Factures impayées ». For one client (its group), `prepare_reminder` reads the account
and its invoices as the account page does (`get_account`, `invoices_of`) and keeps the rows of
« Factures impayées » (`client_reports.row_today`, `is_apart`): what is asked is today's
remaining on each invoice, never the printed total (tested equal to the client's group of
`unpaid_invoices`); an invoice to cancel, or whose credit note waits, is left out (listed apart on
the page, never in the text or the letter); the line of a provisional sale is skipped entirely
(not its amount, not its tickets; the page says how many); a said-paid sale keeps its line with
« Dite payée au comptoir : enregistrez le paiement reçu » next to it **on the page only** (it
speaks to the accountant: never in the text nor on the letter the client gets), and the page
warns « vérifiez avec l'agent avant d'envoyer ». Each line: number, date,
due date, days late, remaining; the overdue first (the most late first), then by due date; the
total. The page also says the account's balance and, when larger, what it owes outside these
invoices (sales not invoiced, a counter debt, invoices left out), which the reminder does not
ask, whatever the state (with nothing to remind too). A client with nothing to remind gets
« Rien à relancer pour ce client » on the page and on the A4 page, no letter and no text:
« aucune facture impayée aujourd'hui » when it has none, and, when its unpaid invoices are only
left out (to cancel, credit note waiting), that they are not reminded, with a pointer to the list
« Pas dans la relance ». **The text to copy** (`Reminder.text`, pure, French):
subject, greeting, the lines, the total, « Pour payer » from the agency's details when filled
in, « Si vous avez déjà réglé… », the agency's name and phones and the client's code; in a
read-only `textarea` (escaped by Jinja; tested with a name that closes the textarea). The client's
and the agency's names are wrapped in Unicode isolates (FSI … PDI) so an Arabic name keeps its
direction inside a French sentence once pasted; every control or format character (Unicode Cc,
Cf) is first taken out of each name, whatever was stored, so a stray PDI cannot close the
isolate early nor an override (U+202E) reorder the message (tested with both forced into the
database: one FSI … PDI pair per name, no U+202E). **The letter** follows G3's printable pages:
`app.css` only, no script, nothing inline, A4, the agency block, the client block with
`dir="auto"`, the table, the total, « Pour payer ». One class added to the stylesheet
(`.reminder-text`). Agents get the 403 page, another agency's client a 404, a merged client a
303 to the one kept; a fixed number of statements (tested with 1 and 4 invoices). Tests:
`tests/test_client_reminders.py`, `tests/test_client_reminder_pages.py`.

**The review points of G4** (`tests/test_client_review_g5.py`).
- **The home page read the live owners 40 to 60 times a view.** `client_invoices.live_owners`
  (a selection of the clients with a live invoice, itself built on the credit notes) was
  embedded in every statement of the accounts (about 45 reads of the credit notes per view).
  Now the roots come with the invoices (the first statement already selects each invoice's
  client root) and are passed on as **one bound value** with `app/sql_ids.among`: on Postgres
  `column = ANY(CAST(:ids AS BIGINT[]))` (an array parameter), on SQLite `column IN (SELECT
  value FROM json_each(:ids))`. Never `.in_(list)`: one value whatever the number of clients
  (tested with 5 000 ids: two bound values in the statement; that check ran on SQLite only,
  the Postgres array form is left to CI). `live_owners` is gone. Tested:
  the home page sends the same number of statements with 1 or 7 clients invoiced and 4 more
  without an invoice, and reads the credit notes twice (the selection of the live invoices,
  then the credit notes themselves), not once per statement.
- **Three queries, not four**: the comparison of the invoices asking more than printed
  (`client_reports._compared`) reads their lines and their sales (two); a sale gone needs the
  fourth query of `_sales_now`, and such an invoice is to cancel, so never compared. Docstrings
  and §8 corrected.
- **The guide** says that a statement containing the day a refund with a past date and no
  approval was entered can reprint differently later that day; only a period ending before the
  day of entry never changes.
- **« À annuler par un avoir » wins over « Échue »**: `InvoiceView.overdue` is False for an
  invoice to cancel or whose credit note waits (choice made here for the second: « Annulation en
  attente du gérant » must not be chased either), and `row_today` gives it no days late (the
  Excel « Retard » column of the part apart).
- **A counter debt hid a lowered price.** `to_cancel` compared what the lines ask today
  (`paid + remaining`) with the printed total; a line's counter debt is in what it asks, so an
  invoice printed at 10 000, paid 10 000, whose P.B was lowered to 6 000 while 4 000 of counter
  cash was owed on the sale, asked 6 000 + 4 000 = 10 000 and said « Payée ». It now compares the
  sales' **prices** today with the printed total (the counter debt is not a ticket's price, G3);
  with no counter debt the two are the same, so nothing else moves. Tested on hand-built
  account lines: **through the services this case cannot be reached today** (an invoice refuses
  a sale carrying a counter debt, and cash can never be given back at the counter on a credit
  sale, nor approved once it became one); the fix keeps the rule true if that ever changes.

**For the owner to decide.** Whether a reminder should also ask for what
is owed outside the invoices (credit sales never invoiced, a counter debt), which it only shows
to the accountant now; whether the agency wants its own wording for the text (greeting, closing).

Only Postgres on GitHub can verify: `sql_ids.among` with psycopg (the array parameter and its
`BIGINT[]` cast) under FORCE RLS, the home page and « Factures impayées » on Postgres, and the
reminder pages' queries. Not checked by any test: how the letter prints in a real browser, and
how the pasted text shows in the messaging application the accountant uses.

## 10. Opening balances: the design (decision 32, 18 Dec 2026)

The import of the old software's unpaid invoices planned for the switch-over is **replaced**: the
agency has no usable list of them. For each client who still owed money before the application
started, the accountant types **one amount and one date** (« doit 45 000 au 1er janvier »), with
an optional note. No invoice number, no ticket.

- **Who.** The accountant or the manager enter it; the accountant's counts only once the
  manager approves it (« en attente du gérant », counted for nothing until then); the manager's
  counts at once, as a credit note does. A refusal says why. Agents see none of it.
- **Rules.** At most one live (pending or counted) per client, its group included; `as_of`
  never in the future nor before 2020-01-01; a merged client is refused with the code of the
  client kept. A mistake is cancelled by the manager with a reason (a second row), never
  edited; then another may be entered.
- **Money.** A counted opening balance is a debt line of the account dated `as_of`
  (`OpeningItem`). It **starts to count** when the manager enters it, or when the manager
  approves the accountant's (`Opening.counts_from`): a payment recorded before that moment
  (`client_payments.created_at`, never the `paid_on` typed) keeps the spread it had, so a sale
  or an invoice shown paid stays paid and is never reminded again, and only what it still has
  left once every other line is paid pays the opening balance (oldest first): a credit never
  stands beside it. Payments recorded after go to the oldest debt first, so to it first. No
  cost, no profit, never in « Bilan des ventes » nor in revenue: it is not a sale.

## 11. G6 as built (18 Dec 2026)

**Data** (migration 0024, three append-only tables, FORCE RLS, `tenant_read` and
`tenant_insert` only, no UPDATE or DELETE policy or grant, a trigger refusing UPDATE and DELETE
on both databases, composite `(agency_id, …)` foreign keys): `client_opening_balances` (client,
`as_of` ≥ 2020-01-01, amount > 0 `NUMERIC(14,2)`, note cleaned and at most 200 characters,
`needs_approval`, author, `request_key`, created at; indexes `ix_client_opening_balances_agency_client`
and the partial unique `ix_client_opening_balances_request_key`), `client_opening_balance_decisions`
(one per opening balance: approve, or reject with a note of 5 characters at least; decider and
time) and `client_opening_balance_cancellations` (one per opening balance: reason, the manager,
time). **No status column changes**: the state (pending, counted, refused, cancelled) is read
from the other two tables, as for the refunds of G2. For the same reason the one-live-per-client
rule cannot be a partial unique index (the state is not in the row); `app/client_openings.py`
checks it under `client_links.lock_clients`, after re-reading the request key.

**Services** (`app/client_openings.py`): `enter_opening`, `decide_opening`, `cancel_opening`
(the manager only; a pending one is refused, not cancelled), `waiting_openings` (« À
approuver »), `opening_debts` (« Factures impayées »). Money is parsed by `money.parse_amount`
(« 45 000 », « 1 500,50 »). Audit: `client_opening_balance_entered`, `…_decided`, `…_cancelled`
(ids, amounts, dates; never the note or a reason). The account (`client_accounts._load`) reads
the opening balances of the group in one more query (`Opening`, its decision and cancellation);
every computation of an account passes them (`_compute` takes them, required), so « Comptes
clients », the account page, the invoices' state today, « Factures impayées », the alerts, the
reminders and the chat tools `client_balance` and `client_statement` include them. **Merges**:
like a payment, an opening balance stays on the client it was entered on and counts on the client
kept; two clients that each had one both count after a merge (the one-per-client rule only
stops a new entry, so no money is dropped).

**Where it shows.** The account page: a section « Solde d'ouverture » (the list with its state,
the note, who typed it, the reason of a refusal or a cancellation; the form while no live one
exists; « Approuver » / « Refuser » for a manager who did not type it; « Annuler ce solde
d'ouverture » with a reason for the manager); « Ventes » no longer counts it (a line « Solde
d'ouverture » shows it); a payment's spread names it. « À approuver » lists those waiting, and
the home page's « En attente du gérant » counts them (`client_alerts.waiting_count`: one query
of four counts). « Situation de client » (screen, A4, Excel): « Solde d'ouverture au <date> » on
its day, the first line of that day; a period starting after it carries it in « Solde au début »
(never twice); a cancellation is « Annulation du solde d'ouverture … » on the day it was made, so
a period printed before it does not change. The note is on the screen only, never on the A4
page or the Excel file. **Since the fix round (19 Dec) the line is dated on the day it
started to count** (`Opening.counted_on`: the manager's entry or approval, never before
`as_of`; `OpeningEntry.day`, as `RefundEntry.day` for a refund), labelled « Solde d'ouverture au
<as_of> »: a period printed before the approval reads the same afterwards. The age of the debt
(oldest unpaid, « Factures impayées ») stays `as_of`. « Factures impayées » (screen, A4, Excel): a part « Soldes d'ouverture (hors factures) »:
the client, the date, the amount typed and what remains today; out of the invoices' totals.
The reminder (G5): its invoice list and text do not change; « outside these invoices » includes
it and the page says « Dont le solde d'ouverture : … ».

**Tests**: `tests/test_migration_0024.py` (up and down, the models' shape, the Postgres SQL and
its names, every check, append-only through `_refused`), `tests/test_client_openings.py` (roles,
approval, refusal, cancellation, one live per client, dates, a double submit, a merge, another
agency, the oldest-first spread, the statement, the reminder, the unpaid list, « Comptes
clients », the chat, the home count), `tests/test_client_opening_pages.py` (the pages, a hostile
note escaped, CSRF, a double submit, 403 for an agent, 404 for another agency's client or
opening balance and for another client's), and `tests/test_rls.py` (insert for another agency
refused, grants, the exact policies).

**The fix round (19 Dec).** (1) An opening balance never takes a payment recorded before it
started to count (`client_ledger`: `OpeningItem.counts_from`, the entry's `created_at` when the
manager typed it, else the approval's `created_at`; `PaymentItem.recorded_at`, the payment's
`created_at`; a payment recorded at the same instant or before is served it last). Such a
payment spreads over the other lines as before (one cursor per set of opening balances a payment
serves last). Payments recorded after, even with a past `paid_on`, pay it first; ticked sales
are still paid first. An account with no opening balance computes exactly as before:
`tests/test_client_opening_spread.py` keeps the G5 spread as a reference and compares it on
600 random accounts.

**The second fix round (19 Dec): no money idle beside a debt.** The first fix left what such a
payment had left as a credit beside the opening balance, for ever: a client who paid the net
was shown « compte soldé » with an opening balance still owed and an oldest unpaid; a second
payment typed later with an earlier date, or a later payment ticking a sale whose price rose,
took a sale from the first payment, whose money then sat as a credit barred from the opening
balance (« Soldes d'ouverture » overstated). **The rule now**: after the oldest-first pass,
whatever money a payment still has left pays the opening balances, oldest first, including
the ones it was recorded before. The moment a payment was recorded only decides who is served
first (the sales keep the payments they had, so an invoice shown « Payée » stays paid); it
never leaves money idle beside a debt. So a credit and a debt never stand side by side again,
with no exception, and `compute_account` checks it (a credit beside any line still owed raises:
a bug). Removed as redundant: `refundable_credit` no longer subtracts what the opening balances
still owe (with no credit beside a debt it was always 0 once a credit exists); the opening
balances **waiting** for the manager still hold the credit back (`pending_openings`), as the
waiting refunds. Evidence: the reviewer's fuzzer on 3 000 random accounts with one or two
opening balances (0 credit beside an owed opening balance; the same 3 000 identical, line by
line and allocation by allocation, to the reviewer's reference fix), and
`tests/test_client_opening_spread.py`: the cases B1–B4 through the services (balance, what the
opening balance still owes, the credit, « Soldes d'ouverture », the credit that may be given
back, the chat's `client_balance` never « soldé » with an oldest unpaid), and 1 000 random
accounts with one or two opening balances (each payment's money used once, no line paid beyond
what it owes, the balance is the old one plus the opening balances, never a credit while a line
is owed, the order of the rows changes nothing; an opening balance entered after every payment
never lowers what a sale was paid). Also: the moment stamped on a payment, an opening balance,
its decision and its cancellation is read once `client_links.lock_clients` is held (the
services take the route's `clock`; a fixed `now` still stamps everything, for the tests), so an
approval waiting behind a payment never carries an earlier time than it. « Nouveau client »:
the phones compared are those of the client's group, so a name and a phone of a client merged
into another return the client kept (no « Fusionnez » refusal); a phone typed for an existing
client that has none is not saved and the page says so (`Created.phone_dropped`,
`?fait=existe_tel`).

**Migration 0024 was edited before release** (the unique request-key index, first fix round):
a database that ran an earlier copy of this branch's 0024 must be rebuilt from scratch (or
downgraded below 0024 with that earlier copy, then upgraded again). None is known: the branch
was never deployed.

**For the owner to decide.** (1) Answered in the second fix round: a payment recorded before
an opening balance counted keeps paying the sales, and its leftover pays the opening balance.
(2) Answered in the fix round: the statement dates it on the day it started to
count. Also in the fix round: `refundable_credit` subtracts the opening balances waiting for the manager
(`ClientAccount.pending_openings`), as the refunds waiting; the entry form warns about counted
sales dated on or before `as_of` (`client_openings.SalesBefore`, their count and total) and
saves only with the confirmation tick; the request key is its author's (lookup and the unique
index `ix_client_opening_balances_request_key` on agency, author, key, migration 0024 edited in
place, not released); an approval's note may be short or empty (the decisions' checks:
`note_length` is « not blank », `reject_has_note` asks 5 characters of a refusal).

(3) Answered in the fix round: « Nouveau client » on « Clients » (`clients.create_client`, the
accountant or the manager; the name cleaned as a sale's, so a later sale with that name links to
it; an active client with the same name, and the same phone or none, is shown instead of a
second one; CSRF, the clients' write limit, a request key of its author, audit
`client_created` with the id only; no migration: `clients.request_key` exists since G1).

Only Postgres on GitHub can verify: RLS and grants on the three tables, the plpgsql trigger,
the UPDATE and DELETE refusals as the app role, two people entering an opening balance for the
same client at once (the advisory lock), and the account and home-page queries with the extra
read.
