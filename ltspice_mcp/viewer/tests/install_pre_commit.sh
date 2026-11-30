#!/bin/sh
# Install the SpiceView viewer regression hook without overwriting an
# unrelated user-authored pre-commit hook.
set -e

repo=$(git rev-parse --show-toplevel)
hook="$repo/.git/hooks/pre-commit"
source="$repo/ltspice_mcp/viewer/tests/pre_commit"

if [ -e "$hook" ] && ! grep -q "SpiceView viewer regression pre-commit hook" "$hook"; then
  echo "A different pre-commit hook already exists at:"
  echo "  $hook"
  echo "Not overwriting it. Review and merge this hook manually:"
  echo "  $source"
  exit 1
fi

mkdir -p "$(dirname "$hook")"
cp "$source" "$hook"
chmod +x "$hook"
echo "Installed: $hook"
