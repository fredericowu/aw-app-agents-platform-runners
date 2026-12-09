#!/usr/bin/env python3
"""Claude Code PreToolUse hook: default-deny Bash outside an allow-list.

Claude auto-approves its own read-only Bash commands (echo, ls, cat ...) even
under --permission-mode dontAsk, so --allowed-tools alone is not a boundary.
This hook is: argv = allowed command prefixes (e.g. ``gh``). A Bash call runs
only if it is a single simple command starting with one of them; anything
else (other command, chaining, pipes, redirects, substitution, newlines) is
blocked with exit 2 (stderr is shown to the model).
"""
import json
import re
import sys

_META = re.compile(r"[;&|<>`\n\r]|\$\(|\$\{")


def allowed(command: str, prefixes: list[str]) -> bool:
    cmd = command.strip()
    if not cmd or _META.search(cmd):
        return False
    return any(cmd == p or cmd.startswith(p + " ") for p in prefixes)


def main() -> int:
    prefixes = sys.argv[1:]
    try:
        data = json.load(sys.stdin)
    except Exception:
        print("aw-bash-allowlist: unreadable hook input; denying", file=sys.stderr)
        return 2
    if data.get("tool_name") != "Bash":
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    if allowed(command, prefixes):
        return 0
    print("Blocked by policy: only these single commands are permitted: "
          + ", ".join(prefixes), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
