#!/usr/bin/env bash
# Self-test for check-child-installer-tag.py. Real registry calls. Fails loudly on any unexpected code.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
tool="$here/check-child-installer-tag.py"
fail=0
arm() { # name expected args...
  local name="$1" want="$2"; shift 2
  # No -I: it drops user site-packages and makes PyYAML unimportable. The tool extracts only into
  # a fresh temp dir holding no script, never chdirs there, and never touches sys.path.
  local out got
  out="$(python3 "$tool" "$@" 2>&1)"
  got=$?
  if [ "$got" -eq "$want" ]; then
    printf 'ok    %-34s expected=%s actual=%s\n' "$name" "$want" "$got"
  else
    printf 'FAIL  %-34s expected=%s actual=%s\n' "$name" "$want" "$got"
    printf '%s\n' "$out" | sed 's/^/        | /'
    fail=1
  fi
}
arm "0.2.120 vs 0.3.787 (match)"     0 --blueprint-version 0.2.120 --expect-tag 0.3.787
arm "0.2.120 vs 0.3.790 (mismatch)"  1 --blueprint-version 0.2.120 --expect-tag 0.3.790
arm "0.2.112 vs 0.3.754 (match)"     0 --blueprint-version 0.2.112 --expect-tag 0.3.754
arm "0.9.9.9 nonexistent"            2 --blueprint-version 0.9.9.9 --expect-tag 0.3.790
arm "9.9.9 nonexistent (valid semver)" 2 --blueprint-version 9.9.9 --expect-tag 0.3.790
arm "both version flags (exclusive)" 2 --blueprint-version 0.2.120 --from-pins /dev/null --expect-tag 0.3.787
pins="$(mktemp)"; trap 'rm -f "$pins"' EXIT
printf 'components:\n- name: selfservice-krateo\n  version: 0.2.120\n  repo: oci://ghcr.io/krateo-blueprints/charts\n' >"$pins"
arm "--from-pins 0.2.120 vs 0.3.787" 0 --from-pins "$pins" --expect-tag 0.3.787
arm "--from-pins 0.2.120 vs 0.3.790" 1 --from-pins "$pins" --expect-tag 0.3.790
arm "no arguments"                   2
# --from-release arms: need no cluster
arm "from-release + expect-tag"      2 --blueprint-version 0.2.120 --from-release installer --expect-tag 0.3.787
arm "from-release + from-pins"       2 --from-release installer --from-pins "$pins"
arm "from-release unknown release"   2 --blueprint-version 0.2.120 --from-release definitely-not-a-release-xyz --kube-context definitely-not-a-context
arm "from-release unknown (no ctx)"  2 --blueprint-version 0.2.120 --from-release definitely-not-a-release-xyz
if [ "$fail" -ne 0 ]; then echo "SELFTEST FAILED" >&2; exit 1; fi
echo "SELFTEST PASSED (all arms returned the expected code)"
