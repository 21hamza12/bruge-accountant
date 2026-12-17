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
