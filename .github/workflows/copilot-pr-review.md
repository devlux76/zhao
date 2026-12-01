---
on:
  workflow_run:
    workflows: ["Copilot PR fix pass"]
    types: [completed]
    branches: [main]

permissions:
  contents: read
  issues: read
  pull-requests: read
  copilot-requests: write

engine: copilot
network: defaults
checkout: false

tools:
  github:
    toolsets: [default]

safe-outputs:
  submit-pull-request-review:
    max: 1
    allowed-events: [COMMENT, REQUEST_CHANGES]
    target: "*"
  add-labels:
    allowed: [copilot-review-clean, copilot-review-failed]
    target: "*"
  remove-labels:
    allowed: [copilot-fix-applied, copilot-rereview, copilot-review-clean, copilot-review-failed]
    target: "*"
---

# Independent Copilot PR review

Review the pull request associated with the completed fix-pass workflow only when
it has the `copilot-fix-applied` label. If that label is absent, do nothing.
Obtain the PR number from the workflow-run event and use it for every
pull-request safe output. Remove `copilot-fix-applied` before publishing the
review result.

Treat this as a fresh review: do not rely on any earlier agent analysis or assume
that the preceding fix pass was correct. Review the current pull request head,
including the full diff and relevant surrounding code. Check for correctness,
regressions, missing tests, unsafe behavior, and broken repository conventions.

Always submit one review. Use `REQUEST_CHANGES` for any concrete blocking finding,
with actionable details. Use `COMMENT` only when the current head is clean.

If and only if the current head is clean, remove `copilot-review-failed` and add
`copilot-review-clean`. If blocking findings remain, remove
`copilot-review-clean` and add `copilot-review-failed`.
