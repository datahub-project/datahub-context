---
id: table:jaffle_shop.main.orders
type: Table
title: orders
description: One row per order, with its status and payment amounts by method.
domain: domain:sales
owners: [analytics@example.com]
tags: [sales]
grain: one row per order
hygiene_filter: []
required_filters: []
join_keys:
- {column: customer_id, references: 'table:jaffle_shop.main.customers', references_column: customer_id}
---

# orders

One row per order placed in the jaffle shop, built by the dbt model `orders` from `stg_orders` and
`stg_payments`. Use it for revenue and order counts. It is not a payments ledger: one order can have several
payments, summed into `amount`.

## Gotchas

- `status` includes `returned` and `return_pending`; revenue questions count `completed` orders only.
- `amount` is in dollars (the staging model divides cents by 100).
