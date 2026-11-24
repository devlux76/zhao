"""One-shot MCP client for the M2.3 dogfood run (m2-tests.md §6).

    python eval/dogfood/mcp_client.py --clone PATH --log PATH \
        [--state DIR] [--task TASK_ID] <tool> '<json-args>'

Spawns `python -m glyphon.mcp_server` (sys.executable) with
GLYPHON_STATE_DIR=<state> (default: <clone>/../dogfood-state — OUTSIDE the
clone tree), initializes, activates the clone, calls ONE tool, appends ONE
JSONL record {ts, tool, args, is_error, payload[, task]} to --log, prints
the payload JSON to stdout.

Exit codes: 0 tool success · 3 tool isError (scripts can branch) ·
4 connection/spawn/timeout failure (clear stderr message) · 2 usage/guard.

The subprocess is ALWAYS reaped: the stdio_client context shutdown runs on
normal exit, error and cancellation (asyncio.wait_for ≤60s; the proven
tests/m2/mcp_util.py lifecycle). No writes anywhere except the log file and
the server's own mutations inside the clone. The client REFUSES to operate
on the live worktree (the harness checkout) or any path inside it.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HARNESS_ROOT = Path(__file__).resolve().parents[2]
TIMEOUT = 60  # seconds; hard ceiling over the whole client lifecycle

SURFACE = {
    "activate_repo", "status", "outline", "inspect", "where", "uses",
    "impact", "search", "diagnostics", "replace_body", "undo", "reindex",
    "insert_adjacent", "delete", "text_edit", "apply_batch", "rename",
}


def _die(code: int, msg: str) -> None:
    print(msg, file=sys.stderr)
    sys.exit(code)


def _guard(clone: Path, state: Path) -> None:
    if not clone.is_dir():
        _die(2, f"clone path is not a directory: {clone}")
    if clone == HARNESS_ROOT or clone.is_relative_to(HARNESS_ROOT):
        _die(2, f"REFUSED: clone is inside the live worktree: {clone}")
    if state == clone or state.is_relative_to(clone):
        _die(2, f"REFUSED: state dir must stay OUT of the clone tree: {state}")


def _payload(res) -> tuple[bool, dict]:
    """First TextContent.text is the JSON payload (m2.md §3.4 wire shape)."""
    texts = [c.text for c in res.content if getattr(c, "type", None) == "text"]
    if texts:
        return bool(res.is_error), json.loads(texts[0])
    if res.structured_content is not None:
        return bool(res.is_error), res.structured_content
    return bool(res.is_error), {}


async def _run(clone: Path, state: Path, tool: str, args: dict) -> tuple[bool, dict]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "glyphon.mcp_server"],
        env={**os.environ, "GLYPHON_STATE_DIR": str(state)},
        cwd=str(clone),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            act = await session.call_tool("activate_repo", {"path": str(clone)})
            act_err, act_payload = _payload(act)
            if act_err:
                raise RuntimeError(f"activate_repo refused: {json.dumps(act_payload)}")
            res = await session.call_tool(tool, args)
            return _payload(res), act_payload


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-shot Glyphon MCP client (dogfood)")
    ap.add_argument("--clone", required=True, help="throwaway clone path (never the live worktree)")
    ap.add_argument("--log", required=True, help="JSONL call log (appended)")
    ap.add_argument("--state", help="GLYPHON_STATE_DIR (default: <clone>/../dogfood-state)")
    ap.add_argument("--task", help="task id stamp for per-task scoring (e.g. df-03)")
    ap.add_argument("tool", help=f"one of: {', '.join(sorted(SURFACE))}")
    ap.add_argument("args_json", nargs="?", default="{}", help="tool arguments as JSON object")
    args = ap.parse_args(argv)

    if args.tool not in SURFACE:
        _die(2, f"unknown tool {args.tool!r}; surface: {', '.join(sorted(SURFACE))}")
    try:
        tool_args = json.loads(args.args_json)
        if not isinstance(tool_args, dict):
            raise ValueError("args must be a JSON object")
    except (json.JSONDecodeError, ValueError) as exc:
        _die(2, f"bad args JSON: {exc}")

    clone = Path(args.clone).resolve()
    state = Path(args.state).resolve() if args.state else clone.parent / "dogfood-state"
    _guard(clone, state)
    state.mkdir(parents=True, exist_ok=True)

    exit_code = 0
    act_payload = None
    try:
        (is_error, payload), act_payload = asyncio.run(
            asyncio.wait_for(_run(clone, state, args.tool, tool_args), TIMEOUT)
        )
        exit_code = 3 if is_error else 0
    except Exception as exc:  # spawn / connection / timeout / activation failure
        is_error = True
        payload = {"client_error": {"message": f"{type(exc).__name__}: {exc}"}}
        exit_code = 4
        print(f"CONNECTION FAILURE: {type(exc).__name__}: {exc}", file=sys.stderr)

    records = []
    if act_payload is not None:
        # Log the internal activation too (exit-review suggestion): direct
        # evidence of the cold/warm index path in the run log.
        act_record = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tool": "activate_repo",
            "args": {"path": str(clone)},
            "is_error": False,
            "payload": act_payload,
        }
        if args.task:
            act_record["task"] = args.task
        records.append(act_record)
    record = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tool": args.tool,
        "args": tool_args,
        "is_error": is_error,
        "payload": payload,
    }
    if args.task:
        record["task"] = args.task
    records.append(record)
    log = Path(args.log)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(json.dumps(payload, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())