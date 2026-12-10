# Owners: CODEOWNERS first, owners.map where names differ, frontmatter for one page

Who owns a page or eval, how DataHub learns it, and what to do when an owner names no one in DataHub.

One model, for pages and evals alike:

1. **CODEOWNERS first.** Each folder gets one line in CODEOWNERS (the file GitHub reads: `.github/CODEOWNERS`,
   `CODEOWNERS` or `docs/CODEOWNERS`; the last rule that matches a path wins, as GitHub reads it). The line routes
   the pull request's review, and `ctx deploy` publishes the same people and teams as the owners of each page and
   eval under that folder. `ctx init` writes one line per domain folder (`@<org>/<domain>-owners` with
   `--codeowners-team-prefix '@<org>/'`, else `@TODO/<domain>-owners`) and `@context-admins` for the rest: these
   are placeholders, which name no one until you replace them with real GitHub teams.
2. **`owners.map` where a GitHub handle or team differs from its DataHub user or group.** The deploy looks up each
   entry in DataHub: `@org/team` is the group whose id or name is `team`, `@user` the user whose id or username is
   `user`, and an email the user with that id or email. A GitHub handle is not a DataHub user id: a person's
   handle rarely matches their DataHub user, and a team's DataHub group often has another name (groups synced from
   an identity provider). Map each such entry once, in ctx.yaml:

   ```yaml
   owners:
     map:
       "@example-user": urn:li:corpuser:jane.doe@example.com    # a person's GitHub handle -> their DataHub user
       "@example-org/analytics": urn:li:corpGroup:analytics-team # a GitHub team -> its DataHub group
   ```

   A user's or group's id is the last part of its URN, and of its page's URL in DataHub (Settings > Users &
   Groups). Case is ignored on the left.
3. **Frontmatter `owners` is the exception, for one page.** When a page or eval names anyone in `owners`, that is
   its owners and CODEOWNERS is not read for it. Use it only where one file differs from its folder: write a
   DataHub user or group (a URN, or an email), or a GitHub handle or team, looked up as above. `TODO(owner)`, what
   `ctx new` writes, names no one, so the file keeps its folder's CODEOWNERS owners. Do not copy a folder's owners
   into its pages.

Checking it:

- `ctx doctor` looks up, as the deploy does, every CODEOWNERS entry that gives a page or eval its owners. An entry
  that names no DataHub user or group is a warning (the deploy publishes without that owner; the exit code does
  not change): doctor says how many pages and evals get no owner from it, and prints the `owners.map` lines to
  fill in. A lookup that fails is a warning too (exit 0): the deploy publishes without the owners it cannot look up.
- `ctx deploy`, its log and its job summary lead what needs a look with one line: `N pages publish with no
  owners: CODEOWNERS entries @a, @b name no DataHub user or group; map them under owners.map in ctx.yaml`, then
  each entry and why.
- `ctx check` notes the CODEOWNERS entries that are still init's placeholders.
- `ctx import guides` writes no `owners`: imported pages take their folder's CODEOWNERS line.

In DataHub, ctx only adds owners: one from CODEOWNERS is added unattributed and never removed, and one a person
added in DataHub is kept. The hourly drift check lists an owner added in DataHub that the repo does not give the
page: to keep it, add the person or group where the page's owners come from (its CODEOWNERS line, with
`owners.map` where the names differ; its frontmatter `owners` only when the page already names its own);
otherwise remove it in DataHub. Tags and glossary terms added in DataHub are the file's: add them to the file, or
remove them in DataHub.
