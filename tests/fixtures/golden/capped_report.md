<!-- ctx-eval-gate -->
## ctx test report · ⚠️ Probably safe · 1 question unclear

This PR changes 1 guide and 1 routing page, covering 3 tables. 6 of the 20 evals this PR affects were checked (**capped**). To check all 20, run `ctx test --all-evals` (`ctx upgrade` adds the `ctx:all-evals` label to this repo's workflow); `test.max_evals` in ctx.yaml sets the cap.

No eval got worse; 1 candidate eval gave mixed results, and candidate evals don't block.

| Question | main | this PR | Result |
|---|---|---|---|
| How many onboarded accounts are there, and how many context queries… | 1 of 3 | 0 of 3 | ⚠️ Unclear |
| How many billable API calls did paying accounts make last month… | 0 of 3 | 3 of 3 | ✅ Better |
| _4 more, same as main_ | | | |

<details>
<summary><b>Details: the 2 questions that moved</b></summary>

#### ⚠️ Unclear: How many onboarded accounts are there, and how many context queries per onboarded account did they run last week?

main: Mixed (1 of 3) · this PR: Fail (0 of 3) · The agent was never shown the changed page.

| Try | main | this PR |
|---|---|---|
| First | Pass | Fail |
| Retries | Fail · Fail | Fail · Fail |

- Failed try (this PR): different query from the passing tries.
  Grader: “Counts every account, not onboarded ones.”
- Failed try (main): different query from the passing tries.
  Grader: “Counts every account, not onboarded ones.”

<details><summary>Failed query (this PR)</summary>

```sql
SELECT COUNT(*) FROM db.s.accounts
```
</details>

<details><summary>Passing query (main)</summary>

```sql
SELECT COUNT(DISTINCT account_id) FROM db.s.accounts WHERE is_paying
```
</details>

**main**, a failed try:

```sql
SELECT COUNT(*) FROM db.s.accounts
```

Grader: Fail. “Counts every account, not onboarded ones.”

**this PR**, a failed try:

*The query is shown above, under the eval's explanation.*

Grader: Fail. “Counts every account, not onboarded ones.”

#### ✅ Better: How many billable API calls did paying accounts make last month? Give the total and the top 5 accounts.

main: Fail (0 of 3) · this PR: Pass (3 of 3) · Tests this change.

| Try | main | this PR |
|---|---|---|
| First | Fail | Pass |
| Retries | Fail · Fail | Pass · Pass |

- Failed try (main): different query from the passing tries.
  Grader: “Joins on namespace alone, which double counts.”

<details><summary>Failed query (main)</summary>

```sql
SELECT SUM(calls) FROM db.s.billing JOIN db.s.accounts ON namespace
```
</details>

<details><summary>Passing query (this PR)</summary>

```sql
SELECT SUM(calls) FROM db.s.usage_monthly WHERE segment = 'paid'
```
</details>

**main**, a failed try:

*The query is shown above, under the eval's explanation.*

Grader: Fail. “Joins on namespace alone, which double counts.”

**this PR**, a passing try:

*The query is shown above, under the eval's explanation.*

Grader: Pass.

</details>

<details>
<summary>The 4 questions with the same result as main</summary>

#### ➖ Same: What was the active asset count for one account on 2026-01-15, and which table holds it?

main: Pass · this PR: Pass · The agent was never shown the changed page.

**main**, a passing try:

```sql
SELECT assets FROM db.s.accounts WHERE day = '2026-01-15'
```

Grader: Pass.

**this PR**, a passing try:

```sql
SELECT assets FROM db.s.accounts WHERE day = '2026-01-15'
```

Grader: Pass.

#### ➖ Same: What is one account's current annual recurring revenue?

main: Pass · this PR: Pass · The agent was never shown the changed page.

**main**, a passing try:

```sql
SELECT arr FROM db.s.accounts WHERE account_id = 7
```

Grader: Pass.

**this PR**, a passing try:

```sql
SELECT arr FROM db.s.accounts WHERE account_id = 7
```

Grader: Pass.

#### ➖ Same: Break down the account base by deployment environment (three clouds, on-prem, other).

main: Pass · this PR: Pass · The agent was never shown the changed page.

**main**, a passing try:

```sql
SELECT cloud, COUNT(*) FROM db.s.accounts GROUP BY 1
```

Grader: Pass.

**this PR**, a passing try:

```sql
SELECT cloud, COUNT(*) FROM db.s.accounts GROUP BY 1
```

Grader: Pass.

#### ➖ Same: How many active accounts are there?

main: Pass · this PR: Pass · The agent was never shown the changed page.

**main**, a passing try:

```sql
SELECT COUNT(DISTINCT account_id) FROM db.s.accounts WHERE is_paying
```

Grader: Pass.

**this PR**, a passing try:

```sql
SELECT COUNT(DISTINCT account_id) FROM db.s.accounts WHERE is_paying
```

Grader: Pass.

</details>

<details>
<summary>6 evals need attention (none block this PR)</summary>

- **All 6** are candidate evals.

</details>

<details>
<summary>How this check works</summary>

- Picks the eval questions about the tables the changed pages cover (`guide:usage-billing`, `routing:billable-calls`, `table:db.s.accounts`, `table:db.s.billing`, `table:db.s.usage_monthly`).
- Capped run: 6 of the 20 evals this change affects were checked (at most 6). The other 14 did not run, so this result says nothing about them. The highest ranked ran: locked evals first, then evals this PR adds or edits, then one for each changed page, then those sharing the most ids, then those that failed or flipped on main.
- Asks each question twice: once with main's pages (merge base `39b70ce`) and once with this PR's pages. 12 copies of these pages that also exist in DataHub were hidden on both sides, so the agent read only the repo's version.
- Each answer is graded against the eval's reference.
- If the two sides disagree, each side is retried 2 more times and the majority decides.
- Limit: when the sides agree, each gets one try, so a change that makes an answer fail only sometimes can slip through.

</details>

<sub>Commit `e40dc5e` · 6 questions · 20 tries · 6 min · [Run details](https://github.com/example-org/analytics/actions/runs/1#artifacts) (this run's artifact)</sub>
