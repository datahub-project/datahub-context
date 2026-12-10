# Policy pages

Writing a Policy page and what it governs.

A Policy says what is required or not allowed (access, use, retention, disclosure). `ctx new policy
<slug> --domain <d> --covers <ids or URNs>` writes one. Required: title, description, owners and
applies_to (the tables, metrics, domains, pages or DataHub assets it governs). Optional: policy_status
(proposed, in-force, retired), effective_from (a date), enforced_by, authority. Body lines say
"must" or "must not", with the reason when it is not obvious. A change to a policy runs the evals that
cover it, or cover anything in its applies_to.
