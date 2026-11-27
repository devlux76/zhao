import ast
from pathlib import Path


def test_process_launches_outside_container_runner_are_git_or_docker():
    root = Path(__file__).resolve().parents[1] / "src" / "zhao"
    subprocess_calls = {"run", "Popen", "call", "check_call", "check_output",
                        "getoutput", "getstatusoutput"}
    violations = []
    for path in sorted(root.rglob("*.py")):
        if path.relative_to(root) == Path("container_check.py"):
            continue
        nodes = list(ast.walk(ast.parse(path.read_bytes())))
        aliases = {}
        for node in nodes:
            if isinstance(node, ast.Import):
                aliases.update((arg.asname or arg.name, arg.name) for arg in node.names)
            elif isinstance(node, ast.ImportFrom):
                aliases.update((arg.asname or arg.name, f"{node.module}.{arg.name}")
                               for arg in node.names)
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            head, dot, tail = name.partition(".")
            module, _, method = (aliases.get(head, head) + dot + tail).partition(".")
            if not (
                (module == "subprocess" and method in subprocess_calls)
                or (module == "os" and (method in {"system", "popen", "fork", "forkpty"}
                                       or method.startswith(("exec", "spawn", "posix_spawn"))))
                or (module == "asyncio" and method.startswith("create_subprocess"))
            ):
                continue
            command = node.args[0] if node.args else None
            if isinstance(command, (ast.List, ast.Tuple)) and command.elts:
                binary = command.elts[0]
                if (isinstance(binary, ast.Constant) and binary.value in ("git", "docker")
                        and not any(kw.arg == "shell" and ast.unparse(kw.value) != "False"
                                    for kw in node.keywords)):
                    continue
            violations.append(f"{path.relative_to(root)}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)
