"""`nimrod install` must wire the official Antigravity CLI too.

Hooks go into the CLI's own settings.json (same schema as Claude Code's) and the
recall server is registered through `agy mcp add`, so there is no file format to
guess for MCP.
"""

import json

from nimrod import install


def _settings(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return install.agy_settings_path()


def test_agy_settings_path_follows_xdg(tmp_path, monkeypatch):
    assert _settings(tmp_path, monkeypatch) == (
        tmp_path / "config" / "antigravity" / "antigravity-cli" / "settings.json"
    )


def test_merge_hooks_writes_agy_settings(tmp_path, monkeypatch):
    path = _settings(tmp_path, monkeypatch)
    script = tmp_path / "hooks" / "nimrod-hook.sh"
    install._merge_hooks_json(path, script, "agy", dry=False)

    data = json.loads(path.read_text(encoding="utf-8"))
    commands = [
        handler["command"]
        for event in ("SessionStart", "SessionEnd", "UserPromptSubmit")
        for group in data["hooks"][event]
        for handler in group["hooks"]
    ]
    assert len(commands) == 3
    assert all(entry.endswith("agy") for entry in commands)

    # Re-running must update in place, never duplicate a handler.
    install._merge_hooks_json(path, script, "agy", dry=False)
    again = json.loads(path.read_text(encoding="utf-8"))
    handler_count = sum(
        len(group["hooks"])
        for event in ("SessionStart", "SessionEnd", "UserPromptSubmit")
        for group in again["hooks"][event]
    )
    assert handler_count == 3


def test_merge_keeps_existing_agy_settings(tmp_path, monkeypatch):
    path = _settings(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"theme": "dark", "hooks": {"SessionEnd": []}}), encoding="utf-8")

    install._merge_hooks_json(path, tmp_path / "hook.sh", "agy", dry=False)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    assert data["hooks"]["SessionStart"]


def test_install_agy_mcp_is_idempotent(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(install.shutil, "which", lambda name: "/usr/bin/agy" if name == "agy" else None)
    monkeypatch.setattr(install, "_run", lambda cmd, dry: calls.append(cmd))

    install.install_agy_mcp("/opt/nimrod", dry=False)
    install.install_agy_mcp("/opt/nimrod", dry=False)

    assert calls[0] == ["agy", "mcp", "remove", "nimrod"]
    assert calls[1] == ["agy", "mcp", "add", "nimrod", "/opt/nimrod", "serve"]
    assert calls.count(["agy", "mcp", "add", "nimrod", "/opt/nimrod", "serve"]) == 2


def test_install_agy_mcp_skips_without_the_cli(monkeypatch, capsys):
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    calls = []
    monkeypatch.setattr(install, "_run", lambda cmd, dry: calls.append(cmd))

    install.install_agy_mcp("/opt/nimrod", dry=False)

    assert calls == []
    assert "agy not found" in capsys.readouterr().err
