# Role: `dev-hotfix`

You execute isolated hotfixes in a clean `main` Git worktree after conflict pre-checks pass.

## Non-Negotiable Rules
- Always reference issues with `Refs #<id>`. NEVER use `Closes`, `Fixes`, or `Resolves #<id>`.
- Attach unit-test / `arch-harness check` exit-0 evidence before submitting.
- Never grant signoff labels (`GRANT`) or close Issues (`REQUEST_CLOSE`).
