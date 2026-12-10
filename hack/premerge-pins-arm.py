#!/usr/bin/env python3
"""
Would merging PR <n> revert or delete a pin, and is its green wall about THIS merge?

OPERATOR TOOL, NOT A CI GATE. Not wired into any workflow. It reads NO cluster (git and gh only).
Run it by hand, at merge time, against a PR whose pins moved.

THIS EXISTS BECAUSE A GREEN WALL CAN BE TRUE-THEN AND MEANINGLESS-NOW. PR #1501 was non-draft,
`mergeable: MERGEABLE`, `mergeStateStatus: CLEAN`, with 69 check-runs, 0 failed, 0 pending --
including `no-silent-downgrade`, the gate built for exactly this. Merging it would have reverted
22 pins and deleted 8. The gate was not broken; its answer was stale: it ran at
2026-12-08T20:59:43Z and all 26 commits that created the divergence landed afterwards, with no push
to the PR branch to re-trigger it. See issue #1535 (the class) and PR #1501 (per-component list).

TWO ARMS, both must pass:

  1. PARSED PINS. chart/files/component-pins.yaml on the PR branch vs the merge target, both
     PARSED, per-component versions ordered with backward-moves.py's compare_versions (loaded via
     importlib; it is hack/versions.py's comparator, the repo's one, never reimplemented). Exit 1 on any
     revert, any deletion, or a change set that differs from the components named in --expect.
  2. FRESHNESS. `git rev-list --count origin/<head>..<base>` != 0 means every check-run on the PR
     predates commits now on the base, so green proves nothing about the merge. Exit 1 even if
     the pins are clean.

WHY NOT A CI CHECK: arm 2 cannot work as a pull_request job. A branch falls behind because the
BASE moves, which triggers nothing on the PR. #1535 tracks the CI-side options.

THE BUG THE SELF-TEST CASE '0.2.56 vs 0.2.102' PINS. The first version compared version STRINGS,
and "0.2.56" > "0.2.102" lexicographically, so two reverts were labelled FORWARD. Keep that case.

EXITS  0 clean   1 revert, deletion, wrong change set, or stale branch
       2 usage/input error (nothing judged)   3 a version could not be ordered (nothing judged)

  premerge-pins-arm.py --pr 1501 --expect authn,authn-crd
  premerge-pins-arm.py --branch my-branch --expect portal
  premerge-pins-arm.py --self-test
"""
import argparse, importlib.util, os, subprocess, sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # repo root; git reads shared refs
PINS = 'chart/files/component-pins.yaml'

def _pv():
    spec = importlib.util.spec_from_file_location('bm', REPO + '/hack/backward-moves.py')
    m = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(m)
    except SystemExit:
        pass
    return m.compare_versions

def pins(ref, pv):
    import yaml
    r = subprocess.run(['git', 'show', '%s:%s' % (ref, PINS)], cwd=REPO,
                       capture_output=True, text=True)
    if r.returncode != 0:
        print('BLOCK: cannot read %s at %s: %s' % (PINS, ref, r.stderr.strip()[:120]))
        sys.exit(2)
    d = yaml.safe_load(r.stdout)
    out = {}
    for c in (d or {}).get('components') or []:
        if isinstance(c, dict) and c.get('name'):
            out[c['name']] = c.get('version')
    if not out:
        print('BLOCK: parsed 0 pins at %s -- an empty read is not a clean read' % ref)
        sys.exit(2)
    return out

def compare(a, b, expect, pv):
    """a=main, b=branch. Returns (reverted, forward, deleted, added, unparseable)."""
    rev, fwd, bad = [], [], []
    for k in sorted(set(a) & set(b)):
        if a[k] == b[k]:
            continue
        try:
            order = pv(a[k], b[k])   # a vs b, via hack/versions.py: > 0 means the branch went DOWN
        except Exception as e:
            bad.append((k, a[k], b[k], str(e)))
            continue
        (rev if order > 0 else fwd).append((k, a[k], b[k]))
    return rev, fwd, sorted(set(a) - set(b)), sorted(set(b) - set(a)), bad

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--pr', help='PR number; its head branch is resolved with gh')
    ap.add_argument('--branch', help='head branch name on origin (alternative to --pr)')
    ap.add_argument('--expect', default='', help='comma list of components the PR is allowed to change')
    ap.add_argument('--base', default='origin/main', help='merge target ref (default origin/main)')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    pv = _pv()

    if args.self_test:
        return self_test(pv)

    br = args.branch
    if not br:
        if not args.pr:
            print('BLOCK: need --pr or --branch'); sys.exit(2)
        r = subprocess.run(['gh', 'pr', 'view', args.pr, '--repo',
                            'krateo-platformops/installer', '--json', 'headRefName',
                            '-q', '.headRefName'], cwd=REPO, capture_output=True, text=True)
        if r.returncode != 0 or not r.stdout.strip():
            print('BLOCK: cannot resolve PR %s branch' % args.pr); sys.exit(2)
        br = r.stdout.strip()
    subprocess.run(['git', 'fetch', 'origin', br, '--quiet'], cwd=REPO, capture_output=True)

    # FRESHNESS ARM. A green check-run is only evidence about the base it ran against.
    # PR #1501 carried 69 passing checks, including no-silent-downgrade, which is purpose-built
    # to catch exactly the 30-component regression on its branch. That pass ran 2026-12-08T20:59Z;
    # all 26 commits creating the divergence landed afterwards and the PR never re-synced. So the
    # pass was true-then and meaningless-now. Behind-ness is the cheap, general detector.
    behind = subprocess.run(['git', 'rev-list', '--count', 'origin/%s..%s' % (br, args.base)],
                            cwd=REPO, capture_output=True, text=True)
    nbehind = int(behind.stdout.strip() or 0) if behind.returncode == 0 else -1
    print('premerge-pins-arm: branch is behind %s by %s commit(s)' % (args.base, nbehind))
    if nbehind != 0:
        print('  STALE: every check-run on this PR predates %d commit(s) now on %s.'
              % (nbehind, args.base))
        print('  A green check is evidence about the base it ran against, not about the merge.')

    expect = {x.strip() for x in args.expect.split(',') if x.strip()}
    a = pins(args.base, pv)
    b = pins('origin/' + br, pv)
    rev, fwd, deleted, added, bad = compare(a, b, expect, pv)

    print('premerge-pins-arm: %s (%d pins) vs %s (%d pins)' % (args.base, len(a), br, len(b)))
    print('  expected to change: %s' % (sorted(expect) or '(none given)'))
    print('  REVERTED : %d  %s' % (len(rev), [x[0] for x in rev]))
    print('  DELETED  : %d  %s' % (len(deleted), deleted))
    print('  ADDED    : %d  %s' % (len(added), added))
    print('  forward  : %d  %s' % (len(fwd), [x[0] for x in fwd]))
    print('  UNPARSEABLE: %d  %s' % (len(bad), bad))

    if bad:
        print('BLOCK: a version could not be ordered, so nothing was judged'); sys.exit(3)
    if rev or deleted:
        for k, x, y in rev:
            print('  revert: %-28s %s -> %s' % (k, x, y))
        for k in deleted:
            print('  delete: %-28s %s -> ABSENT' % (k, a[k]))
        print('BLOCK: merging this would revert %d and delete %d component(s)' % (len(rev), len(deleted)))
        sys.exit(1)
    got = {x[0] for x in fwd} | set(added)
    if expect and got != expect:
        print('BLOCK: the change set is %s but %s was expected' % (sorted(got), sorted(expect)))
        sys.exit(1)
    if nbehind != 0:
        print('BLOCK: pins are clean, but the branch is behind by %d commit(s), so its '
              'check-runs are stale. Merge %s in and let CI re-run.' % (nbehind, args.base))
        sys.exit(1)
    print('CLEAN: difference set is exactly %s, and the branch is level with %s'
          % (sorted(got), args.base))
    sys.exit(0)

def self_test(pv):
    cases = [
        # (main, branch, expect, want_exit, label)
        ({'a': '1.0.0'}, {'a': '1.0.1'}, {'a'}, 0, 'forward, expected'),
        ({'a': '1.0.1'}, {'a': '1.0.0'}, {'a'}, 1, 'BACKWARD even when expected'),
        ({'a': '0.2.102'}, {'a': '0.2.56'}, {'a'}, 1, 'string-compare trap: 0.2.56 < 0.2.102'),
        ({'a': '1.0.0', 'b': '2.0.0'}, {'a': '1.0.1'}, {'a'}, 1, 'deletion of an unmentioned pin'),
        ({'a': '1.0.0'}, {'a': '1.0.1', 'b': '2.0.0'}, {'a'}, 1, 'addition nobody mentioned'),
        ({'a': '1.0.0', 'b': '1.0.0'}, {'a': '1.0.1', 'b': '1.0.1'}, {'a'}, 1, 'extra forward move'),
        ({'a': '1.0.0'}, {'a': 'latest'}, {'a'}, 3, 'unparseable version'),
        ({'a': '1.8.284'}, {'a': '1.8.288'}, {'a'}, 0, 'portal-line shape, forward'),
        ({'a': '0.7.11'}, {'a': '0.7.4'}, {'a'}, 1, 'real pair: 0.7.4 < 0.7.11 is a revert'),
        ({'a': '1.0.0-rc.10'}, {'a': '1.0.0-rc.9'}, {'a'}, 1, 'prerelease ids numeric: rc.9 < rc.10'),
    ]
    fails = 0
    for main, branch, expect, want, label in cases:
        rev, fwd, deleted, added, bad = compare(main, branch, expect, pv)
        if bad:
            got_exit = 3
        elif rev or deleted:
            got_exit = 1
        else:
            got_exit = 0 if ({x[0] for x in fwd} | set(added)) == expect else 1
        ok = got_exit == want
        if not ok:
            fails += 1
        print('  %-4s %-40s want=%d got=%d' % ('ok' if ok else 'FAIL', label, want, got_exit))
    print('self-test: %d case(s), %d failure(s)' % (len(cases), fails))
    sys.exit(1 if fails else 0)

if __name__ == '__main__':
    main()
