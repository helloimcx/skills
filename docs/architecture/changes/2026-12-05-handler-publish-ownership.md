# Handler publication ownership

The AgentDock scheduled Handler pushed its repair before `report`. The next
control-plane sync saw a different PR head, cancelled the claim as stale, and
left the PR updated with no publication receipt. The generic Handler rules
also prescribed a separate push and PR creation.

Make the existing publication order explicit at the generic event and manual
entry points and in the Handler skill: final local commit, verify, report,
then publish. The worker pushes only the exact verified head to the original
PR branch after the server has gated and recorded the intent. The native
scheduled prompt must follow the same order. Do not relax stale-input
fencing, permit force pushes, or change the Reviewer and merge rules.
