---
id: table:jaffle_shop.main.customers
type: Table
title: customers
description: One row per customer, with first and most recent order and lifetime value.
domain: domain:customers
owners: [analytics@example.com]
grain: one row per customer
hygiene_filter: []
required_filters: []
join_keys: []
---

# customers

One row per customer, built by the dbt model `customers`. `customer_lifetime_value` sums the amount of all their
orders, whatever their status.

## Gotchas

- `customer_lifetime_value` includes returned orders; for net value, compute it from `orders` with a status filter.
