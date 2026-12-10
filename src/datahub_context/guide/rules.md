# Rules: what ctx check and ctx test report

Every check is a rule with an id; a repo chooses which run, in ctx.yaml. ctx requires none.

ctx ships a manual of rules, the way a linter does: each has an id (OKF003, REF001, WRD001), says why it exists,
and says how to fix what it finds (`ctx explain <ID>`). None is mandatory. A repo picks the rules it wants in
ctx.yaml, and `ctx check` and `ctx test` report only those:

```yaml
rules:
  extends: recommended-2026.11   # a preset, or a list of them; remove it to start from none
  select: [STG002, WRD]          # add rules: an id, or a prefix for every rule in that family
  ignore: [LAY001]               # drop rules
  severity: {DPL001: error}      # report a rule as error or warning
```

- **Presets.** `recommended-2026.11` is every rule about format (OKF, Apache Ossie, RDF, the profile schemas),
  references, and what deploy and the evals need to work. It leaves out practices and style: WRD001 and WRD002
  (wording), STG001 and STG002 (stage), DEF001 and DEF003 (where a definition lives), and CHG001 (an existing
  eval edited with the context it grades). It also leaves out OSS005 (two datasets with one name in a semantic
  model), REF004 (a URN in related_assets or applies_to DataHub cannot read), EVL003 (a `reference_query` item
  naming a `.sql` file that is not there), EVL004 (an empty or duplicate item in an eval's lists), EVL005-EVL007
  (the eval file's version: `ctx explain evals`) and OVL001 (two pages of one kind that cover the same tables, a
  possible duplicate), added after it was released: select them to run them
  (`select: [EVL003, EVL004, EVL005, EVL006, EVL007, OVL001]`). A preset never changes once released: a newer one gets a new name,
  and `ctx upgrade` offers it, so a new ctx never adds findings to a repo that did not ask. `all` is every rule,
  including ones a later ctx adds.
- **The default.** A ctx.yaml without a `rules:` block runs `recommended-2026.11`. `ctx init` and `ctx upgrade`
  write the block, so the choice is in the file. An empty block (`rules: {}`) runs no rule.
- **One page.** `ctx_ignore: [WRD001]` in a page's frontmatter silences a rule for that page only; say why in
  the pull request.
- **Plugins.** A plugin's own checks report ids ctx does not know. Installing the plugin is the choice, so they
  run unless `ignore` names them.
- **What is not a rule.** ctx still says what it cannot do: a ctx.yaml `rules:` block it cannot read stops
  `ctx check` (exit 2), and `ctx deploy` reports what it will publish without frontmatter or leave unlinked.

`ctx explain rules` lists every rule, whether `recommended-2026.11` includes it, and, run inside a repo,
whether it runs there. `ctx status` says how many run and where they come from.
