"""The platform owner's area (phase I, slice I1; docs/design/20-owner-dashboard-plan.md).

The owner sells LYAM to the agencies and belongs to none of them. This package reads agencies'
metadata and counts only: ``auth`` (the owner's account and sessions), ``agencies`` (the list,
adding one with its first manager, suspending), ``payments`` (what agencies paid the owner,
recorded by hand, append-only). It never imports or queries an agency's business data (sales,
tickets, clients, partners, invoices, chat): tests/test_owner_guards.py checks it.
"""
