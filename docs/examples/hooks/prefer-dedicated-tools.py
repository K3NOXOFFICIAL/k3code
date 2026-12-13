#!/usr/bin/env python3
"""Example PreToolUse hook: send a local model to k3code's own file tools instead of shell file access.

A small local model often does everything through bash (cat, sed -i, heredocs, python -c "open(...)") and never calls
read, grep, glob or edit. That works, but a shell edit skips the path rules of the file tools and the diff-sized
tool results, and it costs more tokens. This hook refuses such a bash command (exit 2) and says which tool to call;
k3code shows the stderr of an exit-2 hook to the model, and a model that only gets a bare deny rule tends to stall.
In a test on real maintenance edits, Maya/Inkling went from 0 edit calls to one edit per run with this hook and
kept passing (see the README, "Hooks").

Event JSON on stdin: {"tool_name": "bash", "tool_input": {"command": "..."}, ...}. Exit 0 = let it run, exit 2 = block.

Config (user config.yaml; hooks in your user config always run):

    hooks:
      PreToolUse:
        - matcher: "bash"
          command: "python3 /path/to/prefer-dedicated-tools.py"
          timeout: 10

Commands that RUN a program (ruff, pytest, git, python -m ..., make) pass, also with a pipe into head or grep.
"""

import json
import re
import sys

# a command that starts with a file reader or searcher
READERS = re.compile(r"^\s*(cat|head|tail|sed|grep|rg|find|awk|tee|ls)\b")
# a heredoc, an in-place sed, a redirect into a source or text file, or python -c that opens a file
EDITS = re.compile(
    r"<<|\bsed\s+-i\b|(^|[^>])>\s*[\w./-]+\.(py|md|txt|ya?ml|json|toml)\b|\bpython3?\s+-c\b.*\b(write|open)\b"
)
MESSAGE = (
    "Use the dedicated tools, not bash, for files: read (path, optional offset and limit) to view a file, grep to "
    "search file contents, glob to list or find files, edit (path, old_string, new_string) to change text, write for "
    "a new file. Use bash only to run programs such as ruff, pytest or git. Call the right tool now."
)


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0  # not an event we understand: never block
    if event.get("tool_name") != "bash":
        return 0
    command = str((event.get("tool_input") or {}).get("command") or "")
    first = command.strip().splitlines()[0] if command.strip() else ""
    if READERS.match(first) or EDITS.search(command):
        print(MESSAGE, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
