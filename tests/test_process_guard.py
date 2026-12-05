import ast
from pathlib import Path


def _isolated_target_validator(node, command):
    """#223 adds uv discovery and an isolated, parse-only Python helper.

    Keep this exception local to python_target, with fixed commands, bounded
    waits, and no shell; the fallback test verifies source isn't executed.
    """
    if not isinstance(command, ast.List):
        return False
    args = command.elts
    flags = {kw.arg: kw.value for kw in node.keywords}
    timeout = flags.get('timeout')
    if ('shell' in flags or not isinstance(timeout, ast.Constant)
            or not isinstance(timeout.value, int) or not 0 < timeout.value <= 10):
        return False
    def literal(value):
        return value.value if isinstance(value, ast.Constant) else None
    if [literal(a) for a in args[:5]] == ['uv', 'python', 'find', '--no-project', '--no-python-downloads']:
        return len(args) == 6
    return (len(args) in (5, 6)
            and ast.unparse(args[0]) in ('executable', 'self.executable')
            and [literal(a) for a in args[1:4]] == ['-I', '-S', '-c']
            and (isinstance(args[4], ast.Constant) or ast.unparse(args[4]) == '_PARSE'))


def test_process_launches_outside_isolated_runners_are_git_or_docker():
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
            if (path.relative_to(root) == Path('python_target.py') and module == 'subprocess'
                    and method == 'run' and _isolated_target_validator(node, command)):
                continue
            if isinstance(command, (ast.List, ast.Tuple)) and command.elts:
                binary = command.elts[0]
                if (isinstance(binary, ast.Constant) and binary.value in ("git", "docker")
                        and not any(kw.arg == "shell" and ast.unparse(kw.value) != "False"
                                    for kw in node.keywords)):
                    continue
            violations.append(f"{path.relative_to(root)}:{node.lineno}: {name}")
    assert not violations, "\n".join(violations)
