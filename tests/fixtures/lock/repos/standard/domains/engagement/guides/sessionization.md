---
id: guide:sessionization
type: Guide
title: Sessionization
description: How to answer questions about sessionization.
domain: domain:engagement
status: draft
related: [decision:session-timeout]
covers:
- table:db.s.events
---

# Sessionization

How to split events into sessions.

## Rules

- A session ends after 30 minutes without an event.
- Use `event_ts` in UTC.

## Cautions

- Don't use `received_at`: it lags by hours on mobile.
