"""Markdown renderer for dogfood score reports.

Split from runner.py verbatim (m3 re-run extension, ≤500-line rule); no
behaviour change to the M2 results format.
"""


def render_results(report: dict, run: dict) -> str:
    g = report["gates"]
    a = report["apply"]
    verdict = lambda ok: "PASS" if ok else "FAIL"  # noqa: E731
    lines = [
        "# M2.3 dogfood results", "",
        f"- clone: `{report['clone']}`",
        f"- source repo: `{run['repo_root']}`",
        f"- calls logged: {report['calls']}", "",
        "## Gates (m2.md §5, m2-tests.md §6)", "",
        "| gate | verdict | detail |", "|---|---|---|",
        f"| apply failure <1% | {verdict(g['apply_failure'])} | "
        f"{a['failures']}/{a['attempts']} attempts failed ({a['rate']:.2%}) |",
        f"| 0 fidelity violations | {verdict(g['fidelity'])} | "
        f"{len(report['fidelity_violations'])} violation(s) |",
        f"| 0 silent wrong-targets | {verdict(g['wrong_target'])} | "
        f"{len(report['wrong_target_violations'])} violation(s) |",
        f"| navigation on gated tasks | {verdict(g['navigation'])} | "
        f"missing on: {', '.join(report['navigation_missing']) or 'none'} |",
        "",
        f"**Task completion: {report['completed']}/{report['total']}** "
        "(M2 exit expects ≥10 completed tasks).", "",
        f"**Overall: {'PASS' if report['passed'] else 'FAIL'}**", "",
        "## Per-task", "",
        "| task | category | target | nav req | nav tools used | read tools | applies | completed | wrong-target |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for t in report["tasks"]:
        lines.append(
            f"| {t['id']} | {t['category']} | `{t['target']}` | "
            f"{'yes' if t['navigation_required'] else 'no'} | "
            f"{', '.join(t['nav_tools']) or '—'} | {', '.join(t['read_tools']) or '—'} | "
            f"{t['apply_attempts']} | {'yes' if t['completed'] else 'NO'} | "
            f"{'YES' if t['wrong_target'] else 'no'} |"
        )
    lines += ["", "### Check details", ""]
    for t in report["tasks"]:
        marks = "; ".join(f"{c['kind']}: {'ok' if c['ok'] else 'FAIL (' + c['note'] + ')'}"
                          for c in t["checks"])
        lines.append(f"- **{t['id']}**: {marks}")
    if report["fidelity_violations"]:
        lines += ["", "## Fidelity violations", ""]
        lines += [f"- {v}" for v in report["fidelity_violations"]]
    if report["wrong_target_violations"]:
        lines += ["", "## Wrong-target violations", ""]
        lines += [f"- {v}" for v in report["wrong_target_violations"]]
    lines += ["", "## Call counts", ""]
    lines += [f"- {tool}: {n}" for tool, n in report["tool_counts"].items()]
    lines.append("")
    return "\n".join(lines)
