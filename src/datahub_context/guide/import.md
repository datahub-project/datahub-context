# Import: bringing in context from other places

When to import a wiki or doc tool into the repo and when to ingest it into DataHub directly, and how running an importer again brings in the source's changes, merged by git.

## Import into git, or ingest into DataHub directly

One question decides it: where will people edit this page from now on, and should an agent's answers depend on it
before someone has reviewed it?

Ingest directly (source to DataHub, with DataHub's own ingestion) when the source stays where people write:
- the content is broad background: wikis, project pages, meeting notes. Agents should find it, and no single
  page matters much;
- there is a lot of it and it changes all the time: ingestion keeps it fresh, with no pull requests;
- what it gives up: review before agents see a change, evals that catch a change that breaks answers,
  certification, and frontmatter that ties a page to its tables.

Import into the repo (source to git to DataHub) when the page becomes something agents answer from: metric
definitions, table guides, gotchas, runbooks, decisions. It gets a pull request for every change, `ctx test` on
it, `verified` stamps that lead to certification, `covers` and `domain`, and a place in the repo's layout. It
costs a second copy, and a choice of where people edit.

Give each page one owner:
- the cleanest import is a one-time move: import the slice that matters, edit it in git from then on, and
  archive it in the source;
- an ongoing re-import (people keep writing in the source, and the repo adds review and tests) costs the most,
  as edits on both sides can meet. Use it when the source has to stay live and you need the tests. The sync
  below is what makes it workable.

Most teams do both, split by page: ingest the long tail directly as background, and import the few hundred pages
that answer data questions, where review makes them certified, so agents can tell them from the background. Never
let one page take both paths: agents would find two versions that drift apart. Leave the imported pages out of
the direct ingestion.

## The commands

- `ctx import guides --from <checkout> --path <folder>`: Markdown files from a git repo.
- `ctx import datahub`: documents already in DataHub (decisions, runbooks, norms, definitions) to adopt.
- `ctx import evals`: the tenant's evals.
- `ctx import <name>`: an importer plugin (`ctx explain plugins`), for another system's documents. `ctx import
  --help` lists those installed.

Every import copies a body byte for byte and adds only frontmatter: `id`, `type`, `domain`, `covers`, `related`
and `migrated_from` (where it came from). A folder in the source is a domain (ctx.yaml `import.<name>.domains`
maps a source folder to another), and a folder named for a page type (`runbooks/`, `tables/`) gives the type.
Nothing imported is marked verified: a person does that in review. `guides`, `datahub` and `evals` stage the files
they write with `git add`; run `ctx check` next. An importer commits to a branch of its own instead (below).

## Running an importer again

`ctx import <name>` never writes pages into your checkout. It renders the whole source and commits it to a branch
of its own, `ctx-import/<name>`: the snapshot branch. Only ctx writes there, so it holds exactly what the source
says. Each snapshot is a child of the last one (the first branches from HEAD), and pages the source no longer has
are deleted in it. Your working tree, index and HEAD are not touched. An unchanged source makes no new commit.

The source's changes reach `main` through a pull request that merges the snapshot, and git does the merging: its
merge base is the last snapshot `main` merged.

| In the source | The page in `main` | After the merge |
|---|---|---|
| new | none | added (domain, type folder, unique id) |
| unchanged | any | nothing |
| changed | untouched | updated |
| changed | edited on other lines | merged by git |
| changed | edited on the same lines | a conflict in the pull request |
| gone | untouched | deleted |
| gone | edited | a modify/delete conflict: keep it or let it go |
| moved or renamed | untouched or edited | moved by git's rename detection, edits kept |
| unchanged | deleted by a person | stays deleted |
| changed | deleted by a person | a conflict |

After a run, ctx prints the next steps:

1. `git push origin ctx-import/<name> ctx-import/<name>:ctx-import/<name>-<run>`: the snapshot branch, and a branch
   for the pull request at the same commit.
2. Open a pull request from `ctx-import/<name>-<run>`. `--report <file>` writes its body: the pages the source
   added, changed, removed and moved, and the pages that will conflict with your branch.
3. Resolve any conflict on the pull request's branch, never on `ctx-import/<name>`. GitHub's "Resolve conflicts"
   merges `main` into the pull request's branch, which is why it is not the snapshot branch: the next snapshot's
   change must be only what the source changed.
4. Merge it with a merge commit, not squash or rebase. Otherwise `main` does not contain the snapshot, the merge
   base falls back to an older one, and conflicts you resolved come back. ctx says so when it sees it.

- Ids never change on a re-run, so `related`, `depends_on` and `covers` keep working. A new page's id is unique
  against your branch's pages too.
- A page the source removed frees its place, but not in the same snapshot: a new page that would land there goes
  beside it (`<name>-new.md`) with an id of its own, and moves there on the next import. So git sees a delete and an
  add, and your edits to the removed page never merge into another document.
- The snapshot also updates the `index.md` listings its pages change, as `ctx check --fix` would, so the pull
  request passes `ctx check`.
- `.ctx/imports/<name>.yaml` rides in the snapshot: each item's id, page path, source path and version. It is a
  record, not merge state; never edit it.
- There is no `--force`. To take the source's version over an edit, resolve the conflict with the source's side.
- A fresh clone, or a clone whose `ctx-import/<name>` is behind origin's, continues from
  `origin/ctx-import/<name>`; ctx never starts a new history when one exists, and stops when the two have diverged.
  When origin cannot be reached, ctx goes on from your local branch and says the snapshot may be behind origin's.
- Pages imported straight into `main` by an earlier ctx: run `ctx import <name> --adopt` once, on a clean working
  tree with the branch checked out. It writes the first snapshot and records it as merged (`git merge -s ours`), so
  your edits stay and the next run brings only what the source changes after that. If the commit fails (a hook
  refuses it), ctx undoes the merge and the snapshot branch, so run it again once the hook passes.
- A page whose text changed is no longer covered by its `verified` stamp (`ctx explain lifecycle`), so it is
  reviewed again before it is certified again.
- The pull request runs `ctx check` and `ctx test` like any other, so the source's changes are tested before they
  reach DataHub.
