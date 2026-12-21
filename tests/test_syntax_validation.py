import shutil

import pytest

from freefall.engine.coding import CodingEngine
from freefall.engine.security import AuthorizationGuard, PermissionPolicy


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_node_accepts_brace_in_comment(tmp_path):
    path = tmp_path / "valid.js"
    path.write_text("// " + chr(123) + "\n", encoding="utf-8")
    engine = CodingEngine(AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_fs_read=True, allow_terminal=True)))
    ok, detail = engine.validate_syntax(path)
    assert ok, detail

@pytest.mark.parametrize("suffix", [".js", ".mjs", ".ts", ".tsx", ".jsx", ".css"])
def test_missing_parser_does_not_claim_syntax_ok(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    path = tmp_path / ("invalid" + suffix)
    path.write_text("const x = ;\n", encoding="utf-8")
    engine = CodingEngine(AuthorizationGuard(PermissionPolicy(workspace_root=tmp_path, allow_fs_read=True)))
    ok, detail = engine.validate_syntax(path)
    assert not ok
    assert "unavailable" in detail.lower()

