#!/bin/sh
# Install the SpiceView viewer regression hook without overwriting an
# unrelated user-authored pre-commit hook.
set -e

repo=$(git rev-parse --show-toplevel)
hooks="$repo/.git/hooks"
source="$repo/ltspice_mcp/viewer/tests"

for name in pre-commit pre-push; do
  hook="$hooks/$name"
  src="$source/$name"
  marker="SpiceView viewer regression $name hook"

  if [ -e "$hook" ] && ! grep -q "$marker" "$hook"; then
    echo "A different $name hook already exists at:"
    echo "  $hook"
    echo "Not overwriting it. Review and merge this hook manually:"
    echo "  $src"
    exit 1
  fi

  mkdir -p "$hooks"
  cp "$src" "$hook"
  chmod +x "$hook"
  echo "Installed: $hook"
done
