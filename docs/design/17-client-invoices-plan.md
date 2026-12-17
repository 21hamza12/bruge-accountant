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
