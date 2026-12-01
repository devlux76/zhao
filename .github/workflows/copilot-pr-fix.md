---
on:
  pull_request_review:
    types: [submitted]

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
  push-to-pull-request-branch:
    max: 1
    signed-commits: true
    exclude-lock-yml: true
    protected-files: fallback-to-issue
  add-labels:
    allowed: [copilot-fix-applied]
  remove-labels:
    allowed: [copilot-review-clean, copilot-review-failed]
---

# Copilot PR fix pass

Work only on the pull request associated with the submitted review.

If the review author is `github-actions` and the review state is `COMMENTED`, do
nothing; that is the clean review emitted by the independent review workflow.
For a review from `copilot-pull-request-reviewer`, or any `REQUEST_CHANGES`
review other than the clean `github-actions` review, inspect the complete change
and surrounding code, run the repository's relevant tests, and fix concrete
correctness, reliability, test, or maintainability problems identified by the
review. Do not merge the pull request and do not weaken tests, security controls,
repository settings, or workflow protections.

Commit any fixes to the pull request branch. If you changed the branch, push the
commit with `push-to-pull-request-branch`. If there are no fixes to make, do not
create an empty commit.

When fixes are complete, commit and push them. If no concrete fix is needed, do
not create an empty commit. After a successful fix push, add
`copilot-fix-applied` so the independent review workflow can consume exactly
that revision.
