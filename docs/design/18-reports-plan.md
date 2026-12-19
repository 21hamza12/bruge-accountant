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

## 5. H2 as built

Two pages for the **manager and the accountant** (`permissions.can_see_totals`: amounts owed and
received are not profit), linked from the menu beside « Bilan des ventes »; agents get the 403
page and no link. No migration. Figures: `app/owed_by_age.py`, `app/money_received.py`; Excel:
`app/export_money_reports.py` (the cell helpers of `export_sales_report`, so every typed text is
cleaned, neutralised and a string cell); routes: `app/web/routes/money_reports.py`; templates
`money_reports/owed.html` and `received.html`. Neither page, nor its Excel, holds a cost, a
profit or a margin (tested).

- **« Ce qu'on nous doit, par ancienneté »** (`/owed-by-age?au=AAAA-MM-JJ`, today by default,
  not in the future, not before 2020-01-01: `client_accounts.parse_day`). Bands 0–15, 16–30,
  31–60 and over 60 days, counted from the day of each debt to `au`.
  - **Clients.** Nothing is recomputed: the whole agency is read as « Comptes clients » reads
    it (`client_accounts._load`), each account cut at `au` as « Situation de client » cuts it
    (`client_situation.as_of`), and `compute_account` spreads the payments. Each open line
    (`Line.remaining`: a sale, a counter debt, money given back from the credit and owed again)
    is aged from its own day, so a client's bands add up exactly to its balance (checked; a
    mismatch raises). The counter-debt part of a sale's line (cash given back beyond what the
    sale allows) is aged from the day each refund opened it, as « Situation de client » dates
    it (`client_situation._sale_moves`), not from the sale's day; what payments left of the line
    is its newest part (sale 90 days ago, 500 given back beyond today: 0–15). A merged client counts on the client kept; a provisional line counts, as
    on the account page; a sale holding a cancelled ticket counts nothing (decision 31); an
    invoice or a credit note moves nothing. **A client in credit** is not in the bands: it is
    listed apart, « Clients en crédit ». « Dettes sans nom » is one row (credit sales without a
    client, at their P.B, as « Comptes clients » totals them).
  - **Partners.** The account of every partner of the agency (`partner_book._load`, the
    snapshots deferred). The ledger allocates nothing, so **first in, first out**, as
    `oldest_unpaid` does: the balance at the end of `au` (the opening line when dated on or
    before `au`, every sale, counted line and payment dated on or before it) is the newest
    debts, the oldest of them cut to what remains; a line waiting for a decision counts for
    nothing. **Only recent snapshots are read**: anything dated 61 days or more before `au` is
    « Plus de 60 jours » whatever its day, so one query (`_recent_snapshots`) reads the
    snapshots of the closed periods ending after `au` − 61 days; the closed periods before them
    count through the `closing_balance` stored on the last of them (it holds the opening and
    everything before). The period rows store no list of debts, only totals, but none is needed:
    what the recent debts do not cover is all over 60 days, so the bands stay **exact** (tested
    against the full computation on a history longer than 61 days, with one old and one recent
    closed period, at several days). Only the `oldest` day used to order the rows is then the
    first day of the account rather than the exact day of the oldest open debt. When `au` is
    today the partner's bands (or its negative balance) must equal the account's balance, else
    `ValueError` as on the client side (tested). A **negative balance** (the agency owes the
    partner) is listed apart, « Ce que l'agence doit aux partenaires », never netted into the
    bands. An **inactive partner** stays listed (money owed is owed), marked « inactif » on the
    page and in the Excel.
- **« Encaissements »** (`/money-received`, the period picker of H1, a named period not over is
  read up to today). Sources, every place money received is recorded:
  - client payments (`client_payments`) on their `paid_on`; a payment whose cancellation counts
    is left out and counted apart;
  - **counter sales**: a direct sale never on « Crédit » in any version (`_ever_on_credit`),
    under its method now. **Rule (second review): the page follows the client ledger.** How
    much a sale received, over its whole history whatever the period asked, is read from the
    ledger's own `SaleItem` (`SaleRow.item`, the reading every account uses; `client_ledger.py`
    is unchanged): `counter_total = keeps + min(counter_given, allowed)`, `allowed = rises −
    keeps`. On which day (`receipts`): the till (`Version.counts`, the price standing at the end
    of a day, checked equal to `SaleItem.till`), the first price on the day the sale is filed
    under, then each price rise on the day it was saved, oldest first, until the total is spent;
    a rise the total does not reach receives nothing. **The identity, per sale** (tested):
    `received − given back at the counter = keeps − max(0, counter_given − allowed)`; the last
    term is the ledger's counter debt (`SaleItem.counter_owed`, on « Créances ») whenever the
    ledger counts the sale. So cash given back beyond what the ledger allows is given back here
    and owed there: this page's net plus that debt is what the sale keeps. Cases (all tested
    through the services): 1 000 → 800 → 1 000, nothing given back: 1 000 received; with 200
    given back before the raise (S1) or by the manager beyond the limit after it (S2): 1 000
    then 200 on the day of the raise, 200 given back, net 1 000, ledger 0; 1 000 → 800, nothing
    given back yet: 800 (the 200 may still go back, `counter_room`); 800 with 200 given back,
    then corrected to 1 000 the same day: 1 000 received, 200 given back, net 800, and the
    ledger owes 200. A credit sale, even « dite payée au comptoir », is paid only by its
    recorded payments. A sale of the period now holding a cancelled ticket is flagged apart so
    its price gets corrected; while it waits it receives at most what its till shows (the
    ledger counts it only once corrected: the identity is not checked for it);
  - **voided counter sales** (and one whose every ticket is cancelled: it keeps nothing): by
    the same rule they count `min(counter_given, rises)`, oldest receipts first, so « received
    1 000, gave back 1 000 » shows both. What the till received day by day beyond that is left
    out of the totals and listed apart, « Ventes annulées sans remboursement » (the number of
    sales and the amount dated in the period), on the page and in the Excel (tested: 1 000 all
    given back, 3 000 with 1 200 given back, 500 with nothing: 2 200 received, 2 200 given back,
    2 sales and 2 300 apart; 1 000 → 800 → 1 000 voided, 1 200 given back by the manager (M2b):
    1 200 received, 1 200 given back, net 0, nothing apart);
  - **tests of the rule**: twelve scripted histories through the services, one agency each
    (lower, raise, a correction the same day, refunds within and beyond the limit, a ticket
    cancelled then restored, a void, in various orders), assert the identity above, the
    ledger's debt and balance, the amount apart, and that every cut of the days in two adds up
    to the whole (also for S1, S2, M2b and the voided cases). Per method, per day and the grand
    total agree. Nothing is negative except a counter sale later put on « Crédit » (it leaves
    the page, the cash given back on it stays) and, were cash ever given back on a voided sale
    beyond its price rises, that sale (on no account, so owed nowhere);
  - partner payments (`partner_payments`) on their `paid_on`. **Rule (M3)**: a partner payment
    typed wrongly is corrected by an `AJUSTEMENT` line, which is not money: the payment stays in
    the totals. The period's approved `AJUSTEMENT` lines (`entry_date` in the period, a decision
    `approve`; waiting or rejected ones are not shown) are listed apart by sign, « Ajustements
    partenaires à vérifier » (en plus / en moins, count and amount), never netted into the
    totals, on the page and in the Excel; the page note says so.
  Money **given back** to clients (`client_refunds` that count, at the counter or from the
  credit, on their `refunded_on`) has its own column, then the net; a refund waiting for the
  manager is not counted and is said apart. Not money: invoices, a partner's `RFND` or
  `AJUSTEMENT` line, a sale on « Crédit ». The figures are read as the sales stand today: a
  counter sale later changed to « Crédit » leaves its original day (the page note says so).
  Per method, per day and the grand total add up exactly (tested). Seven queries.
- **Known limits (LOW, deferred).** On « Ce qu'on nous doit, par ancienneté », the band of a
  counter debt on a merged client that payments paid is taken as part of the sale's day; on
  the partner side, after the M4 carry, `oldest` is used only to order the rows (the first day
  of the account, not the exact day of the oldest open debt).
- **Speed.** A fixed number of statements whatever the number of clients and partners (a test
  adds clients, sales and partners and compares, after a warm-up read). Ids are never bound as
  growing lists: the client names are read for every active client of the agency in one query;
  the partner reads bind the agency's partner ids, as « Comptes partenaires » does.
- **Excel**: one sheet per table (« Résumé », « Clients », « Partenaires »; « Résumé », « Par
  mode de paiement », « Par jour »), `money_report_downloaded` in the audit log with the report's
  name and dates only; `MONEY_REPORT_READ_USER` (300 an hour) and `MONEY_REPORT_EXPORT_USER`
  (60 an hour) for each user. A bad date is the app's 400 page (tested with `0001-01-01`,
  `9999-12-31`, words).
- **Owner questions.** Should a voided counter sale with no refund count as money received (it
  is now left out of the totals and listed apart)? Should the accountant see « Encaissements » at
  all: its counter column is the P.B of the counter sales by day (no cost, no profit), which the
  accountant does not otherwise see as a daily cash figure.
- **Not done / to decide.** The partner age starts on the day of each sale or line, not on the
  due date of its half-month (15 days after the period); the owner may prefer « en retard » by
  due date. A past `au` is recomputed from the sales as they are today (the note of G4). The
  opening balances of clients (being built apart) are not in the client bands yet: see the
  report of the H2 branch for how they enter (`compute_account(openings=...)`).
## 6. H3 as built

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

## 7. H4 as built

**« Conseil de la semaine »** (`/weekly-advice`), reached from « Bilan des ventes ». Manager only
(`weekly_advice.may_see`: `can_see_sales_report` and `can_see_profit`): everybody else gets the 403
page, a `permission_denied` audit event and no link. Code: `app/weekly_advice.py` (payload, prompt,
answer, storage), `app/web/routes/weekly_advice.py`, `app/web/templates/weekly_advice/show.html`;
migration **0025** (`weekly_advice`; numbered after the 0024 of the client opening balances, written
at the same time on another branch: its `down_revision` is `0023` until both are merged).

- **The week:** the last complete Monday-to-Sunday week before today (the application's date, as
  « Bilan des ventes »), and the week before it. Both are read with `sales_report.build_report`
  (the same figures as H1, decisions 13, 30 and 31), so the model sees what the manager sees.
- **What is sent, by whitelist** (`AdvicePayload`, typed dataclasses built from named fields;
  nothing is removed from a richer object). One JSON object:
  - `semaine` and `semaine_precedente`, each: `debut`, `fin` (ISO dates), `provisoire` (a day not
    closed, as H1), `jours_non_clotures` (ISO dates), `ventes_a_corriger` (count, decision 31),
    `totaux`, `par_jour` (the seven days, Monday first: `jour` = `lundi` … `dimanche`, `date`,
    `totaux`), `par_compagnie` (`compagnie` = the numeric ticket prefix when the application's
    fixed airline table `app.airlines.AIRLINES` knows it, with `nom_compagnie` = its name in that
    table, e.g. `147` and « Royal Air Maroc »; else a fixed label without a name:
    `plusieurs_compagnies`, `compagnie_non_indiquee` (a refund without airline, or a code the
    table does not know), `autres_compagnies` beyond the 12 largest; `totaux`), `ventes_directes`,
    `partenaires` (every partner in one total, no name and no id), `origine_inconnue` (refunds of
    tickets in no sale).
  - `totaux` everywhere: `ventes`, `billets`, `chiffre_affaires`, `cout`, `commission`, `profit`,
    `marge_pourcent` (one decimal, or null), `remboursements` (count), `montant_rembourse`;
    amounts rounded to the unit.
  - `evolution`: `chiffre_affaires_pourcent`, `profit_pourcent`, `ventes_pourcent`,
    `cout_pourcent` (null when the week before is not above zero).
  - In a week with a single sale the totals are that sale's figures (its amounts, its day, its
    airline), sent without any name, ticket number or PNR.
  - Never: a client, passenger, agent or partner name, a sign, a ticket number, a PNR, an id, any
    free text of the database. A test fills an agency with distinctive names, ticket numbers and
    PNR and checks none reaches the request, and that every string sent is a date, a weekday, a
    fixed label, or an airline code or name of `app.airlines`.
- **The call:** the chat's client and model (`AI_CHAT_MODEL`, Haiku 5.5 by default; no fallback
  model), `max_tokens` 1 024 (`chat_client.MAX_OUTPUT_TOKENS`), effort low, **no tool** (the real
  client then sends neither `tools` nor `tool_choice`). French system prompt: 3 to 5 short lines,
  only the figures received, never a price or a fare, say « provisoire » when a week is, name the
  airlines by `nom_compagnie` and write the fixed labels in plain French (« plusieurs
  compagnies »).
- **Budget:** through `app.ai.calls.Caller` with the chat's purpose (`ai_usage.purpose = 'chat'`,
  so no CHECK change), estimate and share (`AI_CHAT_BUDGET_SHARE`, 80 %); the agency's AI switch
  is checked first. Over budget (a `refused_budget` row), AI off, no client, an error, a timeout
  (counted at the estimate), a refused, cut or empty answer: the page says so plainly and nothing
  is stored. The log line `weekly advice not stored` holds the kind and the agency id only.
- **The answer is untrusted:** NFC, no `Cc`/`Cf` character, no Markdown marker, angle bracket,
  brace or URL, no bullet, an underscore turned into a space; at most 8 lines of 400 characters and 2 000 in all; stored as plain
  lines and shown escaped, one paragraph a line. It is **kept only** when, each line read after
  NFKC (« ¹⁵ » is 15), every number it states is one of the payload's (a date's day, month or
  year, an airline code of the payload and counts up to 7 aside, never as a percentage: « % »,
  « pour cent », « pourcent(s) » and « point(s) » after a number all mean one), no French number
  word (un … vingt, the tens, cent, mille) comes before such a percentage sign, and it suggests no
  price (decision 14): no « moins / plus / trop cher », « remise », « rabais », « majoration »,
  « promo… » at all, and no « prix », « tarif… », « factur… », « cher(e)(s) », « frais »,
  « réduction… » or « P.B » with a verb of change or a number in digits or words. The lists are
  plain word lists, on purpose; a wording outside them is not caught. Otherwise: « La réponse de l'IA n'a pas été retenue … », nothing stored
  (the call is still counted in the budget).
- **When:** on demand only, `POST /weekly-advice` (CSRF, `WEEKLY_ADVICE_USER`: 10 an hour for each
  user). Each call to the model also spends, right before it and whatever its outcome, one hit of
  two agency-scoped windows of the database rate limiter: `WEEKLY_ADVICE_AGENCY_BUSY` (1 a
  minute: a double POST makes one call, the second says « patientez une minute ») and
  `WEEKLY_ADVICE_AGENCY_DAY` (5 a UTC day: then « Limite atteinte : 5 demandes … par jour »); the
  hourly purge keeps a day window until it is over (`ratelimit.LONG_LIMITS`). The session is
  committed before the call (the chat's rule), so a Postgres advisory lock could not be held
  across it; the one-minute window stands in for it. Its limits: fixed windows, so two requests on
  each side of a minute boundary both call (the unique key keeps one advice, both calls are paid),
  and a call slower than a minute no longer holds it; a call the budget then refuses still counts. One advice per agency and week: asking again shows the stored one with no call;
  « Régénérer » (`regenerate=1`) asks once more (`attempt` 2), then « déjà régénéré une fois ».
  No scheduler: the application has none (no background job runs the advice).
- **Storage:** `weekly_advice` (append-only): `agency_id`, `week_start`, `attempt` (1 or 2,
  unique per agency and week), `text`, `provisional`, `model`, `created_by_user_id`,
  `created_at`. FORCE RLS, `tenant_read` and `tenant_insert` only, triggers refusing UPDATE and
  DELETE on both databases, grants `SELECT, INSERT`. Two requests that both get past the one-minute
  window (see above): the second insert breaks the unique key and the stored advice is shown
  (that call is paid).
- **Shown:** « Conseil généré par l'IA à partir des totaux de la semaine. À vérifier avant toute
  décision. », the week, the time it was generated and « Provisoire » when a day was not closed.
- **Not verified:** no real AI call was made; the prompt and the guard were tested against the
  project's fake client only. The real client's request without tools is tested on a stubbed SDK.
