# Phase H: reports and advice (plan)

Status: **started** (17 Dec 2026, owner: "start phases G and H"). Builds on
[06-partners-and-invoices.md](06-partners-and-invoices.md) §5 and decision 13.

## 1. Who sees what (owner, 17 Dec 2026)

**The reports are for the manager only**: revenue, cost, profit and margin. The accountant keeps what
she sees today, plus what clients and partners owe. Agents see nothing new (decisions 24 and 26).

## 2. The figures

- **Revenue** = Σ P.B; **cost** = Σ Amadeus cost; **profit** = revenue − cost; **margin** = profit /
  revenue, shown as « — » when the revenue is zero. The airline commission (`COMM` of the report) is
  shown **apart** when there is any, then added to the profit (decision 13).
- Source: the current version of every **active** sale, on the day it is filed under. A cancelled,
  voided or set-aside ticket counts for nothing.
- A period that holds a day not closed yet is marked **« provisoire »**.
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
  compared with a whole one, and the page says so.
- **Profit** = P.B − cost + commission; **margin** = that profit / P.B (decision 13). When a
  commission exists, the totals show « P.B − coût », « Commission des compagnies » and « Profit »;
  when there is none, only « Profit ».
- **Commission** = `COMM` of the report line of each ticket sold in the period. Of each report date
  only the newest upload is read; `CANX` and `RFND` lines are ignored; a ticket number keeps one
  line, the newest. The line is looked for from the oldest issue date of the tickets to 31 days after
  the period, since a sale of two tickets can be spread over two reports. A ticket of the report
  without a sale (forgotten, or « Pas une vente ») gives no commission.
  Ticket numbers are compared as the comparison does (`normalise_doc`: 13 digits with the airline
  prefix are the same ticket as 10).
- **A `CANX` ticket inside an active sale** is left out of the tickets and of the cost. A partner
  sale also loses its price (cost + fee, exact). A direct sale keeps its whole P.B, since one price is
  never split, and the page says how many sales to check. The day page and the partner accounts
  still count such a ticket, so they can differ from this page on those sales only.
- **Refunds** (`RFND` lines of the report or of a partner account) are not deducted: the plan says
  nothing about them.
- **By agent:** one line per sign, with the name of its person (« Non attribué » without one).
  **By partner:** one line per partner, under its name of today.
- **« Provisoire »:** a day of the period that somebody wrote to (a sale or a report) and that is not
  closed, or today. A past day with neither is not listed.
- **Speed:** five statements for the report whatever the number of sales, added up in Python with
  `Decimal`, on existing indexes. Measured on SQLite: 1.9 s for a year and the year before
  (29 280 sales, 39 595 report lines). The plans are checked on Postgres in CI.
- **Excel:** six sheets (totals, then one per table), `sales_report_downloaded` in the audit log with
  the two dates only; 60 downloads and 300 page views an hour for each user.
- The application has one (light) theme; the page uses its colour tokens only. Each bar of the
  chart (31 days at most) is also said in words (`aria-label`), and the « Par jour » table holds
  the same amounts.
- **Page:** 18 statements at most per request, whatever the number of sales (a test adds sales and
  partners and counts them again).
