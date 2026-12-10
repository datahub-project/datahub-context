# Skills

A procedure an agent carries out, kept as an Agent Skills bundle, and how it differs from a guide or runbook.

Guide, runbook or skill: if an agent consults it to answer a question, it is a guide (or a table page, policy or
decision). If an agent does it, start to finish, producing a report, a query run, a file or a pull request, it is
a skill. A runbook is a procedure for people. A skill references facts and never copies them: it names the guide,
metric or table that holds each fact (`metric:revenue.arr`, `guide:arr`, `table:db.s.accounts`) and tells the agent
to read it there, so every fact keeps one home. General-purpose skills (a PDF tool, a git workflow, ctx's own
ctx-author) do not belong in the repo.

A skill is a folder `skills/<name>/` holding a `SKILL.md` in the Agent Skills format (agentskills.io), at the
repo's root (company-wide) or in a domain's folder (`domains/<d>/skills/<name>/`). `ctx new skill <name>
[--domain <d>]` writes one. Its id is `skill:<name>`; its domain comes from the folder; its owners come from
CODEOWNERS, as a page's do.

SKILL.md's frontmatter is the specification's and nothing else: `name` (the folder's name: lowercase letters,
digits and hyphens, at most 64), `description` (what the skill does and when to use it, at most 1024
characters), and optionally `license`, `compatibility`, `allowed-tools` and `metadata` (strings to strings). ctx
adds no keys, so Claude Code, Codex and any other host read the bundle as it is. Never add `id`, `type`,
`owners` or `covers` to it; team data goes under `metadata`. The body is the steps. Longer material goes in
`references/`, small scripts in `scripts/`, templates in `assets/`, each referenced from SKILL.md by its
relative path.

The bundle's files are not pages: page rules, listings and page publishing skip them. The SKL rules check
them: SKL001 the frontmatter, SKL002 the name, SKL003 that every file SKILL.md references is in the bundle,
SKL004 no binaries (name a tool as a pinned package in compatibility instead) and size caps (256 KB a file, 2 MB a
bundle), SKL006 no hidden Unicode or long base64 in SKILL.md and references/, SKL008 no notebook outputs.

An eval tests a skill with `covers: [skill:<name>]`; a change to any file of the bundle runs it. A page that
the skill relies on can name it under `related`. `ctx deploy` publishes each skill to DataHub as an
`agentSkill` (name, description, the SKILL.md body as its instructions, the repository and path, owners,
domain), so search and DataHub's agents can find it. A DataHub without that entity publishes the pages and no
skill, and the deploy says so. The deploy token needs a policy on agent skills, which the Editor role does not
give; `ctx doctor` checks it, and `ctx explain deploy` has the command that creates it.
