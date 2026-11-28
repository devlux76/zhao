"""Check data and diagnostic adapters for the built-in packs."""

import json
import re
from dataclasses import dataclass
from typing import Callable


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


PYTHON_CHECK = CheckSpec(
    "python:latest",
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

GO_CHECK = CheckSpec(
    "golang:latest",
    ("xargs", "-0", "-r", "gofmt", "-l", "-e"),
    (".go",),
    parse_diagnostics=_file_diagnostics,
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
