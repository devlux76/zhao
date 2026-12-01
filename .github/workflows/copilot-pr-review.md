---
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled]

permissions:
  contents: read
  issues: read
  pull-requests: read
  copilot-requests: write

engine: copilot
network: defaults

tools:
  github:
    toolsets: [default]

safe-outputs:
  submit-pull-request-review:
    max: 1
    allowed-events: [COMMENT, REQUEST_CHANGES]
    target: triggering
  add-labels:
    allowed: [copilot-review-clean, copilot-review-failed]
  remove-labels:
    allowed: [copilot-rereview, copilot-review-clean, copilot-review-failed]
---

# Independent Copilot PR review

Only review the triggering pull request when it has the `copilot-rereview` label.
Otherwise do nothing.

Treat this as a fresh review: do not rely on any earlier agent analysis or assume
that the preceding fix pass was correct. Review the current pull request head,
including the full diff and relevant surrounding code. Check for correctness,
regressions, missing tests, unsafe behavior, and broken repository conventions.

Always submit one review. Use `REQUEST_CHANGES` for any concrete blocking finding,
with actionable details. Use `COMMENT` only when the current head is clean.

If and only if the current head is clean, remove `copilot-rereview` and
`copilot-review-failed`, then add `copilot-review-clean`. If blocking findings
remain, remove `copilot-rereview` and `copilot-review-clean`, then add
`copilot-review-failed`.
