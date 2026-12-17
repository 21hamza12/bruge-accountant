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
