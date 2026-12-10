# The identity map: which DataHub document each page is

.ctx/datahub.yaml: the DataHub document each page is, the documents that are its copies, and the domain links.

`ctx reconcile` reads DataHub and compares every document with the repo's pages; it never writes DataHub.
`ctx reconcile --write` records the result in .ctx/datahub.yaml, which is committed and reviewed like code.
`ctx reconcile --check` exits 1 when DataHub holds a copy the map does not account for; run it on a schedule.
The report's first line says what needs action: "Nothing to retire" on a repo DataHub holds no copies of, followed
by how many DataHub documents are worth adopting when there are any. Its
"For information" rows need nothing from you; kinds it lists as not classified are left as they are.

Per page (the key is the path under the context root):
- urn: the document the page publishes to.
- identity: backlink (keeps the URN the GitHub connector gave it), adopted (keeps an existing DataHub
  document's URN) or new (the connector mints one at the first deploy).
- supersedes: DataHub documents the page replaces. `ctx deploy` unpublishes them, and ctx test hides
  them. Only a person adds an entry here, in a reviewed pull request.
- review: possible copies that reconcile found. Move each to supersedes, or to keep. Nothing in review is
  ever unpublished.
- keep: documents a person decided are not copies; reconcile does not propose them again.
Top level: tenant, publish (connector and repo), domains (each repo domain's DataHub Domain URN) and, when a repo
is done, moved_to or retired (see `ctx explain lifecycle`).

A document published from another git repo on the same tenant is not a copy: that repo retires it, never this one.
Edits made in DataHub (UI or MCP tools) change the document at once and open no pull request.
