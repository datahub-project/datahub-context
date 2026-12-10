---
id: guide:mau
type: Guide
title: Monthly active users
description: What monthly active users measures, and how to compute it.
domain: domain:engagement
covers:
- table:db.s.events
owners: [analyst@example.com, "@example-org/engagement-owners"]
related: [domain:engagement, guide:sessionization, metric:engagement.weekly_active_users]
glossary_terms: [engagement.active_user]
verified:
- {by: "human:analyst@example.com", at: "2026-10-02T00:00:00Z"}
stale_after: 2027-06-30T00:00:00Z
defines:
- metric:engagement.mau
metric:
  name: not_mau
  expression:
    dialects:
    - {dialect: SNOWFLAKE, expression: COUNT(DISTINCT events.user_id)}
  ai_context: {synonyms: [MAU]}
---

# Monthly active users

Distinct users with at least one qualifying event in the calendar month.

## Rules

- Count `user_id` from `db.s.events` where `is_internal = false`.

## Cautions

- Don't sum weekly actives: users repeat across weeks.
