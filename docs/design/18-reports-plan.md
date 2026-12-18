# Phase H: reports and advice (plan)

Status: **started** (17 Dec 2026, owner: "start phases G and H"). Builds on
[06-partners-and-invoices.md](06-partners-and-invoices.md) §5 and decision 13.

## 1. Who sees what (owner, 17 Dec 2026)

**The reports are for the manager only**: revenue, cost, profit and margin. The accountant keeps what
she sees today, plus what clients and partners owe. Agents see nothing new (decisions 24 and 26).

## 2. The figures

- **Revenue** = Σ P.B; **cost** = Σ Amadeus cost; **profit** = revenue − cost; **margin** = profit /
  revenue before refunds, shown as « — » when that is zero. The airline commission (`COMM` of the report) is
  shown **apart** when there is any, then added to the profit (decision 13).
- Source: the current version of every **active** sale, on the day it is filed under. A cancelled,
  voided or set-aside ticket counts for nothing.
- **A direct sale holding a cancelled ticket** (decision 31) is left out of every figure and listed
  apart, « Ventes à corriger », until the agent enters the right price (or voids it, when every
  ticket is cancelled): its one P.B covers every ticket, and the agency gives the client the money
  back. Once the cancelled ticket is removed it counts again; if its P.B was not lowered enough it
  is listed under « Prix à vérifier après un billet retiré », which informs and does not block.
- **Refunds** (decision 30): an `RFND` line of the report lowers the revenue **and** the cost by its
  Amadeus amount (what the airline gives back, not what the client got), so the profit does not
  move, and the margin is taken on the P.B before refunds. Shown on its own line
  « Remboursements », with its count and amount. A refund typed as a sale follows the same rule.
- A period that holds a day not closed yet is marked **« provisoire »**; so is the period before.
- **By airline:** a sale has one price for all its tickets. If they are all of one airline the sale
  counts there; otherwise it goes on a line « Plusieurs compagnies ». No price is split by guesswork.
- `Decimal` only, and every breakdown adds up exactly to the total of the period.

## 3. Slices

| Slice | Content |
|---|---|
| **H1** | « Rapports de ventes »: day, week, month or chosen dates; totals compared with the period before; by day, agent, airline, partner and direct; Excel download |
| **H2** | What is owed, by age (0–15, 16–30, 31–60, over 60 days): partners now, clients after G2. Money received by method and by day |
| **H3** | The morning summary on the home page: yesterday's figures, late payments, days not closed, flags waiting |
| **H4** | Weekly advice by the AI: the model receives **totals only**, never a client's, passenger's or partner's name; it never sets a price (decision 14); labelled as advice; inside the agency's AI budget |

## 4. H1 as built

The page is called **« Bilan des ventes »** (`/sales-report`), because the menu already has
« Rapports » for the Amadeus files. Manager only (`permissions.can_see_sales_report`): everybody else
gets a 403 and no link. On a phone it is reached from the home page, the bottom bar being full.
Figures: `app/sales_report.py`; Excel: `app/export_sales_report.py`; no migration.

- **Periods:** today; this week (Monday to Sunday); this month and last month (calendar months);
  chosen dates (366 days at most, none in the future). Compared with the same number of days just
  before; a whole calendar month with the calendar month before. A period that is not over is
  compared with a whole one, and the page says so. The download link carries the dates the page
  shows, so a file fetched after midnight holds the same days.
- **Profit** = P.B − cost + commission; **margin** = that profit / P.B before refunds (decision 13;
  a refund leaves the profit as it is, so it leaves the margin too, and the page says so). When a
  commission exists, the totals show « P.B − coût », « Commission des compagnies » and « Profit »;
  when there is none, only « Profit ».
- **Commission** = `COMM` of the report line of each ticket sold in the period. Of each report date
  only the newest upload is read; `CANX` and `RFND` lines are ignored; a ticket number keeps one
  line: the latest report date, then the latest upload. The reports read run from 31 days before the period before to 31 days after the
  period; a ticket issued earlier is looked for in the reports of its issue date and the day after
  only, so an old or mistyped issue date never widens the read. A ticket of the report without a
  sale (forgotten, or « Pas une vente ») gives no commission, and neither does a refund entered as
  a sale. Ticket numbers are compared as the comparison does (`normalise_doc`: 13 digits with the
  airline prefix are the same ticket as 10).
- **A `CANX` ticket inside an active sale** is left out of the tickets and of the cost. A partner
  sale also loses its price (cost + fee, exact; all of them cancelled, it is worth nothing and is
  not listed). A **direct** sale is left out of every figure (decision 31) and listed under « Ventes
  à corriger », for this period and the one before, with a link to the sale, its P.B and what to
  do: enter the right price, or void the sale when every ticket is cancelled. It counts again once
  corrected: the sale's edit form, the cancelled ticket removed and the P.B fixed (tested). The rule
  is in one place (`direct_sale_with_cancelled_ticket` and `KEEP_DIRECT_PRICE_WITH_CANCELLED`).
- **« Prix à vérifier après un billet retiré »** (both periods, page and Excel): a direct sale that
  lost a ticket and earns clearly more since, read from the sale's versions (one statement). The
  ticket counts as lost whether the agent marked it cancelled first or not. `base` is the version
  just before the first lost ticket was cancelled or removed (the first version, when the sale was
  entered with it cancelled). Listed when the profit of the sale now (P.B − every ticket's cost) is
  above its profit at `base` by more than 10 % of the cost removed by the last step; whether the
  P.B went down does not matter (lowering it by 1 hides nothing). Shown: old and new P.B, that cost,
  and the difference of profit (« Peut ajouter au profit »). A reissue that costs about the same is
  not listed. It informs and never blocks. Not seen: a sale voided and entered again as a new one
  (the void and its reason stay in the history).
- **Refunds** (decision 30): every `RFND` line, counted on the date of the report that lists it, once
  per ticket: its line of the latest report date, then of the latest upload, decides, so the result
  never depends on the period asked. The refund lines read run to 92 days after the period
  (`REFUND_LOOKAHEAD`): a ticket listed again later than that would count in both periods. An
  Amadeus report lists a refund once, so this is not expected; an open-ended read would need a
  partial index on the `RFND` lines (a migration, not written). When the deciding line has no
  usable amount (empty or zero), the refund counts nothing and the page says how many there are.
  Counted whether the ticket was sold in the application, set aside as « Pas une vente » or sold
  before it.
  Revenue and cost both lose its Amadeus amount; « Remboursements » (count) and « Montant remboursé
  (Amadeus) » are shown in the totals, and a « Remboursé (Amadeus) » column in every table. Its line
  of each breakdown: the day of the report, the sign and the airline of the report line, and the
  side of the active sale that holds the ticket (that partner, or direct), else « Vente d'origine
  inconnue »; a line without an airline goes on « Compagnie non indiquée ». A refund typed as a
  sale (TRNC `RFND`) follows the same rule: its TOTAL DOC comes off revenue and cost, its P.B is not
  used (a partner sale loses that ticket's cost and fee), and the report line of that ticket is
  not counted again.
- **Dates:** a named period given with dates goes through the limits of a chosen date (its first
  day, and its last when it is over), checked before any date arithmetic; « mois dernier » is last
  month only. No date gives a 500 (tested with `0001-01-01` and `9999-12-31`).
- **When refunds exceed the sales**, the revenue of a day or of the period can be negative: its
  chart bar is the smallest one, its amount said in words; « Évolution » is « — » when the period
  before is not above zero.
- **By agent:** one line per sign, with the name of its person (« Non attribué » without one).
  **By partner:** one line per partner, under its name of today (« Partenaire inconnu » if it
  cannot be read).
- **« Provisoire »:** a day of the period that somebody wrote to (a sale or a report) and that is not
  closed, or today. A past day with neither is not listed. The page also says when the period before
  is provisional, and which days.
- **Speed:** eight statements at most for the report (sales, their earlier versions, commission
  lines, refund lines, the sales holding the refunded tickets, days, signs, partners) whatever the number of sales, added up
  in Python with `Decimal`, on existing indexes. The page sends 18 statements at most, a number a
  test checks does not grow with the sales. The query plans are checked on Postgres in CI.
- **Proof that it adds up:** a property-style test over 45 random sales per seed (partners, several
  tickets and airlines, cancelled tickets, edited, moved, voided), reports uploaded twice, tickets in
  no sale, and refunds of sold, voided and unknown tickets: every breakdown equals the totals, and
  the totals equal a plain model of the sales.
- **Excel:** the same tables (the « Ventes à corriger » and « Prix à vérifier » sheets when there
  is any),
  `sales_report_downloaded` in the audit log with the two dates only; 60 downloads and 300 page
  views an hour for each user.
- The application has one (light) theme; the page uses its colour tokens only. Each bar of the
  chart (31 days at most) is also said in words (`aria-label`), and the « Par jour » table holds
  the same amounts.

## 5. H3 as built

« Résumé du matin », at the top of the home page (`app/morning_summary.py`,
`app/web/templates/_morning_summary.html`; the home route passes it the partner and client alerts
it already read). No migration, no CSS.

- **Yesterday** = the calendar day before the application clock's day (UTC, Nouakchott time); a
  Monday gives the Sunday. Compared with the day before it.
- **Manager:** `sales_report.build_report(..., totals_only=True)` over yesterday alone, shown with
  H1's own `compare_rows` (sales, tickets, refunds when any, P.B, cost, commission when any,
  profit, margin) and H1's « provisoire » rule (`Report.provisional` / `previous_provisional`).
  `totals_only` counts the same totals but does not read the earlier versions (« Prix à vérifier »),
  the owners of the signs or the partners' names, which only the page's lists and breakdowns use.
  Nothing is recomputed; a test compares the table cell by cell with the « Bilan des ventes »
  page of that day (a plain day, a day with a refund, a day with a commission). Yesterday's
  « ventes à corriger » (out of the figures) are said apart and linked to that page's list
  (`#to-correct-title`): a day whose only sale is to correct is not « Aucune vente hier. »; so are
  the refunds without an amount. « Prix à vérifier » is not said here (the page has it). Link:
  that page for that day.
- **Accountant:** sales count and « P.B total » of the two days, as the list of days gives them to
  her (the sales not voided, their P.B summed; `can_see_totals`): no cost is summed, and no
  profit or margin is computed or shown (decisions 24, 26, 29; tested with distinctive amounts,
  and with the cost function made to fail). « Provisoire » by the same rule as H1 for a past day:
  it has a report day and it is not closed. Link: the day page, which opens even when yesterday
  has no report day (tested).
- **Agents:** no block (`permissions.can_see_totals` is false): they keep their own home page.
- **Late payments** (both): clients from `client_alerts` (overdue count and what they still ask),
  partners from `partner_alerts` (the partner ledger's « en retard » rule: count, and the sum of the
  oldest period still owed of each late partner, labelled so). Not shown when those alerts failed.
- **Days not closed** (report days before today not closed: count and oldest, linked to its close
  page) and **flags waiting** (open or answered, linked to « Écarts »): one statement of counts.
- **Cost:** a fixed number of statements whatever the data (tested). The block adds at most 6
  statements for the manager (the report's totals, 5 at most, and the counts), 2 for the
  accountant, none for an agent; the alerts are not read twice. The manager's home page has its
  own ceiling in `tests/test_query_counts.py`, as has the accountant's; the other pages keep 12.
- **Failure:** a `DBAPIError`, `ValueError` or `ReportError` leaves the page without the block, as
  for the client alerts: binding restored, rolled back, logged by type and agency id only (tested
  on SQLite; Postgres raises `ProgrammingError` for the same case, accepted).
