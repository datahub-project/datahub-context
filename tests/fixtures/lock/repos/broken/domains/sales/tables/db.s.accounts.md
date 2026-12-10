---
id: table:db.s.accounts
type: Table
title: accounts
domain: domain:sales
grain: one row per account
hygiene_filter: []
required_filters: []
join_keys: []
---

# accounts

One row per customer account, current state.

## Gotchas

- `arr_usd` is null for free accounts.
