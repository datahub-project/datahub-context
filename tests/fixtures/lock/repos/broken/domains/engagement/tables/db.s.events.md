---
id: table:db.s.events
type: Table
title: events
domain: domain:engagement
grain: one row per event
hygiene_filter: ["is_internal = false"]
required_filters: []
join_keys: []
verified: {by: "human:lead@example.com", at: "2026-09-15T00:00:00Z"}
---

# events

One row per tracked product event. Use it for usage counts, not billing.

## Gotchas

- `is_internal = true` rows are test traffic.
