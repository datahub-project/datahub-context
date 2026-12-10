# Domains, in the repo and in DataHub

Domains in ctx.yaml and their links to DataHub Domains.

ctx.yaml declares domains under `domains:`, each with a `name` and a `path` (default domains/<d>).
A dotted key nests: `finance.revenue` is a child of `finance` (also declared) in domains/finance/revenue.
A page's domain is its frontmatter `domain: domain:<d>`, else the domain whose folder holds it, else none
(shared). A metric id names its domain before the last dot: metric:finance.revenue.net-revenue.
In DataHub, each domain links to a DataHub Domain by URN, recorded per tenant in .ctx/datahub.yaml under
`domains:`. `ctx reconcile` matches by name (a nested domain among its parent's children) and
`--write` records it; `ctx deploy` then sets the domain on each document, metric and semantic model.
ctx never creates DataHub Domains: a domain DataHub lacks is reported, a DataHub admin creates it, and
the next `ctx reconcile --write` links it. An owner can pin one by hand: {urn: ..., match: manual}.
