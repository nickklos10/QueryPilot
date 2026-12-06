"""Codex support: ``mcp-config codex`` and ``hooks install --agent codex``.

Codex reads MCP servers from ``[mcp_servers.<name>]`` in config.toml and hooks
from ``$CODEX_HOME/hooks.json`` or a trusted project's ``.codex/hooks.json``.
Its hook payloads carry the same fields as Claude Code's and accept the same
deny output, but it has no PostToolUseFailure event and its matchers are
always regexes. Every test writes under tmp_path, never the real ~/.codex.
"""
from __future__ import annotations

import json
import re
import tomllib

import pytest

from querypilot.cli import main
from querypilot.trace.hooks import (
    HookOptions,
    install_hooks,
    run_hook,
    settings_path,
    tool_response_text,
    uninstall_hooks,
)
from querypilot.trace.schema_cache import CachedColumn, CachedDataset, SchemaCache
from querypilot.trace.tools import FOUNDRY_SCHEMA_TOOL, FOUNDRY_SQL_TOOL
from querypilot.trace.transcript import load_calls

RID = "ri.foundry.main.dataset.11111111-2222-3333-4444-555555555555"


def _codex_payload(**extra) -> dict:
    """The fields Codex sends to a PreToolUse/PostToolUse command hook."""
    return {
        "session_id": "codex-session",
        "transcript_path": None,
        "cwd": "/work",
        "model": "gpt-5.5-codex",
        "turn_id": "turn-1",
        "permission_mode": "default",
        "tool_name": FOUNDRY_SQL_TOOL,
        "tool_use_id": "call-1",
        **extra,
    }


# --------------------------------------------------------------------------- mcp-config


def test_mcp_config_codex_is_a_config_toml_table(capsys) -> None:
    assert main(["mcp-config", "codex", "--db", "postgresql://u@h/db", "--runner", "python"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Add to ~/.codex/config.toml")

    server = tomllib.loads(out)["mcp_servers"]["querypilot"]
    assert server["args"] == ["-m", "querypilot", "mcp"]
    assert server["env"] == {"QUERYPILOT_DATABASE_URL": "postgresql://u@h/db"}
    assert server["startup_timeout_sec"] == 60
    assert "env_vars" not in server


def test_mcp_config_codex_forwards_a_private_url_instead_of_writing_it(capsys) -> None:
    assert main(["mcp-config", "codex", "--db", "postgresql://u:secret@h/db"]) == 0
    captured = capsys.readouterr()
    assert "secret" not in captured.out

    server = tomllib.loads(captured.out)["mcp_servers"]["querypilot"]
    assert server["env_vars"] == ["QUERYPILOT_DATABASE_URL"]
    assert "QUERYPILOT_DATABASE_URL" not in server.get("env", {})
    assert "querypilot[mcp]" in server["args"]


def test_mcp_config_codex_quotes_awkward_paths(tmp_path, capsys) -> None:
    db = tmp_path / 'we"ird\\dir' / "a.db"
    db.parent.mkdir()
    assert main(["mcp-config", "codex", "--db", f"sqlite:///{db}"]) == 0
    server = tomllib.loads(capsys.readouterr().out)["mcp_servers"]["querypilot"]
    assert server["env"]["QUERYPILOT_DATABASE_URL"] == f"sqlite:///{db.resolve()}"


# --------------------------------------------------------------------------- install


def test_codex_hooks_file_locations(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    assert settings_path("user", agent="codex") == tmp_path / "home" / "hooks.json"
    assert settings_path("project", tmp_path, agent="codex") == tmp_path / ".codex" / "hooks.json"
    with pytest.raises(ValueError, match="no local hooks file"):
        settings_path("local", tmp_path, agent="codex")

    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert settings_path("user", agent="codex") == tmp_path / ".codex" / "hooks.json"


def test_codex_install_uses_anchored_regexes_and_no_failure_event(tmp_path) -> None:
    hooks_file = tmp_path / "hooks.json"
    other = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "echo hi"}]}
    hooks_file.write_text(json.dumps({"hooks": {"PreToolUse": [other]}}))
    options = HookOptions(audit_log=tmp_path / "audit.jsonl", guard=True, agent="codex")

    install_hooks(hooks_file, options, python="/usr/bin/python3")
    install_hooks(hooks_file, options, python="/usr/bin/python3")  # idempotent
    hooks = json.loads(hooks_file.read_text())["hooks"]
    assert set(hooks) == {"PreToolUse", "PostToolUse"}
    pre = hooks["PreToolUse"]
    assert pre[0] == other and len(pre) == 2

    matcher = pre[1]["matcher"]
    assert matcher.startswith("^(?:") and matcher.endswith(")$")
    assert re.search(matcher, FOUNDRY_SQL_TOOL)
    assert re.search(matcher, "mcp__bob-lifespeak__ontology-sql")
    assert not re.search(matcher, FOUNDRY_SQL_TOOL + "_v2")  # Codex uses re.search: anchors matter
    assert re.search(hooks["PostToolUse"][0]["matcher"], FOUNDRY_SCHEMA_TOOL)
    assert pre[1]["hooks"][0]["command"].endswith("--guard --agent codex")

    assert uninstall_hooks(hooks_file) == 2
    assert json.loads(hooks_file.read_text())["hooks"] == {"PreToolUse": [other]}


def test_cli_installs_into_codex_home(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert main(["hooks", "install", "--agent", "codex", "--audit-log", str(tmp_path / "a.jsonl")]) == 0
    assert "run /hooks and trust" in capsys.readouterr().out
    assert set(json.loads((tmp_path / "hooks.json").read_text())["hooks"]) == {"PostToolUse"}

    assert main(["hooks", "uninstall", "--agent", "codex"]) == 0
    assert "Removed 1" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="no local hooks file"):
        main(["hooks", "install", "--agent", "codex", "--scope", "local"])


# --------------------------------------------------------------------------- run


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"content": [{"type": "text", "text": "|a|\n|-|\n|1|\n"}], "isError": False}, ("|a|\n|-|\n|1|\n", False)),
        ({"Ok": {"content": [{"type": "text", "text": "rows"}]}}, ("rows", False)),
        ({"Ok": {"content": [{"type": "text", "text": "bad column"}], "isError": True}}, ("bad column", True)),
        ({"Err": "tool call timed out"}, ("tool call timed out", True)),
        ([{"type": "text", "text": "bare content"}], ("bare content", False)),
        ("plain text", ("plain text", False)),
    ],
)
def test_tool_response_shapes(response, expected) -> None:
    assert tool_response_text(response) == expected


def test_codex_post_hook_logs_successes_and_failures(tmp_path) -> None:
    options = HookOptions(audit_log=tmp_path / "audit.jsonl", cache_path=tmp_path / "c.json", agent="codex")
    sql = f"SELECT Product_Name FROM `{RID}` LIMIT 5"
    ok = _codex_payload(
        tool_input={"sqlQuery": sql},
        tool_response={"content": [{"type": "text", "text": "|Product_Name|\n|---|\n|A|\n"}], "isError": False},
    )
    failed = _codex_payload(
        tool_use_id="call-2",
        tool_input={"sqlQuery": sql.replace("Product_Name", "Product")},
        tool_response={"content": [{"type": "text", "text": "Column 'Product' cannot be resolved"}], "isError": True},
    )
    assert run_hook("post", ok, options) is None
    assert run_hook("post", failed, options) is None

    calls = {c.call_id: c for c in load_calls([options.audit_log])}
    assert calls["call-1"].status == "ok"
    assert calls["call-2"].status != "ok"
    records = [json.loads(line) for line in options.audit_log.read_text().splitlines()]
    assert {r["details"]["agent"] for r in records} == {"codex"}


def test_codex_guard_denies_with_only_fields_codex_supports(tmp_path) -> None:
    options = HookOptions(
        audit_log=tmp_path / "audit.jsonl", cache_path=tmp_path / "c.json", guard=True, agent="codex"
    )
    SchemaCache(
        {RID: CachedDataset(key=RID, path="/Demo/usage", columns=[CachedColumn("Product_Name", "STRING")])}
    ).save(options.cache_path)
    out = run_hook("pre", _codex_payload(tool_input={"sqlQuery": f"SELECT Product FROM `{RID}` LIMIT 5"}), options)

    # Codex marks a hook failed (and runs the tool) on continue, stopReason, suppressOutput or "ask".
    assert set(out) == {"hookSpecificOutput"}
    decision = out["hookSpecificOutput"]
    assert set(decision) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert decision["permissionDecision"] == "deny"
    assert "Product_Name" in decision["permissionDecisionReason"]
    [blocked] = [json.loads(line) for line in options.audit_log.read_text().splitlines()]
    assert blocked["details"]["agent"] == "codex"
