#!/bin/sh
# Runs its arguments under a Python 3 that works here. `python3` is not a given: Windows installs
# `python` (and `py`), and its `python3` is often the Store alias, which is on PATH, runs nothing
# and exits non-zero. So each name is tried by running it, not by looking it up, and the one that
# worked is remembered in the plugin's data folder so a hook pays the probe once.
cache=""
if [ -n "$CLAUDE_PLUGIN_DATA" ]; then
  cache="$CLAUDE_PLUGIN_DATA/python"
fi

if [ -n "$cache" ] && [ -r "$cache" ]; then
  read -r py < "$cache"
  # $py is left unquoted on purpose: "py -3" is a command with an argument.
  if [ -n "$py" ] && command -v ${py%% *} >/dev/null 2>&1; then
    exec $py "$@"
  fi
fi

for py in python3 python "py -3"; do
  if $py -c 'import sys; sys.exit(sys.version_info < (3, 8))' </dev/null >/dev/null 2>&1; then
    if [ -n "$cache" ]; then
      mkdir -p "$CLAUDE_PLUGIN_DATA" && printf '%s\n' "$py" > "$cache"
      rm -f "$CLAUDE_PLUGIN_DATA/no-python.warned"
    fi
    exec $py "$@"
  fi
done

# No Python: the hook does nothing and never fails the turn; the person is told once.
if [ -z "$cache" ] || [ ! -e "$CLAUDE_PLUGIN_DATA/no-python.warned" ]; then
  if [ -n "$cache" ]; then
    mkdir -p "$CLAUDE_PLUGIN_DATA" && : > "$CLAUDE_PLUGIN_DATA/no-python.warned"
  fi
  printf '%s\n' '{"systemMessage": "Bombos: no Python 3.8+ found (tried python3, python, py -3). Its hooks, guard and backfill are off until one is on PATH."}'
fi
exit 0
