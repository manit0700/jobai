"""Every text-mode file read or write in src/ and scripts/ names its encoding.

Without encoding=, Python uses the locale code page: cp1252 on most Windows installs (UTF-8 only in UTF-8 mode, PYTHONUTF8=1, which CI sets
but users do not). The dashboard HTML, the bundled data and pdftotext output are UTF-8, so a missing encoding= is a crash or mojibake on Windows.
The same holds for subprocess.run(..., text=True): its output is decoded with the locale code page unless encoding= is given."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEXT_METHODS = {"read_text", "write_text"}
NOT_FILE_OPEN = {"os", "zipfile", "z", "tarfile", "gzip", "webbrowser"}        # os.open(fd), zipfile.open(member), ... are not text opens


def _mode(call: ast.Call, pos: int):
    m = call.args[pos].value if len(call.args) > pos and isinstance(call.args[pos], ast.Constant) else None
    for k in call.keywords:
        if k.arg == "mode" and isinstance(k.value, ast.Constant):
            m = k.value.value
    return m


def missing_encoding(path: Path) -> list[str]:
    out = []
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
        if not isinstance(n, ast.Call):
            continue
        kw = {k.arg for k in n.keywords}
        if "encoding" in kw or None in kw:                                     # None: **kwargs, cannot tell
            continue
        f = n.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name == "open" and not (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in NOT_FILE_OPEN):
            m = _mode(n, 0 if isinstance(f, ast.Attribute) else 1)             # Path.open(mode) / open(file, mode)
            if not (isinstance(m, str) and "b" in m):
                out.append(f"{path.relative_to(ROOT)}:{n.lineno} open() without encoding=")
        elif name in TEXT_METHODS:
            out.append(f"{path.relative_to(ROOT)}:{n.lineno} {name}() without encoding=")
        elif name == "fdopen" and not (isinstance(_mode(n, 1), str) and "b" in _mode(n, 1)):
            out.append(f"{path.relative_to(ROOT)}:{n.lineno} fdopen() without encoding=")
        elif name in ("run", "check_output", "Popen") and ({"text", "universal_newlines"} & kw):
            out.append(f"{path.relative_to(ROOT)}:{n.lineno} subprocess {name}(text=True) without encoding=")
    return out


@pytest.mark.parametrize("folder", ["src", "scripts", "release/overlay"])    # the overlay replaces files in the public copy
def test_text_io_names_its_encoding(folder):
    bad = [b for p in sorted((ROOT / folder).rglob("*.py")) for b in missing_encoding(p)]
    assert not bad, "pass encoding=\"utf-8\" (Windows defaults to the cp1252 code page):\n" + "\n".join(bad)


def test_bundled_text_files_are_utf8():
    """The files read above really are UTF-8 (so encoding="utf-8" is the right value, not just a consistent one)."""
    for p in sorted((ROOT / "src" / "jobai").rglob("*")):
        if p.is_file() and p.suffix in (".html", ".json", ".tex", ".yml", ".yaml", ".txt", ".md"):
            p.read_bytes().decode("utf-8")
