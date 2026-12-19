# Design phase: the money-control system

Design documents written and approved **before** any code for the post-funding scope (ticket
intake by chat, D+1 reconciliation, daily sheets, edits with history, invoices and reminders,
AI advice). Real agency files go in `intake/` (git-ignored, local only).

| File | What | Status |
|---|---|---|
| [00-data-request.md](00-data-request.md) | Files needed from the agency | Ready to send |
| [01-accountant-interview.md](01-accountant-interview.md) | Questions for the accountant | Ready to use |
| [02-open-decisions.md](02-open-decisions.md) | Open decisions with proposed defaults | Waiting for the owner |
| [03-money-model-draft.md](03-money-model-draft.md) | Draft money flow, records, reconciliation | Draft, to check against the data |
| [04-findings-first-files.md](04-findings-first-files.md) | What the first real files show, and questions for the agency | Done |
| [05-daily-comparison.md](05-daily-comparison.md) | Daily workflow: app report vs Amadeus, flags, approvals, TJQ APRES | Approved |
| [06-partners-and-invoices.md](06-partners-and-invoices.md) | Partner accounts, client invoices, payments, reminders | Approved |
| [07-chat.md](07-chat.md) | What agents, accountant and manager do in the chat; AI advice | Approved |
| [08-build-plan.md](08-build-plan.md) | Phases A–I, in order, with what each delivers | Approved |
| [10-ticket-screens.md](10-ticket-screens.md) | What the ticket screenshots show: pasteable PNR text, RM per passenger, two ticketing offices | New |
| [11-screenshots.md](11-screenshots.md) | Reading Amadeus screenshots with Claude: measured results, models, fallback rule, privacy, budget | Built (phase D) |
| [09-phase-b-plan.md](09-phase-b-plan.md) | Phase B step by step (B1–B11), conventions, approved defaults | Approved |
| [12-chat-part1.md](12-chat-part1.md) | Phase E part 1: the in-app chat without AI (router, tool registry, storage, security) | Built |
| [13-chat-ai.md](13-chat-ai.md) | Phase E part 2: the chat asks Claude when plain code does not understand (tools, budget share, escalation, injection model) | Built; measured on the real API (24 Oct) |
| [14-go-live.md](14-go-live.md) | Phase C: go live on Render, drills, the nine-item release checklist, Bruge set-up, training, parallel run; what the owner provides | Plan for approval |
| [16-partner-accounts-plan.md](16-partner-accounts-plan.md) | Phase F: partner running accounts, half-month periods, manual lines, payments, statements, alerts (slices F1–F5) | Built |
| [17-client-invoices-plan.md](17-client-invoices-plan.md) | Phase G: client accounts, payments, invoices and credit notes, unpaid list, client statement (slices G1–G5) | Started |
| [18-reports-plan.md](18-reports-plan.md) | Phase H: the manager's reports, money owed by age, morning summary, weekly advice (slices H1–H4) | Started |
| [19-design-phase-plan.md](19-design-phase-plan.md) | Phase I: the dark « Iris » look and the name LYAM (tokens, shell, print rule, name setting); slice I0 | Started |
| [20-owner-dashboard-plan.md](20-owner-dashboard-plan.md) | Phase I, slice I1: the platform owner's area (LYAM): agencies, adding one with its manager, suspending, payments recorded by hand; the owner account and its row-level security | Built |

Still to come once the ticket samples arrive: how screenshots are read (plain code or AI), the
reading test on the ~200 checked tickets, and the measured AI cost.
