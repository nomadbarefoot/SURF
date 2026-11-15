"""surf-mcp install: agent detection and config merging (no real agent CLIs)."""

import json
import tomllib

import pytest
import yaml

from cli import agent_install as ai


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(ai.shutil, "which", lambda name: None)  # no agent CLIs
    return tmp_path


@pytest.fixture
def spec():
    return ai.build_spec(profile="web,browse", mode="uvx", env={"K": "v"})


def _run(spec, keys, **kw):
    clients, explicit = ai.select_clients(keys)
    return {r.client: r for r in ai.install(spec, clients, explicit=explicit, **kw)}


def test_uvx_spec_and_extras():
    plain = ai.build_spec(mode="uvx")
    assert plain.argv == ["uvx", "--from", ai.DEFAULT_SOURCE, "surf-mcp", "--profile", "web"]
    extra = ai.build_spec(mode="uvx", extras="all")
    assert extra.args[1] == f"surf-web[all] @ {ai.DEFAULT_SOURCE}"


def test_local_spec_points_at_checkout():
    local = ai.build_spec(mode="local", profile="all")
    assert local.args[-3:] == ["mcp", "--profile", "all"]
    assert local.args[0].endswith("surfctl.py")


def test_detected_only_by_default(home, spec):
    (home / ".cursor").mkdir()
    results = _run(spec, None)
    assert results["Cursor"].status == "installed"
    assert results["Windsurf"].status == "absent"
    assert results["Claude Code"].status == "absent"


def test_json_merge_preserves_other_servers_and_backs_up(home, spec):
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    assert _run(spec, "cursor")["Cursor"].status == "installed"
    data = json.loads(path.read_text())
    assert set(data["mcpServers"]) == {"other", "surf"}
    assert data["keep"] == 1
    assert data["mcpServers"]["surf"] == {"command": "uvx", "args": spec.args, "env": {"K": "v"}}
    assert json.loads((path.parent / "mcp.json.surf-backup").read_text())["mcpServers"] == {"other": {"command": "x"}}


def test_existing_entry_needs_force(home, spec):
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"mcpServers": {"surf": {"command": "old"}}}))
    assert _run(spec, "cursor")["Cursor"].status == "exists"
    assert json.loads(path.read_text())["mcpServers"]["surf"] == {"command": "old"}
    assert _run(spec, "cursor", force=True)["Cursor"].status == "installed"
    assert json.loads(path.read_text())["mcpServers"]["surf"]["command"] == "uvx"


def test_dry_run_writes_nothing(home, spec):
    result = _run(spec, "cursor,gemini", dry_run=True)
    assert {r.status for r in result.values()} == {"planned"}
    assert not (home / ".cursor").exists() and not (home / ".gemini").exists()


def test_jsonc_config_falls_back_to_snippet(home, spec):
    path = ai.VSCode().path()
    path.parent.mkdir(parents=True)
    original = '{\n  // comment\n  "servers": {}\n}\n'
    path.write_text(original)
    result = _run(spec, "vscode")["VS Code (Copilot agent mode)"]
    assert result.status == "manual"
    assert '"type": "stdio"' in result.snippet
    assert path.read_text() == original


def test_client_specific_shapes(home, spec):
    _run(spec, "vscode,opencode,claude-desktop,windsurf,gemini")
    vscode = json.loads(ai.VSCode().path().read_text())["servers"]["surf"]
    assert vscode["type"] == "stdio" and vscode["command"] == "uvx"
    opencode = json.loads(ai.OpenCode().path().read_text())["mcp"]["surf"]
    assert opencode == {"type": "local", "command": spec.argv, "enabled": True, "environment": {"K": "v"}}
    for client in (ai.ClaudeDesktop(), ai.Windsurf(), ai.Gemini()):
        assert json.loads(client.path().read_text())["mcpServers"]["surf"]["args"] == spec.args


def test_hermes_yaml_insert_keeps_comments_and_servers(home, spec):
    path = home / ".hermes" / "config.yaml"
    path.parent.mkdir()
    path.write_text(
        "# top comment\nmodel: m  # inline\n\nmcp_servers:\n    github:\n        command: npx\n\nother: 1\n"
    )
    assert _run(spec, "hermes")["Hermes Agent"].status == "installed"
    text = path.read_text()
    assert "# top comment" in text and "# inline" in text
    data = yaml.safe_load(text)
    assert set(data["mcp_servers"]) == {"github", "surf"}
    assert data["mcp_servers"]["surf"] == {"command": "uvx", "args": spec.args, "env": {"K": "v"}}
    assert data["other"] == 1
    assert _run(spec, "hermes")["Hermes Agent"].status == "exists"


def test_hermes_creates_section_when_missing(home, spec):
    path = home / ".hermes" / "config.yaml"
    path.parent.mkdir()
    path.write_text("model: m\n")
    _run(spec, "hermes")
    assert yaml.safe_load(path.read_text())["mcp_servers"]["surf"]["command"] == "uvx"


def test_codex_without_cli_appends_valid_toml(home, spec):
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text('model = "gpt-5"\n')
    assert _run(spec, "codex")["Codex CLI"].status == "installed"
    data = tomllib.loads(path.read_text())
    assert data["model"] == "gpt-5"
    assert data["mcp_servers"]["surf"] == {"command": "uvx", "args": spec.args, "env": {"K": "v"}}
    assert _run(spec, "codex")["Codex CLI"].status == "exists"


def test_uninstall_json(home, spec):
    _run(spec, "cursor")
    clients, explicit = ai.select_clients("cursor")
    [result] = ai.uninstall(spec, clients, explicit=explicit)
    assert result.status == "removed"
    assert "surf" not in json.loads(ai.Cursor().path().read_text())["mcpServers"]


def test_select_clients_validation():
    assert len(ai.select_clients("all")[0]) == len(ai.CLIENTS)
    with pytest.raises(ValueError, match="unknown client"):
        ai.select_clients("cursor,nope")


def test_update_refreshes_the_spec_agents_launch():
    full, bare = ai.update_commands(mode="uvx", extras="all")
    assert full == ["uvx", "--refresh", "--from", f"surf-web[all] @ {ai.DEFAULT_SOURCE}", "surf-mcp", "--help"]
    assert bare == ["uvx", "--refresh", "--from", ai.DEFAULT_SOURCE, "surf-mcp", "--help"]
    assert ai.update_commands(mode="uvx", extras="") == [bare]


def test_update_local_upgrades_fast_moving_deps():
    [command] = ai.update_commands(mode="local")
    assert "--upgrade" in command and command[-1] == "yt-dlp[default,deno]"


def test_claude_code_cli_argument_order(monkeypatch, spec):
    calls = []
    client = ai.ClaudeCode()
    monkeypatch.setattr(client, "_run", lambda args: calls.append(args) or type("P", (), {"returncode": 0})())
    client.add(spec)
    args = calls[0]
    # -e is variadic in the Claude CLI, so the name must precede it.
    assert args[:5] == ["mcp", "add", "-s", "user", "surf"]
    assert args[5:7] == ["-e", "K=v"]
    assert args[7] == "--" and args[8:] == spec.argv


def test_force_failed_json_add_preserves_original(home, spec, monkeypatch):
    client = ai.Cursor()
    client.add(spec)
    original = client.path().read_text()
    monkeypatch.setattr(client, "add", lambda spec: (_ for _ in ()).throw(RuntimeError("failed add")))
    [result] = ai.install(spec, [client], explicit=True, force=True)
    assert result.status == "failed"
    assert client.path().read_text() == original


@pytest.mark.parametrize("client_class", [ai.ClaudeCode, ai.Codex])
def test_force_failed_cli_add_restores_snapshot(home, spec, monkeypatch, client_class):
    client = client_class()
    path = client.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = ('[mcp_servers.surf]\ncommand = "old"\n' if client_class is ai.Codex
                else '{"mcpServers": {"surf": {"command": "old"}}}\n')
    path.write_text(original)
    monkeypatch.setattr(ai.shutil, "which", lambda name: "/fake/cli")
    def remove(spec):
        path.write_text("")
        return True
    monkeypatch.setattr(client, "remove", remove)
    monkeypatch.setattr(client, "add", lambda spec: (_ for _ in ()).throw(RuntimeError("failed add")))
    [result] = ai.install(spec, [client], explicit=True, force=True)
    assert result.status == "failed"
    assert path.read_text() == original


@pytest.mark.parametrize("name", ["surf.web", 'surf."quoted"', "surf"])
def test_codex_name_round_trip_and_force(home, name):
    spec = ai.ServerSpec(name, "old", [], {"DOTTED.KEY": "v"})
    assert _run(spec, "codex")["Codex CLI"].status == "installed"
    assert _run(spec, "codex")["Codex CLI"].status == "exists"
    spec.command = "new"
    assert _run(spec, "codex", force=True)["Codex CLI"].status == "installed"
    data = tomllib.loads(ai.Codex().path().read_text())
    assert data["mcp_servers"][name] == {"command": "new", "args": [], "env": spec.env}


def test_hermes_force_and_remove(home, spec):
    client = ai.Hermes()
    client.path().parent.mkdir()
    client.path().write_text('# keep\nmodel: m\nmcp_servers:\n  surf:\n    command: old\n  other:\n    command: other\nnext: 1\n')
    assert _run(spec, "hermes", force=True)["Hermes Agent"].status == "installed"
    data = yaml.safe_load(client.path().read_text())
    assert data["mcp_servers"]["surf"]["command"] == spec.command
    assert data["mcp_servers"]["other"]["command"] == "other"
    assert client.remove(spec)
    assert "surf" not in yaml.safe_load(client.path().read_text())["mcp_servers"]
    assert "# keep" in client.path().read_text()


def test_hermes_complex_removal_is_manual(home, spec):
    client = ai.Hermes()
    client.path().parent.mkdir()
    original = 'mcp_servers: {surf: {command: old}}\n'
    client.path().write_text(original)
    with pytest.raises(ai.UnsafeConfig):
        client.remove(spec)
    assert client.path().read_text() == original


def test_manual_uninstall_exit_code(home):
    from types import SimpleNamespace
    client = ai.Codex()
    client.path().parent.mkdir()
    client.path().write_text('[mcp_servers.surf]\ncommand = "old"\n')
    args = SimpleNamespace(env=[], name="surf", client="codex", dry_run=False)
    assert ai.run(args, remove=True) == 1


@pytest.mark.parametrize("client_class", [ai.Cursor, ai.Hermes, ai.Codex])
def test_file_force_is_one_atomic_write(home, spec, monkeypatch, client_class):
    client = client_class()
    client.add(spec)
    writes = []
    write = ai._atomic_write
    def record(path, text):
        writes.append(path)
        write(path, text)
    monkeypatch.setattr(ai, "_atomic_write", record)
    [result] = ai.install(spec, [client], explicit=True, force=True)
    assert result.status == "installed"
    assert writes == [client.path()]


def test_codex_rejects_invalid_result_without_writing(home, spec):
    client = ai.Codex()
    client.path().parent.mkdir()
    original = 'model = "unterminated\n'
    client.path().write_text(original)
    with pytest.raises(ai.UnsafeConfig):
        client.add(spec)
    assert client.path().read_text() == original
