# What a file is, and where it goes

What a file is, and where `ctx new` puts it.

A page's frontmatter `type` says what it is: Table, Guide, Policy, Decision, Runbook or Routing. A YAML
file whose `id` starts with eval: is an eval. The folder does not decide.
`ctx init` writes, per domain, domains/<d>/domain.md (type Domain: owners, scope) and domains/<d>/gotchas.md
(type Gotcha: cautions that span tables), each holding only a line saying what goes there, plus empty tables/,
evals/, guides/ and decisions/ folders (and semantic/ when the repo uses Ossie). `ctx deploy` holds the two pages back until someone writes them.
`ctx new <kind>` writes each kind to its standard folder: <domain>/tables, <domain>/guides (or
shared/guides), <domain>/policies, <domain>/decisions, <domain>/evals, shared/routing, runbooks/.
With `layout: standard` in ctx.yaml (the default), `ctx check` warns on a page outside them (LAY001).
`ctx check --fix` never moves a file. To retype a page (an imported Guide that is really a Table or a Runbook):
change `type:` and the id prefix (table:<db.schema.table>, runbook:<name>), add the fields `ctx check` says the type
needs (a Table: `domain`, `grain`). LAY001 then says whether `ctx check --fix --move <page>` can move that page to
its type's folder, keeping its DataHub document; it moves only the pages named. Moving a page is the page owner's
decision, made in a pull request.
A repo that keeps its own layout sets `layout: custom`.
Skills (Agent Skills bundles, procedures an agent carries out) go in skills/<name>/SKILL.md at the root
(company-wide) or domains/<d>/skills/<name>/SKILL.md: `ctx new skill <name> [--domain <d>]` writes one. A
`skills/` folder inside a folder of pages (guides/, tables/, ...) is an ordinary folder. `ctx explain skills`.
Semantic models (Apache Ossie) stay in semantic/ or <domain>/semantic/, ontologies (Turtle) in
ontology/ or <domain>/ontology/: nothing inside those files says what they are. Those folders, and contracts/
(ODCS), are read only where ctx.yaml's profile names the standard: `ctx standards list` shows which, and
`ctx standards add ossie|rdf|odcs` turns one on (creating its folders). Elsewhere they are ordinary folders.
`ctx new metric <name> --domain <d>` adds an Ossie metric to <d>'s semantic model (writing <d>.yaml
when it has none); with --inline it writes a guide that defines the metric instead.
`ctx new semantic-model <name> --metric <m>` writes another model.
