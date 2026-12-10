#!/usr/bin/env bash
# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Compare two ctx builds on a real context repo: what each one's check, fix, upgrade, new, explain and offline
# deploy produce (tests/lock/collect.py). Run it before merging a change that must not alter behavior.
#
#   tests/lock/diff_builds.sh <context repo: path or git URL> [old ref, default origin/main]
#
# The old build is this repository at <old ref> (what context repos install today); the new build is this
# working tree. The repo is cloned into a temporary folder, never touched. Output (which can hold the repo's
# content) is written under $TMPDIR, outside any repo, and its path printed; delete it when done.
# Exit 0: no difference. Exit 1: differences, shown as a diff.
set -euo pipefail

repo_src=${1:?usage: diff_builds.sh <context repo> [old ref]}
old_ref=${2:-origin/main}
here=$(cd "$(dirname "$0")" && pwd)
pkg=$(cd "$here/../.." && pwd)              # oss/datahub-context
top=$(git -C "$pkg" rev-parse --show-toplevel)
pkg_rel=${pkg#"$top"/}
work=$(mktemp -d "${TMPDIR:-/tmp}/ctx-lock-XXXXXX")
echo "working in $work"

git -C "$top" worktree add -q --detach "$work/old-src" "$old_ref"
trap 'git -C "$top" worktree remove --force "$work/old-src" >/dev/null 2>&1 || true' EXIT

install() {  # install <src package dir> <venv dir>
  uv venv -q --python 3.12 "$2"
  uv pip install -q --python "$2/bin/python" -e "$1[deploy,rdf,evals]"
}
install "$work/old-src/$pkg_rel" "$work/venv-old"
install "$pkg" "$work/venv-new"
echo "old: $(git -C "$work/old-src" rev-parse --short HEAD) ($old_ref)   new: working tree"

git clone -q "$repo_src" "$work/repo"
for side in old new; do
  # The same collector for both builds: it uses only ctx's public entry points.
  "$work/venv-$side/bin/python" -I "$here/collect.py" "$work/repo" "$work/out-$side" >"$work/$side.log" 2>&1 || {
    echo "collect failed on the $side build: see $work/$side.log"; exit 2; }
done

if diff -ru "$work/out-old" "$work/out-new" >"$work/diff.txt"; then
  echo "no difference: the new build behaves as $old_ref on this repo"
  exit 0
fi
echo "differences ($(grep -c '^[-+][^-+]' "$work/diff.txt") changed lines), full diff in $work/diff.txt:"
head -200 "$work/diff.txt"
exit 1
