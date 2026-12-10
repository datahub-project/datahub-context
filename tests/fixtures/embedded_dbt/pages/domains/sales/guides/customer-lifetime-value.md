---
id: guide:customer-lifetime-value
type: Guide
title: Customer lifetime value
description: How to answer questions about what a customer is worth.
domain: domain:sales
owners: [analytics@example.com]
covers:
- table:jaffle_shop.main.orders
- table:jaffle_shop.main.customers
---

# Customer lifetime value

Use this guide for questions about what customers spent over their lifetime.

## Rules

- For gross lifetime value, read `customer_lifetime_value` from `customers`.
- For net lifetime value, sum `amount` from `orders` where `status = 'completed'`, grouped by `customer_id`.
- Join `orders` to `customers` on `customer_id`.

## Cautions

- Filter on `status = 'completed'` for revenue; otherwise returned orders count as revenue.
