"""Check condition bindings and run their tests in trusted local checkouts.

A met condition has a declared function or schema rule and passing tests. The real_check field
describes a separate manual exercise. This command never performs that exercise.
"""

import argparse
import ast
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


# This module doubles as a pytest plugin in the child process. Select by exact
# node ID after collection so a missing test doesn't prevent its peers running.
_cases = {}
_passed = ["setup", "call", "teardown"]


def pytest_configure(config):
    names = json.loads(Path(os.environ["PIPELINE_REQUEST"]).read_text(encoding="utf-8"))
    _cases.update({name: {} for name in names})


def _base(nodeid):
    return nodeid.partition("[")[0]


def pytest_collection_modifyitems(items):
    items[:] = [item for item in items if _base(item.nodeid) in _cases]
    for item in items:
        _cases[_base(item.nodeid)][item.nodeid] = []


def pytest_deselected(items):
    for item in items:
        if _base(item.nodeid) in _cases:
            _cases[_base(item.nodeid)][item.nodeid] = ["deselected"]


def pytest_runtest_logreport(report):
    cases = _cases.get(_base(report.nodeid), {})
    if report.nodeid in cases:
        outcome = "unexpected pass" if hasattr(report, "wasxfail") and report.passed else report.outcome
        cases[report.nodeid].append(report.when if outcome == "passed" else outcome)


def _problem(cases):
    if not cases:
        return "test not collected"
    for phases in cases.values():
        if phases != _passed:
            reason = next((p for p in phases if p not in _passed), "incomplete")
            return f"test case {reason}"
    return None


def pytest_sessionfinish(session):
    results = {name: _problem(cases) for name, cases in _cases.items()}
    Path(os.environ["PIPELINE_RESULT"]).write_text(json.dumps(results), encoding="utf-8")


def run_tests(repo, root, names):
    with tempfile.TemporaryDirectory() as tmp:
        request = Path(tmp) / "request.json"
        result = Path(tmp) / "result.json"
        request.write_text(json.dumps(sorted(names)), encoding="utf-8")
        env = os.environ.copy()
        env.pop("PYTEST_ADDOPTS", None)
        env.pop("PYTEST_PLUGINS", None)
        paths = [str(Path(__file__).resolve().parent)]
        if env.get("PYTHONPATH"):
            paths.append(env["PYTHONPATH"])
        env.update(PIPELINE_REQUEST=str(request), PIPELINE_RESULT=str(result),
                   PYTHONPATH=os.pathsep.join(paths))
        command = [
            sys.executable, "-B", "-m", "pytest", "-p", "validate_pipeline",
            "-p", "no:cacheprovider", "--rootdir=.", "--confcutdir=.", "-o", "addopts=",
        ]
        if repo == "eater":
            command.append("--noconftest")
        # Only validated relative file names reach pytest. No arbitrary flags.
        command.extend(sorted({name.split("::")[0] for name in names}))
        process = subprocess.run(command, cwd=root, env=env, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        if process.returncode in (0, 1, 5) and result.is_file():
            results = json.loads(result.read_text(encoding="utf-8"))
            if (isinstance(results, dict) and results.keys() == names
                    and all(v is None or (type(v) is str and v) for v in results.values())
                    and (not process.returncode or any(results.values()))):
                return results
        return dict.fromkeys(names, f"pytest could not verify tests (exit {process.returncode})")


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def load_conditions(path):
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    rows = data.get("conditions") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty conditions list")
    numbers = set()
    for row in rows:
        number = row.get("number") if isinstance(row, dict) else None
        if type(number) is not int or number < 1 or number in numbers:
            raise ValueError("expected unique positive condition numbers")
        numbers.add(number)
    return rows


def _local_file(root, path):
    source = (root / path).resolve(strict=True)
    if not source.is_relative_to(root) or not source.is_file():
        raise ValueError("invalid source location")
    return source


def _python_file(root, path):
    if not re.fullmatch(r"(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", path):
        raise ValueError("invalid file name")
    return _local_file(root, path)


def _check_schema_rule(root, binding):
    path, _, pointer = binding.partition("#")
    if not re.fullmatch(r"contracts/(?:[\w-]+/)*(?:[\w-]+\.)+schema\.json", path):
        raise ValueError("invalid schema file name")
    if not re.fullmatch(r"(?:/[\w.$-]+)+", pointer):
        raise ValueError("invalid schema pointer")
    rule = json.loads(_local_file(root, path).read_text(encoding="utf-8"),
                      object_pairs_hook=_unique_keys)
    for key in pointer[1:].split("/"):
        if not isinstance(rule, dict) or key not in rule:
            raise ValueError("schema rule not found")
        rule = rule[key]


def _function_exists(source, name):
    scope = ast.parse(source.read_bytes())
    parts = name.split(".")
    for part in parts:
        definitions = [node for node in scope.body if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ) and node.name == part]
        if not definitions:
            return False
        scope = definitions[-1]
    return isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))


def _binding(row, roots):
    for key in ("condition", "real_check"):
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError("missing description or manual check")
    repo = row.get("repo")
    if repo not in ("finder", "eater"):
        raise ValueError("unknown repository")
    if row.get("status") == "not built":
        if "function" not in row or "test" not in row or row["function"] is not None or row["test"] is not None:
            raise ValueError("unbuilt condition must have null bindings")
        return None
    if row.get("status") != "built":
        raise ValueError("invalid status")
    function, test = row.get("function"), row.get("test")
    if not isinstance(function, str) or not isinstance(test, str):
        raise ValueError("missing binding")
    if "#" in function:
        _check_schema_rule(roots[repo], function)
    else:
        path, _, name = function.partition(":")
        if not _function_exists(_python_file(roots[repo], path), name):
            raise ValueError("function not found")
    path, _, name = test.partition("::")
    if not path.startswith("tests/") or not re.fullmatch(r"(?:[A-Za-z_]\w*::)?test_\w+", name):
        raise ValueError("invalid test node")
    _python_file(roots[repo], path)
    return test


def validate(rows, roots):
    problems = {}
    requests = defaultdict(set)
    for row in rows:
        try:
            test = _binding(row, roots)
            if test:
                requests[row["repo"]].add(test)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            problems[row["number"]] = str(exc) if type(exc) is ValueError else "missing or invalid file"

    results = {repo: run_tests(repo, roots[repo], names) for repo, names in requests.items()}
    for row in rows:
        number = row["number"]
        problem = problems.get(number)
        if not problem and row["status"] == "built":
            problem = results[row["repo"]][row["test"]]
        if problem:
            problems[number] = problem
            status = f"not met ({problem})"
        else:
            status = "met" if row["status"] == "built" else "not built"
        print(f"{number}. {status} — {row.get('condition', '')}")
    print("Automatic checks only. Manual real_check instructions were not run.")
    return int(bool(problems))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("conditions", "finder", "eater"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        rows = load_conditions(args.conditions)
        roots = {"finder": args.finder.resolve(strict=True), "eater": args.eater.resolve(strict=True)}
        if not all(path.is_dir() for path in roots.values()):
            raise ValueError("expected local repository directories")
        return validate(rows, roots)
    except (OSError, ValueError, RuntimeError):
        print("Invalid conditions, repository roots or pytest output.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
