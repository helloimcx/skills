# Scope CodeLoop PR task versions to meaningful repository facts

AgentDock repair #306 followed the control-plane publish order and passed
the full gate on a local commit, but reporting cancelled the round. The
claimed and refreshed work-item payloads differed only in the GitHub
repository `size` embedded under both PR refs. Neither the remote PR head
nor the base changed.

Project only `head.repo` and `base.repo` to repository identity and access
or lifecycle fields when deriving task versions. The original observed
payload stays intact. Changes to PR heads, branches, base tip, review/Issue
evidence, checks, policy, and role authorization are still fenced. The same
projection applies to blocked probes and post-merge PR lists. Reuse the
existing version on upgrade only if the old payload reproduces the old
hash under the current policy and the projected inputs are equal; never
rewrite execution identities, state, or outbox operations.
