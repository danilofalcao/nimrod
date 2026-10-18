import json
import os

from nimrod import install
from nimrod.install import install_opencode_plugin


def _render(tmp_path, monkeypatch, major):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NIMROD_OPENCODE_MAJOR", str(major))
    target = install_opencode_plugin("/opt/nimrod", dry=False)
    return target, target.read_text(encoding="utf-8")


def test_v2_template_is_default_export_definition(tmp_path, monkeypatch):
    target, text = _render(tmp_path, monkeypatch, 2)
    assert target.name == "nimrod-context.js"
    assert "__NIMROD_BIN__" not in text
    assert "/opt/nimrod" in text
    # OpenCode 2 requires a default export with an id and a setup function.
    assert "export default" in text
    assert "id: \"nimrod.context\"" in text
    assert "async setup(ctx)" in text
    assert 'session.hook("context"' in text
    # The V1 hook key must not leak into the V2 template.
    assert "experimental.chat.system.transform" not in text


def test_v1_template_for_opencode_1(tmp_path, monkeypatch):
    _, text = _render(tmp_path, monkeypatch, 1)
    assert "experimental.chat.system.transform" in text
    assert "async setup(ctx)" not in text


def test_version_detection_parses_binary_output(tmp_path, monkeypatch):
    monkeypatch.delenv("NIMROD_OPENCODE_MAJOR", raising=False)
    fake = tmp_path / "bin" / "opencode"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\necho 2.0.32\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    assert install._opencode_major() == 2


def test_missing_binary_falls_back_to_v1(tmp_path, monkeypatch):
    monkeypatch.delenv("NIMROD_OPENCODE_MAJOR", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert install._opencode_major() == 1
