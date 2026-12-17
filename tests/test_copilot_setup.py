"""copilot-setup: workspace vs --global (VS Code user profile), MCP config merging."""

from __future__ import annotations

import json
import shutil

import pytest
from typer.testing import CliRunner

from ng_migrator.cli import app, merge_mcp_config

GIT = "https://github.com/example/ng-migrator"
runner = CliRunner()


@pytest.fixture(autouse=True)
def _copilot_home(tmp_path, monkeypatch):
    """Keep --global from touching the real ~/.copilot."""
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))


def _setup(*args: str):
    result = runner.invoke(app, ["copilot-setup", "--source", "git", "--git-url", GIT, *args])
    assert result.exit_code == 0, result.output
    return result


def test_workspace_mode_writes_three_files(tmp_path):
    _setup("--workspace", str(tmp_path))
    assert (tmp_path / ".github/agents/ng-migrator.agent.md").exists()
    assert json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["ng-migrator"]["command"] == "uvx"
    assert "ng-migrator" in json.loads((tmp_path / ".vscode/mcp.json").read_text())["servers"]


def test_global_mode_writes_user_profile_only(tmp_path):
    profile, ws = tmp_path / "User", tmp_path / "ws"
    ws.mkdir()
    _setup("--global", "--user-dir", str(profile), "--workspace", str(ws))
    agent = (profile / "prompts/ng-migrator.agent.md").read_text()
    assert "name: ng-migrator" in agent and f"git+{GIT}" in agent
    # Copilot agent-host sessions read user agents from ~/.copilot/agents, not the profile.
    assert (tmp_path / "copilot-home/agents/ng-migrator.agent.md").read_text() == agent
    server = json.loads((profile / "mcp.json").read_text())["servers"]["ng-migrator"]
    assert server["args"] == ["--from", f"git+{GIT}", "ng-migrator", "mcp"]
    assert server["command"] == (shutil.which("uvx") or "uvx")
    assert not any(ws.iterdir())


def test_global_keeps_other_servers_and_respects_force(tmp_path):
    profile = tmp_path / "User"
    profile.mkdir()
    (profile / "mcp.json").write_text(json.dumps({"servers": {"other": {"command": "x"}}, "inputs": []}))
    (profile / "prompts").mkdir()
    (profile / "prompts/ng-migrator.agent.md").write_text("custom")
    _setup("--global", "--user-dir", str(profile))
    data = json.loads((profile / "mcp.json").read_text())
    assert set(data["servers"]) == {"other", "ng-migrator"} and data["inputs"] == []
    assert (profile / "prompts/ng-migrator.agent.md").read_text() == "custom"
    _setup("--global", "--user-dir", str(profile), "--force")
    assert (profile / "prompts/ng-migrator.agent.md").read_text() != "custom"


def test_merge_jsonc_backs_up_comments(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{\n  // my servers\n  "servers": {"other": {"command": "x"},},\n}\n')
    backup = merge_mcp_config(path, "servers", {"command": "uvx"})
    assert backup == tmp_path / "mcp.json.bak" and "// my servers" in backup.read_text()
    assert set(json.loads(path.read_text())["servers"]) == {"other", "ng-migrator"}


def test_merge_plain_json_makes_no_backup(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"servers": {}}')
    assert merge_mcp_config(path, "servers", {"command": "uvx"}) is None
    assert merge_mcp_config(tmp_path / "new.json", "servers", {"command": "uvx"}) is None


def test_global_uses_absolute_uvx_when_found(tmp_path, monkeypatch):
    import ng_migrator.cli as cli

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/opt/tools/uvx" if name == "uvx" else None)
    _setup("--global", "--user-dir", str(tmp_path / "User"))
    assert json.loads((tmp_path / "User/mcp.json").read_text())["servers"]["ng-migrator"]["command"] == "/opt/tools/uvx"
    ws = tmp_path / "ws"
    ws.mkdir()
    _setup("--workspace", str(ws))
    assert json.loads((ws / ".vscode/mcp.json").read_text())["servers"]["ng-migrator"]["command"] == "uvx"
