#### ❌ Worse: items?

main: Pass · this PR: Fail · Tests this change.

| Try | main | this PR |
|---|---|---|
| First | Pass | Fail |

- Failed try (this PR): different query from the passing tries.
  Grader: “Filters on live.”

<details><summary>Failed query (this PR)</summary>

```sql
SELECT COUNT(*) FROM db.s.accounts WHERE status = 'live'
```
</details>

<details><summary>Passing query (main)</summary>

```sql
SELECT COUNT(*) FROM db.s.accounts WHERE status = 'active'
```
</details>

Judge items, from the try shown below for each side:

| Judge item | main | this PR |
|---|---|---|
| `counts_users` | Pass | Pass |
| `@team\|one_day` | Pass | **Fail** |
| `item 3` | – | **Fail** |

**main**, a passing try:

*The query is shown above, under the eval's explanation.*

Grader: Pass.

**this PR**, a failed try:

*The query is shown above, under the eval's explanation.*

Grader: Fail. “Filters on live.”

