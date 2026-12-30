"""Exercise the validator CLI against synthetic repositories only."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_pipeline.py"
BASE = {
    "number": 1,
    "condition": "A value is retained.",
    "status": "built",
    "repo": "finder",
    "function": "core/example.py:Store.keep",
    "test": "tests/test_values.py::test_keep",
    "real_check": "Compare a sample before and after.",
}
SOURCE = """
class Store:
    async def keep(self, value):
        return value
"""
TESTS = """
from pathlib import Path
import pytest

with Path('collections').open('a') as stream:
    stream.write('collected\\n')

@pytest.mark.parametrize('value', [0, 1])
def test_keep(value):
    assert value >= 0

def test_other():
    pass

def test_keep_extra():
    raise AssertionError('unselected')

@pytest.fixture
def cleanup():
    yield
    raise RuntimeError('teardown')
"""


@pytest.fixture
def scratch(tmp_path):
    for repo in ("finder", "eater"):
        root = tmp_path / repo
        (root / "core").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "core/example.py").write_text(SOURCE)
        (root / "tests/test_values.py").write_text(TESTS)
    (tmp_path / "eater/conftest.py").write_text("raise RuntimeError('must be disabled')")
    return tmp_path


def run(root, rows):
    path = root / "conditions.json"
    path.write_text(json.dumps({"conditions": rows}))
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--finder", str(root / "finder"),
         "--eater", str(root / "eater"), "--conditions", str(path)],
        capture_output=True, text=True, cwd=root, timeout=30,
    )
    assert "Traceback" not in result.stderr
    return result.returncode, result.stdout


def test_groups_exact_nodes_and_reports_manual_scope(scratch):
    rows = [
        BASE,
        dict(BASE, number=2, test="tests/test_values.py::test_other"),
        dict(BASE, number=3, repo="eater"),
        dict(BASE, number=4, status="not built", function=None, test=None),
        dict(BASE, number=5),
    ]
    code, output = run(scratch, rows)
    assert code == 0, output
    for number in (1, 2, 3, 5):
        assert f"{number}. met" in output
    assert "4. not built" in output
    assert "real_check instructions were not run" in output
    for repo in ("finder", "eater"):
        assert (scratch / repo / "collections").read_text().splitlines() == ["collected"]


@pytest.mark.parametrize("number, change, reason", [
    (1, "missing function", "function not found"),
    (2, "missing test", "test not collected"),
    (3, "skipped parameter", "test case skipped"),
    (4, "failed parameter", "test case failed"),
    (5, "teardown error", "test case failed"),
])
def test_five_independent_breaks(scratch, number, change, reason):
    rows = [dict(BASE, number=i, test=f"tests/test_values.py::test_case_{i}")
            for i in range(1, 6)]
    tests = TESTS + "".join(
        f"\n@pytest.mark.parametrize('value', [0, 1])\n"
        f"def test_case_{i}(value):\n    assert value >= 0\n"
        for i in range(1, 6)
    )
    path = scratch / "finder/tests/test_values.py"
    path.write_text(tests)
    assert run(scratch, rows)[0] == 0
    row = rows[number - 1]
    if change == "missing function":
        row["function"] = "core/example.py:Other.keep"
    elif change == "missing test":
        row["test"] = "tests/test_values.py::test_absent"
    elif change == "skipped parameter":
        tests = tests.replace("test_case_3(value):", "test_case_3(value):\n    if value: pytest.skip()")
    elif change == "failed parameter":
        tests = tests.replace("test_case_4(value):", "test_case_4(value):\n    assert value == 0")
    elif change == "teardown error":
        tests = tests.replace("def test_case_5(value)", "def test_case_5(value, cleanup)")
    path.write_text(tests)
    code, output = run(scratch, rows)
    assert code == 1, output
    assert f"{number}. not met ({reason})" in output
    assert output.count(". met") == 4


def test_schema_pointer_and_pythonpath(scratch, monkeypatch):
    schema = "contracts/example/schemas/value.v1.schema.json"
    path = scratch / "eater" / schema
    path.parent.mkdir(parents=True)
    path.write_text('{"properties": {"count": {"type": "integer"}}}')
    (scratch / "extra").mkdir()
    (scratch / "extra/example_dependency.py").write_text("VALUE = 1")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        filter(None, [str(scratch / "extra"), os.getenv("PYTHONPATH")])
    ))
    (scratch / "eater/tests/test_values.py").write_text("import example_dependency\n" + TESTS)
    row = dict(BASE, repo="eater", function=schema + "#/properties/count")
    code, output = run(scratch, [
        row,
        dict(row, number=2, function=schema + "#/properties/missing"),
        dict(row, number=3, function="../" + schema + "#/properties/count"),
    ])
    assert code == 1, output
    assert "1. met" in output
    assert "2. not met (schema rule not found)" in output
    assert "3. not met (invalid schema file name)" in output


def test_rejects_bad_bindings_without_running_pytest(scratch):
    (scratch / "finder/tests/link.py").symlink_to(scratch / "eater/tests/test_values.py")
    invalid = [
        {"status": "not built"},
        {"status": "unknown"},
        {"function": "core/example.py:Store"},
        {"function": "../eater/core/example.py:Store.keep"},
        {"function": "core/missing.py:Store.keep"},
        {"test": "tests/test_values.py::test_keep[0]"},
        {"test": "tests/test_values.py::test_keep --help"},
        {"test": "tests/link.py::test_keep"},
        {"test": "tests/missing.py::test_keep"},
        {"test": "--version"},
        {"test": []},
        {"repo": "unknown"},
        {"real_check": " "},
    ]
    rows = [dict(BASE, number=i, **item) for i, item in enumerate(invalid, 1)]
    code, output = run(scratch, rows)
    assert code == 1 and output.count(". not met") == len(rows), output
    assert not (scratch / "finder/collections").exists()


@pytest.mark.parametrize("rows", [[], [None], [BASE, BASE], [dict(BASE, number=True)]])
def test_invalid_inventory_fails_closed(scratch, rows):
    assert run(scratch, rows)[0] == 2


def test_collection_error_fails_closed(scratch):
    (scratch / "finder/tests/test_values.py").write_text("raise RuntimeError('cannot collect')")
    code, output = run(scratch, [BASE])
    assert code == 1 and "1. not met" in output
