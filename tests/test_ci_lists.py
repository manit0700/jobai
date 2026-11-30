"""The CI exclusion lists (scripts/cloud_test/*.txt) name only things that exist.

pytest silently ignores an --ignore path or a --deselect id that matches nothing, so a renamed test would quietly start running in CI
(evidence-dependent files) or a deleted one would leave a dead entry. This keeps both lists honest."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LISTS = ROOT / "scripts" / "cloud_test"


def entries(name: str) -> list[str]:
    p = LISTS / name
    if not p.exists():
        return []
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")]


@pytest.mark.parametrize("entry", entries("local_only.txt"))
def test_local_only_entry_is_an_existing_test_file(entry):
    assert "::" not in entry, "local_only.txt takes whole files (--ignore); single tests go in cloud_deselect.txt"
    assert (ROOT / entry).is_file(), f"{entry} does not exist"


@pytest.mark.parametrize("entry", entries("cloud_deselect.txt"))
def test_cloud_deselect_entry_is_an_existing_test(entry):
    file, _, rest = entry.partition("::")
    assert rest, f"{entry}: expected path::test_name"
    path = ROOT / file
    assert path.is_file(), f"{file} does not exist"
    name = rest.split("::")[-1].split("[")[0]
    defs = {n.name for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert name in defs, f"{entry}: no test named {name} in {file}"
