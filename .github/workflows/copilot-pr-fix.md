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
  push-to-pull-request-branch:
    max: 1
    signed-commits: true
    exclude-lock-yml: true
    protected-files: fallback-to-issue
  add-labels:
    allowed: [copilot-rereview]
  remove-labels:
    allowed: [copilot-review-clean, copilot-review-failed]
---

# Copilot PR fix pass

Work only on the triggering pull request.

If the pull request has the `copilot-rereview` label, do nothing. Otherwise inspect
the complete change and its surrounding code, run the repository's relevant tests,
and fix concrete correctness, reliability, test, or maintainability problems you
find. Do not merge the pull request and do not weaken tests, security controls,
repository settings, or workflow protections.

Commit any fixes to the pull request branch. If you changed the branch, push the
commit with `push-to-pull-request-branch`. If there are no fixes to make, do not
create an empty commit.

When the branch is ready for an independent review, remove `copilot-review-clean`
and `copilot-review-failed`, then add `copilot-rereview`.
