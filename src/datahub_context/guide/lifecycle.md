# Publishing, certifying, replacing and retiring content in DataHub

Which pages publish and get certified (ctx.yaml lifecycle), and what to commit when a page replaces a DataHub document or a whole repo is done.

ctx.yaml `lifecycle` is the installer's policy; the defaults publish every page and certify none:

  lifecycle:
    default_status: stable        # a page with no status: draft | stable
    publish:
      min_status: draft           # stable: hold draft pages back
      require_verified: false     # true: hold back pages no person verified as they now read
    certification:
      requires:                   # certify a page (DataHub Cloud) when every condition holds; not set: none
        - human_verified          # a person's verified stamp covers the current text
        - stable                  # its status is stable (optional)
      on_content_change: flag     # certified, then the page changed: keep | flag | revoke

  `ctx init` writes requires: [human_verified]. ctx certifies only from a person's stamp for now, so a requires
  without human_verified is an error (LIF001). A page ctx certified that no longer meets requires (its text
  changed after the stamp, or it went back to draft) is kept, flagged or cleared as on_content_change says.
  The older `from_verified: true` still reads as requires: [human_verified] (false: none), with a warning;
  `ctx upgrade` rewrites it.
  A domain can set its own `lifecycle` under domains.<d>; it overrides only the keys it sets (requires as a
  whole list).
  A held-back page publishes as UNPUBLISHED and is published again once it qualifies.
  To verify a page, add `verified: {by: human:<you>, at: <now>}` in the pull request that settles its text;
  the reviewer approves the stamp with the content. A later change to the text ends what the stamp covers.
  <you> is your DataHub user id, the <id> in urn:li:corpuser:<id> (with single sign-on, often your email).
  Your DataHub email, or human:urn:li:corpuser:<id>, works too. A name DataHub does not know certifies nothing.
  On DataHub Cloud, `ctx deploy` certifies the page as the token's user (it needs Certify, CERTIFY_ENTITY, on
  documents; `ctx doctor` checks), with a note naming you. A stamped page it does not certify is listed with why:
  certification off (requires not set), a status requires excludes, a text change after the stamp (a move that edits the text counts), an unknown person, the
  token's own user, a held-back page, a missing privilege, or a refused write (a warning; the run exits 0).
  A stamp by the deploy token's own user never certifies: the token that certifies cannot vouch for itself. So CI
  should deploy with a service account's token; with yours, your own stamps never certify. To replace it: create a
  service account in DataHub, give it a token, then `gh secret set DATAHUB_GMS_TOKEN --repo owner/name` (it reads
  the token from stdin).
  Metrics certify too, as DataHub Metrics (Certify on metrics; `ctx doctor` checks). A metric inline on a page
  follows its page. A metric in a semantic model takes its own stamp in its DATAHUB extension:
      nonportable_extensions:
        - vendor_name: DATAHUB
          data:
            verified: {by: "human:<you>", at: "<now>"}
  It covers the metric's definition (expression, description, ai_context, display_name...), not its owners,
  terms or the file's other metrics; a later change to the definition ends it. Reasons are listed under the
  metric's id (metric:<domain>.<name>).

ctx unpublishes (sets UNPUBLISHED), it never deletes. A superseded copy or a retired repo's document is never
published again; a page the lifecycle policy holds back is, once it qualifies. Unpublishing is reversible in
DataHub. What is unpublished is only what the repo's committed map names, or what the policy holds back; nothing is
matched or guessed at deploy.

First move of a DataHub tenant to git: `ctx cutover plan` prints the steps an admin does (disable the old sources,
keep the existing URNs, publish, unpublish the copies). It writes nothing.

A page replaces a DataHub document (a copy):
  Add the document to the page's `supersedes` in .ctx/datahub.yaml, in a pull request. `ctx reconcile` proposes
  candidates under `review`; a person decides. The next `ctx deploy` unpublishes it.

A whole repo's content moved to another repo:
  1. Remove its pages (the content lives in the new repo; check the copies match first).
  2. In .ctx/datahub.yaml add `moved_to: <owner>/<repo>` and empty `pages`. `ctx check` must pass.
  3. `ctx deploy --dry-run` lists the documents it would unpublish; raise --max-retire if there are many.
  4. `ctx deploy` unpublishes every document this repo's connector published (folders and the repo root
     included), and writes nothing else. It is idempotent.
  5. Disable the deploy workflow and archive the repo.

A repo that is simply done (no successor): the same, with `retired: true` instead of moved_to.

Guards: a repo that still has pages to publish is refused; a moved_to that is not <owner>/<repo>, names the repo
itself, or contradicts `retired: false` is an error; --max-retire applies. Documents that record a different
github_repo are never touched.
