import os
import py_compile
import subprocess
import sys

import pytest

from freefall.engine.coding import CodingEngine
from freefall.engine.security import AuthorizationGuard, PermissionPolicy


@pytest.mark.parametrize("method", ["write_file", "edit_file", "apply_patch"])
def test_edit_invalidates_stale_bytecode(tmp_path, method):
    path = tmp_path / "subject.py"
    path.write_text("value = 1\n", encoding="utf-8")
    stamp = path.stat().st_mtime_ns
    py_compile.compile(str(path), doraise=True)
    engine = CodingEngine(AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_fs_write=True)))
    if method == "write_file":
        engine.write_file("subject.py", "value = 2\n")
    elif method == "edit_file":
        engine.edit_file("subject.py", "value = 1", "value = 2")
    else:
        engine.apply_patch("subject.py", [{"target": "value = 1", "replacement": "value = 2"}])
    os.utime(path, ns=(stamp, stamp))
    result = subprocess.check_output([sys.executable, "-c", "import subject; print(subject.value)"], cwd=tmp_path, text=True)
    assert result.strip() == "2"

def test_append_invalidates_only_matching_bytecode(tmp_path):
    path = tmp_path / "subject.py"
    path.write_text("value = 1\n", encoding="utf-8")
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    plain = cache / "subject.cpython-312.pyc"
    opt = cache / "subject.cpython-312.opt-1.pyc"
    other = cache / "subject_extra.cpython-312.pyc"
    plain.write_bytes(b"old")
    opt.write_bytes(b"old")
    other.write_bytes(b"keep")
    engine = CodingEngine(AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_fs_write=True)))
    engine.append_file("subject.py", "# appended\n")
    assert not plain.exists()
    assert not opt.exists()
    assert other.read_bytes() == b"keep"