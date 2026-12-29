#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
action="$repo_root/publish-homebrew-formula/action.yml"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# Run the real script from action.yml, not a copy.
python3 - "$action" > "$tmp/publish.sh" <<'PY'
import sys
import textwrap

lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
step = lines.index("    - name: Commit and push formula files")
start = lines.index("      run: |", step) + 1
end = next((i for i in range(start, len(lines))
            if lines[i].strip() and not lines[i].startswith("        ")), len(lines))
print(textwrap.dedent("\n".join(lines[start:end])))
PY

# Keep the script's `git config --global` away from the developer's config.
export GIT_CONFIG_GLOBAL="$tmp/gitconfig" GIT_CONFIG_NOSYSTEM=1
export GIT_USER="Test Bot" GIT_EMAIL="bot@example.com" INSTALL_LINUXBREW=false
export GITHUB_STEP_SUMMARY="$tmp/summary.md"

git init -q --bare -b main "$tmp/tap.git"
git init -q -b main "$tmp/seed"
git -C "$tmp/seed" -c user.name=seed -c user.email=seed@example.com commit -q --allow-empty -m seed
git -C "$tmp/seed" push -q "$tmp/tap.git" main

# publish PLAN NAME=CONTENT...: publish formulas from a fresh tap checkout.
publish() {
  local plan=$1 formula
  shift
  rm -rf "$tmp/work"
  git clone -q "$tmp/tap.git" "$tmp/work"
  mkdir -p "$tmp/work/Formula"
  for formula in "$@"; do
    printf 'class Tool < Formula\n  version "%s"\nend\n' "${formula#*=}" > "$tmp/work/Formula/${formula%%=*}.rb"
  done
  : > "$GITHUB_STEP_SUMMARY"
  (cd "$tmp/work" && PLAN=$plan bash "$tmp/publish.sh") > "$tmp/output" 2>&1 || {
    cat "$tmp/output" >&2
    return 1
  }
}

commits() {
  git -C "$tmp/tap.git" rev-list --count main
}

one='{"releases":[{"app_version":"1.0.0","artifacts":["tool.tar.xz","tool.rb"]}]}'
two='{"releases":[{"app_version":"1.0.0","artifacts":["tool.rb"]},{"app_version":"2.0.0","artifacts":["other.rb"]}]}'
none='{"releases":[{"app_version":"1.0.0","artifacts":["tool.tar.xz"]}]}'

publish "$one" "tool=1.0.0" || fail "first publish"
[[ $(commits) == 2 ]] || fail "first publish must add one commit"
[[ $(git -C "$tmp/tap.git" log -1 --format=%s main) == "tool 1.0.0" ]] || fail "commit subject"
grep -q 'Pushed 1 formula' "$GITHUB_STEP_SUMMARY" || fail "first publish summary"

publish "$one" "tool=1.0.0" || fail "a rerun with an unchanged formula must succeed"
[[ $(commits) == 2 ]] || fail "a rerun must not add a commit"
grep -q 'already up to date' "$GITHUB_STEP_SUMMARY" || fail "rerun summary"

publish "$two" "tool=1.0.0" "other=2.0.0" || fail "a partly unchanged publish must succeed"
[[ $(commits) == 3 ]] || fail "only the changed formula must be committed"
git -C "$tmp/tap.git" show main:Formula/other.rb | grep -q '"2.0.0"' || fail "changed formula content"

publish "$none" || fail "a plan without formulas must succeed"
grep -q 'No .rb formula artifacts found' "$GITHUB_STEP_SUMMARY" || fail "empty plan summary"

newer='{"releases":[{"app_version":"1.1.0","artifacts":["tool.rb"]}]}'
if publish "$newer" 2>/dev/null; then
  fail "an old tap formula must not hide a missing download"
fi
grep -q 'is not version 1.1.0' "$tmp/output" || fail "missing download message"

missing='{"releases":[{"app_version":"1.0.0","artifacts":["missing.rb"]}]}'
if publish "$missing" 2>/dev/null; then
  fail "a formula that is in the plan but not downloaded must fail"
fi

# The App token must have only the access that this action uses.
[[ $(grep -c 'permission-' "$action") == 1 ]] || fail "expected exactly one App token permission"
grep -Eq '^ {8}permission-contents: write$' "$action" || fail "App token must be limited to contents: write"

echo "publish-homebrew-formula tests passed"
