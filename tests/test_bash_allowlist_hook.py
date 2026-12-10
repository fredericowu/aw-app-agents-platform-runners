import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agents_platform_runners_app import execute as execute_mod  # noqa: E402

HOOK = ROOT / "agent-images" / "shared" / "aw-bash-allowlist-hook.py"


def _run(cmd, tool="Bash"):
    p = subprocess.run([sys.executable, str(HOOK), "gh"],
                       input=json.dumps({"tool_name": tool, "tool_input": {"command": cmd}}),
                       capture_output=True, text=True)
    return p.returncode


def test_hook_allows_plain_gh_and_blocks_everything_else():
    assert _run("gh pr view 1 --json state") == 0
    assert _run("gh") == 0
    for bad in ["echo hi", "ls /opt", "cat /opt/aw-workspace/.env", "ghx pr view",
                "gh pr view 1; echo x", "gh pr view 1 | cat", "gh pr view $(id)",
                "gh pr view 1 > /tmp/x", "gh pr view 1\nid", "gh a && id", "gh `id`"]:
        assert _run(bad) == 2, bad
    assert _run("anything", tool="Read") == 0


def test_hook_treats_quoted_punctuation_as_literal():
    assert _run("gh pr create --title 'Research & Development'") == 0
    assert _run('gh pr create --title "a; b | c > d" --body "x"') == 0
    for bad in ["gh pr create --title 'a' & id", "gh x 'unterminated",
                'gh x "$(id)"', 'gh x "`id`"', "gh x 'a'; id"]:
        assert _run(bad) == 2, bad


def test_hook_denies_on_unreadable_input():
    p = subprocess.run([sys.executable, str(HOOK), "gh"], input="not json",
                       capture_output=True, text=True)
    assert p.returncode == 2


def test_restricted_job_args_carry_the_hook_with_prefixes():
    spec = execute_mod.CLI_SPECS["claude"]
    job = {"dangerous_skip_permissions": False, "allowed_tools": ["Read", "Bash(gh:*)", "mcp__x"]}
    args = execute_mod._restrict_perms_args(job, spec)
    settings = json.loads(args[args.index("--settings") + 1])
    cmd = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert cmd.endswith("aw-bash-allowlist-hook.py gh")
    # no Bash rule => no hook; bypass => nothing
    assert "--settings" not in execute_mod._restrict_perms_args(
        {"dangerous_skip_permissions": False, "allowed_tools": ["Read"]}, spec)
    assert execute_mod._restrict_perms_args({"allowed_tools": ["Bash(gh:*)"]}, spec) == []


def test_hook_is_mounted_at_runner_owned_path_without_workspace_access(tmp_path, monkeypatch):
    monkeypatch.setattr(execute_mod, "WORKSPACE_CONTAINER_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(execute_mod, "WORKSPACE_HOST_DIR", "/host/aw-workspace")
    job = {"run_id": "r1", "cli": "claude", "agent_id": "a", "session_id": "s", "prompt": "hi",
           "dangerous_skip_permissions": False, "allowed_tools": ["Bash(gh:*)"],
           "permissions": {"workspace_access": False}}
    _, argv, kwargs, _ = execute_mod._build_container_kwargs(job, stage_prompt=False)
    dst = execute_mod.BASH_HOOK_CONTAINER_PATH
    mounts = [v for v in kwargs["volumes"].values() if v["bind"] == dst]
    assert mounts == [{"bind": dst, "mode": "ro"}]
    assert "/opt/aw-workspace" not in {v["bind"] for v in kwargs["volumes"].values()}
    assert dst in " ".join(argv)
    _, kw = execute_mod._build_warm_kwargs(job, "e1", "redis://x:6379/0")
    assert any(v["bind"] == dst for v in kw["volumes"].values())
