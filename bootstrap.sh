#!/bin/sh
# Bootstrap Nimrod after a fresh machine / fresh clone.
#
# After formatting the computer, reinstall the agents (Claude Code, Codex,
# OpenCode, Pi) and then run this once:
#
#     git clone <remote> ~/src/nimrod
#     cd ~/src/nimrod
#     ./bootstrap.sh
#
# It creates the virtualenv, installs the package, wires the hooks + MCP into
# the three agents, and backfills history. Idempotent: re-run it after a `git
# pull`, after the repo moves, or when an agent was reinstalled.
set -eu

repo="$(cd "$(dirname "$0")" && pwd)"
cd "$repo"

# A distro upgrade replaces the interpreter behind .venv/bin/python, so the
# venv silently keeps 3.14 site-packages under a 3.15 binary. Recreate it when
# the running version no longer matches the recorded one.
if [ -x "$repo/.venv/bin/python" ]; then
  want="$(sed -n 's/^\(version\|version_info\) = \([0-9]*\.[0-9]*\).*/\2/p' "$repo/.venv/pyvenv.cfg" | head -1)"
  have="$("$repo/.venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  if [ -n "$want" ] && [ "$want" != "$have" ]; then
    echo "virtualenv at $repo/.venv is $want but runs $have; recreating"
    rm -rf "$repo/.venv"
  fi
fi

if [ ! -x "$repo/.venv/bin/python" ]; then
  # fastembed depends on onnxruntime, which publishes wheels only up to CPython
  # 3.14; a newer system python (e.g. 3.15 on Fedora 45) makes the install
  # unsatisfiable, so pick a supported interpreter explicitly.
  supported='import sys; raise SystemExit(0 if sys.version_info[:2] in ((3,11),(3,12),(3,13),(3,14)) else 1)'
  python=""
  for candidate in python3.14 python3.13 python3.12 python3.11 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "$supported" 2>/dev/null; then
      python="$candidate"
      break
    fi
  done
  if [ -z "$python" ] && command -v uv >/dev/null 2>&1; then
    python="$(uv python find 3.14 2>/dev/null || true)"
  fi
  if [ -z "$python" ]; then
    echo "no Python 3.11-3.14 found; install one (onnxruntime has no 3.15 wheels)" >&2
    exit 1
  fi
  echo "creating virtualenv at $repo/.venv with $python"
  "$python" -m venv "$repo/.venv"
fi

"$repo/.venv/bin/python" -m pip install --quiet --upgrade pip
echo "installing nimrod (this pulls mcp + fastembed the first time)"
"$repo/.venv/bin/python" -m pip install --quiet -e "$repo"

export NIMROD_BIN="$repo/.venv/bin/nimrod"
"$NIMROD_BIN" install

echo
echo "backfilling existing agent history"
"$NIMROD_BIN" ingest --force --quiet || true
"$NIMROD_BIN" embed || true

echo
echo "Nimrod ready. Restart Claude Code / Codex / OpenCode / Pi so hooks and MCP reload."
