"""Check data and diagnostic adapters for the built-in packs."""

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from zhao.python_target import resolve_target


@dataclass(frozen=True)
class Diagnostic:
    path: str
    line: int
    message: str
    column: int | None = None


@dataclass(frozen=True)
class CheckSpec:
    image: str
    command: tuple[str, ...]
    extensions: tuple[str, ...]
    build: str | None = None  # Dockerfile text when image is built locally
    whole_project: bool = False
    parse_diagnostics: Callable[[str], list[Diagnostic]] | None = None
    for_repo: Callable[["CheckSpec", Path], tuple["CheckSpec", dict]] | None = None


def _json_diagnostics(output: str) -> list[Diagnostic]:
    diagnostics = []
    for line in output.splitlines():
        if not line.startswith('{"path":'):
            continue
        try:
            data = json.loads(line)
            diagnostics.append(Diagnostic(**data))
        except (TypeError, ValueError):
            continue
    return diagnostics


_LOCATION = re.compile(r"^/src/(.+?):(\d+):(?:(\d+):)? (.*)$", re.MULTILINE)


def _file_diagnostics(output: str) -> list[Diagnostic]:
    return [Diagnostic(path, int(line), message, int(col) if col else None)
            for path, line, col, message in _LOCATION.findall(output)]


# Go tooling prints locations as /src/x.go (gofmt on the read-only snapshot),
# ./x.go (go build/vet inside the writable copy) or an absolute /tmp/g path.
# Accept every shape and hand back repo-relative paths for structured diagnostics.
_GO_LOCATION = re.compile(
    r"^(?:vet: )?(?:/src/|/tmp/g/|\./)?([^:\n]+\.go):(\d+):(?:(\d+):)? (.+)$",
    re.MULTILINE,
)


def _go_diagnostics(output: str) -> list[Diagnostic]:
    return [Diagnostic(path, int(line), message, int(col) if col else None)
            for path, line, col, message in _GO_LOCATION.findall(output)]


def _python_for_repo(spec: CheckSpec, root: Path) -> tuple[CheckSpec, dict]:
    info = resolve_target(root)
    image = f"python:{info['target']}"
    info['validator'] = f"container:{image} (py_compile)"
    return replace(spec, image=image, for_repo=None), info


# Template: container_check resolves this image against the inspected root.
PYTHON_CHECK = CheckSpec(
    "python",
    ("python", "-I", "-c", """
import json
import os
import py_compile
import sys

failed = False
for path in filter(None, sys.stdin.buffer.read().split(b"\\0")):
    path = os.fsdecode(path)
    try:
        py_compile.compile(path, cfile="/tmp/zhao-check.pyc", doraise=True)
    except py_compile.PyCompileError as exc:
        error = exc.exc_value
        print(json.dumps(dict(path=path.removeprefix("/src/"),
                              line=getattr(error, "lineno", None) or 1,
                              message=str(error),
                              column=getattr(error, "offset", None))), file=sys.stderr)
        failed = True
sys.exit(int(failed))
"""),
    (".py",),
    parse_diagnostics=_json_diagnostics,
    for_repo=_python_for_repo,
)

TYPESCRIPT_CHECK = CheckSpec(
    "oven/bun:latest",
    ("bun", "-e", """
const loaders = {".tsx": "tsx", ".jsx": "jsx", ".ts": "ts", ".mts": "ts", ".cts": "ts"};
for (const path of (await Bun.stdin.text()).split("\\0").filter(Boolean)) {
    const extension = path.slice(path.lastIndexOf(".")).toLowerCase();
    try {
        new Bun.Transpiler({loader: loaders[extension] ?? "js"}).transformSync(await Bun.file(path).text());
    } catch (error) {
        for (const detail of error.errors ?? [error]) {
            console.error(JSON.stringify({
                path: path.slice("/src/".length),
                line: detail.position?.line ?? 1,
                column: detail.position?.column ?? null,
                message: detail.message,
            }));
        }
        process.exitCode = 1;
    }
}
"""),
    (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
    parse_diagnostics=_json_diagnostics,
)

_GO_SCRIPT = """\
set -u
list=/tmp/files
fmt=/tmp/fmt.out
cat > "$list"
if ! xargs -0 -r gofmt -l -e < "$list" > "$fmt" 2>&1; then
    cat "$fmt"
    exit 1
fi
if [ -s "$fmt" ]; then
    cat "$fmt"
    exit 1
fi
mkdir -p /tmp/g /tmp/gocache /tmp/gomodcache /tmp/gotmp
cp -a /src/. /tmp/g/
cd /tmp/g || exit 1
if [ ! -f go.mod ]; then
    go mod init zhaocheck > /dev/null 2>&1 || true
fi
export GOCACHE=/tmp/gocache GOMODCACHE=/tmp/gomodcache GOTMPDIR=/tmp/gotmp
# /src is mounted read-only and the container has no network. The writable
# copy can be built, but third-party module downloads can never succeed, so
# a repository with external dependencies fails closed.
go build ./... || exit $?
go vet ./...
"""

GO_CHECK = CheckSpec(
    "golang:latest",
    ("sh", "-c", _GO_SCRIPT),
    (".go",),
    whole_project=True,
    parse_diagnostics=_go_diagnostics,
)

ELIXIR_CHECK = CheckSpec(
    "elixir:latest",
    ("elixir", "--erl", "+S 2:2", "-e", """
failed =
  IO.binread(:stdio, :eof)
  |> :binary.split(<<0>>, [:global, :trim_all])
  |> Enum.reduce(false, fn path, failed ->
    case Code.string_to_quoted(File.read!(path), file: path) do
      {:ok, _} -> failed
      {:error, {location, message, token}} ->
        text = case message do
          {prefix, suffix} -> [prefix, token, suffix]
          prefix -> [prefix, token]
        end
        text = text |> IO.iodata_to_binary() |> String.replace("\\n", " ")
        line = Keyword.fetch!(location, :line)
        column = Keyword.get(location, :column, 1)
        IO.puts(:stderr, "#{path}:#{line}:#{column}: #{text}")
        true
    end
  end)
if failed, do: System.halt(1)
"""),
    (".ex", ".exs"),
    parse_diagnostics=_file_diagnostics,
)
