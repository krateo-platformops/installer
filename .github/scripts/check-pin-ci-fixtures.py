#!/usr/bin/env python3
"""Offline fixtures for check-pin-ci's Makefile resolution. No network, no gh.

WHY THIS SUITE EXISTS. check-pin-ci reported incident-controller 0.5.1 as "CI is green but
NOTHING TESTED THE CODE". That was a FALSE NEGATIVE: .github/workflows/check.yaml runs
`make check`, whose chain is `check: build lint test check-generate lint-charts` and whose
`test:` recipe is `go test -race -cover ./...`. The job log at 8bfc229a shows the race-enabled
suite running with coverage on three packages. alert-provider 0.2.54 is the same shape.

Two blindnesses compounded. The guard's: it matched test COMMANDS in a step's `run:` and never
resolved `make <target>`, so a repo whose CI is one `make check` looked untested. And mine: I
confirmed the guard by grepping the workflows for `go test`, `gotestsum`, `ginkgo` and
`make test` -- four spellings, none of them the fifth one the repo uses -- then reported the
zero as a fact about the repo rather than about my pattern. The pin was blocked and the user
routed work to add test workflows that already existed.

So the resolution is split into a pure function and fixtured here, in BOTH directions: the
chain must be followed, AND a target that reaches no test command must still fail. Widening what
the guard can SEE must not widen what it will ACCEPT.
"""
import importlib.util
import io
import json
import contextlib
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pc", ROOT / ".github" / "scripts" / "check-pin-ci.py")
pc = importlib.util.module_from_spec(spec)
sys.argv = ["fixtures"]
spec.loader.exec_module(pc)

# The real shape, reduced: krateo-platformops/incident-controller's Makefile at 8bfc229a.
REAL = """\
.PHONY: all
all: build

check-generate: generate ## fail if the committed generated files differ
\tgit diff --exit-code

build: ## build all packages
\tgo build ./...

test: ## run unit tests
\tgo test -race -cover ./...

lint: ## run go vet
\tgo vet ./...

lint-charts: ## helm lint every chart
\thelm lint charts/*

check: build lint test check-generate lint-charts ## everything CI runs
"""

# A repo whose `make ci` genuinely runs no tests. Must still be reported as untested.
NO_TESTS = """\
build:
\tgo build ./...

fmt:
\tgofmt -l .

ci: build fmt
"""

# A cycle, which a naive transitive walk would hang on.
CYCLIC = """\
a: b
\techo a
b: a
\techo b
"""

# provider-runtime's strictness catch on #600: vet is static analysis and runs no test code, so a
# repo whose only green job is `make lint` must NOT read as tested. That was a false positive my
# fix INTRODUCED -- TEST_CMD_RE has accepted `go vet` since before #600, and inheriting it into the
# Makefile arm would have widened the acceptance under cover of a bug fix.
VET_ONLY = """\
build:
\tgo build ./...

lint:
\tgo vet ./...

ci: build lint
"""

# Recursive make inside a recipe. Not following it would be a fresh blind spot of exactly the
# shape #600 fixes.
RECURSIVE = """\
test:
\tgo test ./...

ci:
\t$(MAKE) test
"""

RECURSIVE_BRACE = """\
test:
\tgotestsum ./...

ci:
\t${MAKE} test
"""

# An included makefile is part of a graph this parser cannot see. It must say "cannot resolve",
# never "no tests" -- the lesson of the false negative itself.
INCLUDED = """\
include common.mk

ci: test
"""

CASES = [
    ("the real chain: make check reaches go test",        REAL,     ["check"],          True),
    ("make test directly",                                REAL,     ["test"],           True),
    ("make lint reaches ONLY go vet -> not tested",         REAL,     ["lint"],           False),
    ("make build reaches NO test command",                 REAL,     ["build"],          False),
    ("make check-generate reaches no test command",        REAL,     ["check-generate"], False),
    ("a target that does not exist",                       REAL,     ["nope"],           False),
    ("make ci where ci genuinely runs no tests",           NO_TESTS, ["ci"],             False),
    ("make build in a repo with no tests",                 NO_TESTS, ["build"],          False),
    ("a cyclic Makefile terminates and finds nothing",     CYCLIC,   ["a"],              False),
    ("several targets, one of which tests",                REAL,     ["build", "test"],  True),
    ("an empty Makefile",                                  "",       ["check"],          False),
    ("vet-only: make ci reaches go vet and NOTHING else", VET_ONLY, ["ci"],             False),
    ("vet-only: make lint directly is still not tested",  VET_ONLY, ["lint"],           False),
    ("recursive $(MAKE) test is followed",                RECURSIVE, ["ci"],            True),
    ("recursive ${MAKE} test is followed",                RECURSIVE_BRACE, ["ci"],      True),
]


# PROVENANCE CASES. Added with the stamped-provenance change, in BOTH directions, because that
# change introduced a SILENT FALSE PASS before it was caught: with the stamp resolved FIRST,
# otel-collector-deployment 0.3.13 passed. Its appVersion 1.0.5 points at a commit in
# krateo-platformops/otel-collector with 12 green check-runs and nothing testing the code while
# three _test.go files sit in the tree -- a refusal that was correct and valuable. The stamp
# pointed at the CHART's repo (observability, 4 paths, no tests -> honest-green exemption) and the
# app's repo was never consulted. Nothing in the output said so; it just printed OK.
#
# So the ordering is asserted STRUCTURALLY, not trusted: the stamp must sit behind
# `if not checked:` so inference -- which targets the APP's own repo -- runs first.
PROV_CASES = [
    ("stamped, full 40-hex sha",
     {"annotations": {pc.STAMP_REVISION: "7d444aad9d1231d5b8766aa7b3e19261dfa0e375",
                      pc.STAMP_SOURCE: "https://github.com/krateo-platformops/observability"}},
     ("krateo-platformops/observability", "7d444aad9d1231d5b8766aa7b3e19261dfa0e375")),
    ("unstamped chart", {"annotations": {}}, (None, None)),
    ("no annotations key at all", {}, (None, None)),
    # The declines matter more than the accept: a half-known provenance must fall back to
    # inference, never become a pass on a commit nobody resolved.
    ("SHORT sha declines",
     {"annotations": {pc.STAMP_REVISION: "7d444aad",
                      pc.STAMP_SOURCE: "https://github.com/x/y"}}, (None, None)),
    ("sha without a source declines",
     {"annotations": {pc.STAMP_REVISION: "7d444aad9d1231d5b8766aa7b3e19261dfa0e375"}}, (None, None)),
    ("non-hex sha declines",
     {"annotations": {pc.STAMP_REVISION: "Z" * 40,
                      pc.STAMP_SOURCE: "https://github.com/x/y"}}, (None, None)),
    ("non-github source declines",
     {"annotations": {pc.STAMP_REVISION: "7d444aad9d1231d5b8766aa7b3e19261dfa0e375",
                      pc.STAMP_SOURCE: "https://gitlab.example.com/x/y"}}, (None, None)),
]


def _provenance_fixtures():
    """(failures, count). Unit behaviour plus the structural ordering invariant."""
    failures = []
    for label, meta, want in PROV_CASES:
        got = pc.stamped_provenance(meta)
        ok = got == want
        if not ok:
            failures.append(label)
        print(f"  {'ok  ' if ok else 'FAIL'} {label:<48} -> {got!r}")

    src = (ROOT / ".github" / "scripts" / "check-pin-ci.py").read_text()
    i_inf = src.find('checked.append((slug, verdict, f"[{route}] {detail}", sha))')
    i_guard = src.find("if not checked:\n            st_slug, st_sha = stamped_provenance(meta)")
    ordering_ok = i_inf >= 0 and i_guard >= 0 and i_inf < i_guard
    if not ordering_ok:
        failures.append("stamp-is-fallback ordering")
    print(f"  {'ok  ' if ordering_ok else 'FAIL'} "
          f"{'stamp runs ONLY behind `if not checked:`':<48} -> "
          f"{'inference first' if ordering_ok else 'STAMP WOULD RUN FIRST — silent false pass'}")

    # CHART VERSION MUST BE TRIED BEFORE appVersion, within the same source repo.
    #
    # Without this, repo-mcp-server chart 0.1.6 (appVersion 0.1.0) resolved via appVersion to tag
    # 0.1.0 = commit 832ace4f, an August extraction commit, and the gate reported the pin red on
    # three checks of which two PASS at the commit that actually cut 0.1.6. A confident verdict
    # from the wrong evidence is worse than no verdict, which is why this is asserted structurally
    # rather than left to review.
    i_cv = src.find("cv_tag, cv_sha, cv_prefixed = resolve_chart_tag(slug, chart, version)")
    i_av = src.find("av_sha = tag_sha(slug, app)")
    cv_first = i_cv >= 0 and i_av >= 0 and i_cv < i_av
    if not cv_first:
        failures.append("chartVersion-before-appVersion ordering")
    print(f"  {'ok  ' if cv_first else 'FAIL'} "
          f"{'chart version tried BEFORE appVersion':<48} -> "
          f"{'chart version first' if cv_first else 'appVersion WOULD WIN — resolves a real but WRONG commit'}")
    return failures, len(PROV_CASES) + 2


# MULTI-CHART TAG RESOLUTION. otel-collector-tailsampling 0.1.20 resolved the BARE tag `0.1.20` in
# krateo-platformops/observability -- commit 8acd78be, an old krateo-observability release at which
# charts/otel-collector-tailsampling does not exist -- and the gate reported a true statement about
# that commit as a finding about the release. The prefixed tag `<chart>-<version>` is 86a4b1db.
# Offline: tag lookup and file reads are injected, so nothing here touches the network.
_OBS = "krateo-platformops/observability"
_MC_TAGS = {
    "0.1.20": "8acd78be",                                  # the unrelated bare tag
    "otel-collector-tailsampling-0.1.20": "86a4b1db",      # the real chart release
    "0.1.5": "bare5555",                                   # bare only
    "frontend-crds-1.2.3": "fcrd1234",
}


def _chart_yaml(name, version):
    return f"apiVersion: v2\nname: {name}\nversion: {version}\n"


def _multichart_fixtures():
    """(failures, count). Prefixed-tag preference, then the commit assertion in both directions."""
    failures = []
    n = 0

    def check(label, ok, detail=""):
        nonlocal n
        n += 1
        if not ok:
            failures.append(label)
        print(f"  {'ok  ' if ok else 'FAIL'} {label:<62} {detail}")

    look = lambda slug, tag: _MC_TAGS.get(tag)
    check("prefixed tag beats a colliding bare tag",
          pc.resolve_chart_tag(_OBS, "otel-collector-tailsampling", "0.1.20", look)
          == ("otel-collector-tailsampling-0.1.20", "86a4b1db", True))
    check("bare tag is the fallback when no prefixed tag exists",
          pc.resolve_chart_tag(_OBS, "krateo-slo-rollup", "0.1.5", look) == ("0.1.5", "bare5555", False))
    check("`chart` (registry name) is used, not the component name",
          pc.resolve_chart_tag(_OBS, "frontend-crds", "1.2.3", look)
          == ("frontend-crds-1.2.3", "fcrd1234", True))
    check("neither tag exists -> unresolved",
          pc.resolve_chart_tag(_OBS, "nope", "9.9.9", look) == (None, None, False))

    chart, ver = "otel-collector-tailsampling", "0.1.20"
    siblings = {f"charts/{n}/Chart.yaml": _chart_yaml(n, "0.1.1")
                for n in ("krateo-observability", "otel-collector-daemonset")}
    old_files = dict(siblings)                                   # 8acd78be: no tailsampling
    new_files = dict(siblings)
    new_files[f"charts/{chart}/Chart.yaml"] = _chart_yaml(chart, ver)   # 86a4b1db

    def asserted(c, v, pref, files, truncated=False, extra_paths=()):
        reader = lambda path: files.get(path)
        return pc.assert_chart_at(c, v, pref, sorted(files) + list(extra_paths), truncated, reader)

    ok, why = asserted(chart, ver, False, old_files)
    check("OLD resolution (bare tag, chart ABSENT, multi-chart repo) is REFUSED", not ok, why[:60])
    ok, why = asserted(chart, ver, True, old_files)
    check("prefixed tag whose commit lacks the chart is REFUSED", not ok, why[:60])
    ok, why = asserted(chart, ver, True, new_files)
    check("correct commit (name and version match) is ACCEPTED", ok, why)
    bad = dict(new_files); bad[f"charts/{chart}/Chart.yaml"] = _chart_yaml(chart, "0.1.19")
    ok, why = asserted(chart, ver, True, bad)
    check("right dir, committed WRONG version is REFUSED", not ok, why[:60])
    bad[f"charts/{chart}/Chart.yaml"] = _chart_yaml("other-chart", ver)
    ok, why = asserted(chart, ver, True, bad)
    check("right dir, but Chart.yaml names ANOTHER chart is REFUSED", not ok, why[:60])
    ok, why = asserted(chart, ver, True, old_files, extra_paths=[f"charts/{chart}/Chart.yaml"])
    check("Chart.yaml in the tree but unreadable is REFUSED, not passed", not ok, why[:60])
    ok, why = asserted(chart, ver, False, {}, truncated=True)
    check("a TRUNCATED tree cannot prove absence -> REFUSED", not ok, why[:60])
    ok, why = asserted("clickhouse-mcp-server", "0.1.17", False,
                       {"charts/clickhouse-mcp-server/Chart.yaml": _chart_yaml("clickhouse-mcp-server", "CHART_VERSION")})
    check("placeholder version under charts/<chart>/ -> ACCEPTED, says so",
          ok and "placeholder" in why, why[:60])
    ok, why = asserted("kagent-crds", "0.1.6", False,
                       {"charts/kagent-crds/Chart.yaml": _chart_yaml("kagent-crds", "0.1.3")})
    check("bare tag at a commit whose chart is a DIFFERENT committed version -> REFUSED", not ok, why[:60])

    # Layouts other than charts/<chart>/ -- each measured in a real source repo. None may be refused.
    ok, why = asserted("nightly-review", "0.2.10", False,
                       {"helm/nightly-review/Chart.yaml": _chart_yaml("nightly-review", "CHART_VERSION"),
                        "helm/nightly-review-crds/Chart.yaml": _chart_yaml("nightly-review-crds", "CHART_VERSION")})
    check("single-chart repo, helm/<chart>/, bare tag (nightly-review) -> ACCEPTED", ok, why[:60])
    ok, why = asserted("nightly-review", "0.2.10", False,
                       {"helm/nightly-review/Chart.yaml": _chart_yaml("nightly-review", "0.2.9")})
    check("single-chart repo, committed DIFFERENT semver -> REFUSED", not ok, why[:60])
    ok, why = asserted("solo", "1.0.0", False, {"Chart.yaml": _chart_yaml("solo", "1.0.0")})
    check("single-chart repo, chart at the root -> ACCEPTED", ok, why)
    ok, why = asserted("krateo-gcp-configconnector", "0.1.5", True,
                       {"operator/krateo-gcp-configconnector/Chart.yaml":
                        _chart_yaml("krateo-gcp-configconnector", "0.1.5")})
    check("prefixed tag, chart at operator/<chart>/ (krateo-gcp-blueprint) -> ACCEPTED", ok, why[:60])
    ok, why = asserted("openstack-capabilities", "0.3.48", False,
                       {"blueprints/openstack/capabilities/Chart.yaml":
                        _chart_yaml("openstack-capabilities", "0.3.48"),
                        "charts/helm-toolkit/Chart.yaml": _chart_yaml("helm-toolkit", "0.2.0")})
    check("chart is `<group>-<dir>` at <group>/<dir>/ (krateo-openstack-blueprint) -> ACCEPTED", ok, why[:60])
    catalogue = {f"blueprints/svc{i}/chart/Chart.yaml": _chart_yaml(f"svc{i}", "1.0.0") for i in range(20)}
    ok, why = asserted("nowhere", "1.0.0", False, catalogue)
    check("catalogue repo, bare tag, nothing named -> ACCEPTED but says NOT ASSERTED",
          ok and "NOT ASSERTED" in why, why[:60])
    ok, why = asserted("nowhere", "1.0.0", True, catalogue)
    check("catalogue repo, PREFIXED tag, nothing named -> REFUSED", not ok, why[:60])

    # The wiring is asserted structurally too: a function nobody calls detects nothing.
    src = (ROOT / ".github" / "scripts" / "check-pin-ci.py").read_text()
    i_ver = src.find("verify_chart_commit(slug, cv_sha, chart, version, cv_prefixed)")
    i_ci = src.find("verdict, detail = ci_at(slug, sha, chart)")
    check("assertion runs BEFORE ci_at on a tag-resolved commit", 0 <= i_ver < i_ci)
    return failures, n


# BASE-READABILITY CASES. changed_pins() used to `continue` past a failed `git show`, so an
# unreadable base returned the same empty list as a PR changing no pin, and main() printed "no pin
# version changed" and exited 0. These build real throwaway git repos and run main() end to end.
PINS_BASE = "components:\n  - name: alpha\n    version: 1.0.0\n  - name: beta\n    version: 2.0.0\n"
CHART_BASE = "dependencies:\n  - name: core-provider\n    version: 2.13.57\n"


def _git(root, *a):
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                   check=True, capture_output=True)


def _repo(pins_base=PINS_BASE, chart_base=CHART_BASE, pins_head=PINS_BASE, chart_head=CHART_BASE,
          with_pins_in_base=True):
    d = pathlib.Path(tempfile.mkdtemp(prefix="pinci-"))
    _git(d, "init", "-q", "-b", "main")
    (d / "chart" / "files").mkdir(parents=True)
    if with_pins_in_base:
        (d / "chart/files/component-pins.yaml").write_text(pins_base)
    (d / "chart/Chart.yaml").write_text(chart_base)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "base")
    sha = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True,
                         text=True).stdout.strip()
    (d / "chart/files/component-pins.yaml").write_text(pins_head)
    (d / "chart/Chart.yaml").write_text(chart_head)
    return d, sha


def _run_main(root, base):
    """Run pin-ci's main() with cwd=root, BASE_REF=base. Returns (rc, stdout)."""
    import os
    old = os.getcwd()
    os.chdir(root)
    os.environ["BASE_REF"] = base
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            try:
                rc = pc.main()
            except Exception as e:  # the pre-fix code must FAIL the assertions, not crash the suite
                rc = f"EXC:{type(e).__name__}"
    finally:
        os.chdir(old)
    return rc, buf.getvalue()


def _base_cases():
    """(failures, count)."""
    failures = []
    n = 0

    def check(label, ok, detail=""):
        nonlocal n
        n += 1
        if not ok:
            failures.append(label)
        print(f"  {'ok  ' if ok else 'FAIL'} {label:<62} {'' if ok else detail}")

    # 1. base ref unresolvable -> REFUSAL, nonzero, names the ref, quotes git, never "nothing to check"
    d, _ = _repo()
    rc, out = _run_main(d, "origin/does-not-exist")
    check("unresolvable base ref -> exit nonzero", rc not in (0, None) and rc != 0, f"rc={rc!r}")
    check("unresolvable base ref -> says REFUSES and names the ref",
          "REFUSES" in out and "origin/does-not-exist" in out, out)
    check("unresolvable base ref -> quotes git's error / command",
          "rev-parse" in out and "exit" in out, out)
    check("unresolvable base ref -> NEVER prints 'nothing to check'",
          "nothing to check" not in out, out)

    # 2. ref resolves, PATH missing in it -> REFUSAL, a DIFFERENT message from case 1
    d, sha = _repo(with_pins_in_base=False)
    rc, out = _run_main(d, "main")
    check("path missing inside a readable base -> exit nonzero", rc not in (0, None) and rc != 0,
          f"rc={rc!r}")
    check("path missing -> names ref, resolved SHA and the path",
          "component-pins.yaml" in out and sha in out and "main" in out, out)
    check("path missing is NOT conflated with an unresolvable ref",
          "does not resolve" not in out and "cannot be read in it" in out, out)

    # 3. readable base, 0 changed -> exit 0, denominator and resolved sha printed
    d, sha = _repo()
    rc, out = _run_main(d, "main")
    check("readable base, 0 changed -> exit 0", rc == 0, f"rc={rc!r}")
    check("0 changed -> prints denominator 0 changed of 3 compared",
          "0 changed of 3 pin entries compared against main @ " + sha in out, out)
    check("0 changed -> keeps the original 'nothing to check' wording",
          "pin-ci: no pin version changed in this PR — nothing to check" in out, out)

    # 4. WHOLE-OUTCOME assertion for one fixture: exact output and exit for the 0-changed case.
    want = ("pin-ci: no pin version changed in this PR — nothing to check "
            f"(0 changed of 3 pin entries compared against main @ {sha})\n")
    check("0 changed -> the ENTIRE stdout and rc are exactly as specified",
          (rc, out) == (0, want), repr(out))

    # 5. readable base, N pins changed -> exactly those N reported (changed_pins level)
    d, sha = _repo(pins_head=PINS_BASE.replace("1.0.0", "1.0.1").replace("2.0.0", "2.1.0"),
                   chart_head=CHART_BASE.replace("2.13.57", "2.13.58"))
    res = pc.changed_pins("main", root=str(d))
    got = sorted((p["name"], p["previous"], p["version"], p["source_file"]) for p in res["pins"])
    want_pins = sorted([("alpha", "1.0.0", "1.0.1", "chart/files/component-pins.yaml"),
                        ("beta", "2.0.0", "2.1.0", "chart/files/component-pins.yaml"),
                        ("core-provider", "2.13.57", "2.13.58", "chart/Chart.yaml")])
    check("N changed -> exactly the 3 changed pins, with previous/new/file", got == want_pins,
          repr(got))
    check("N changed -> denominator 3 compared and the resolved sha",
          res["compared"] == 3 and res["base_sha"] == sha, repr((res["compared"], res["base_sha"])))
    check("N changed -> NOT silently an empty list", len(res["pins"]) == 3)

    # 6. a pin ADDED relative to base counts as changed (previous None) and is still in the denominator
    d, sha = _repo(pins_head=PINS_BASE + "  - name: gamma\n    version: 3.0.0\n")
    res = pc.changed_pins("main", root=str(d))
    check("added pin -> reported with previous None; compared = 4",
          [(p["name"], p["previous"]) for p in res["pins"]] == [("gamma", None)]
          and res["compared"] == 4, repr(res["pins"]))
    return failures, n


# ---------------------------------------------------------------------------------------------
# WAIVERS (.github/pin-ci-waivers.yaml). Each case drives the real ci_at() with a stubbed `sh`, so
# the verdict under test is the one the gate computes, not one the fixture asserts.
# ---------------------------------------------------------------------------------------------
W_SHA = "e7b1e1a9c5d0218606725e8ce7c6e6f578ccb462"
W_CHECK = "clickstack-upgrade (d41ee9dd, 2.39.1, --expect-no-restart)"
W_RUN = "46452169262"


def _stub_ci(runs, events, paths=None, runs_rc=0):
    """Stub pc.sh: check-runs [{n,c,s,u}] and actions/runs [{i,e,p}]. `paths` is {run id: workflow path};
    runs_rc != 0 makes the list of runs unreadable. Returns the restore fn."""
    real = pc.sh

    def fake(*args, check=False):
        a = " ".join(args)
        if "/check-runs" in a:
            return json.dumps(runs), 0, ""
        if "/actions/runs" in a:
            if runs_rc != 0:
                return "", runs_rc, "HTTP 502: synthetic refusal"
            rows = [{"i": i, "e": e} for i, e in events.items()]
            for r in rows:
                if paths and r["i"] in paths:
                    r["p"] = paths[r["i"]]
            return json.dumps(rows), 0, ""
        return "", 1, "unstubbed"
    pc.sh = fake
    return lambda: setattr(pc, "sh", real)


def _run(name, concl, run_id):
    return {"n": name, "c": concl, "s": "completed",
            "u": f"https://github.com/o/r/actions/runs/{run_id}/job/1"}


def _waiver(**kw):
    w = {"component": "krateo-observability", "sha": W_SHA, "run": W_RUN, "check": W_CHECK,
         "reason": "stale assertion, not a regression", "confirmed_by": "owner, 2026-11-30"}
    w.update(kw)
    return w


def _waiver_fixtures():
    failures, n = [], 0

    def check(label, ok, got=""):
        nonlocal n
        n += 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f" -> {got}"))
        if not ok:
            failures.append(label)

    def verdict_and_decision(runs, events, waivers, component="krateo-observability"):
        pc.DISPATCH_FAILS.clear()
        restore = _stub_ci(runs, events)
        try:
            v, d = pc.ci_at("o/r", W_SHA)
        finally:
            restore()
        waived, matched = pc.waiver_decision(v, waivers, component, W_SHA,
                                             pc.DISPATCH_FAILS.get(("o/r", W_SHA), []))
        return v, d, waived, matched

    own_ok = _run("test", "success", 1)
    disp_fail = _run(W_CHECK, "failure", W_RUN)
    ev = {"1": "push", W_RUN: "schedule"}

    v, d, waived, matched = verdict_and_decision([own_ok, disp_fail], ev, [_waiver()])
    check("dispatch-red WITH a matching waiver -> waived", v == "dispatch-red" and waived, (v, waived))
    line = pc.describe_waiver(matched[0]) if matched else ""
    check("  ...and the printed line carries component, sha, run, confirmer and reason",
          all(x in line for x in ("krateo-observability", W_SHA, W_RUN, "owner, 2026-11-30",
                                  "stale assertion")), line)

    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail], ev, [])
    check("dispatch-red with NO waiver -> still blocks", v == "dispatch-red" and not waived, (v, waived))

    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail], ev,
                                           [_waiver(check="some other check")])
    check("dispatch-red, waiver for a DIFFERENT check name at the same sha -> still blocks",
          v == "dispatch-red" and not waived, (v, waived))

    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail], ev, [_waiver(sha="a" * 40)])
    check("dispatch-red, waiver for a different sha -> still blocks",
          v == "dispatch-red" and not waived, (v, waived))

    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail], ev, [_waiver(run="999")])
    check("dispatch-red, waiver for a different RUN of the same check -> still blocks",
          v == "dispatch-red" and not waived, (v, waived))

    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail], ev,
                                           [_waiver(component="someone-else")])
    check("dispatch-red, waiver for a different component -> still blocks",
          v == "dispatch-red" and not waived, (v, waived))

    other = _run("another-dispatch", "failure", "777")
    v, d, waived, _ = verdict_and_decision([own_ok, disp_fail, other],
                                           dict(ev, **{"777": "workflow_dispatch"}), [_waiver()])
    check("TWO dispatch failures, only one waived -> still blocks (a waiver cannot cover its neighbour)",
          v == "dispatch-red" and not waived, (v, waived))

    # THE IMPORTANT ONE: a failed push/pull_request run, with a waiver naming that very check.
    own_bad = _run(W_CHECK, "failure", "2")
    v, d, waived, _ = verdict_and_decision([own_ok, own_bad], {"1": "push", "2": "push"}, [_waiver(run="2")])
    check("hard RED (failed push run) WITH a matching waiver -> STILL BLOCKS",
          v == "red" and not waived, (v, waived))
    v, d, waived, _ = verdict_and_decision([own_ok, own_bad, disp_fail], dict(ev, **{"2": "push"}),
                                           [_waiver(), _waiver(run="2")])
    check("hard RED alongside a waived dispatch failure -> STILL BLOCKS", v == "red" and not waived, (v, waived))
    # Defence in depth: the decision itself refuses every verdict but dispatch-red.
    fails = [{"n": W_CHECK, "run": W_RUN, "ev": "schedule"}]
    check("waiver_decision refuses any verdict other than dispatch-red",
          all(not pc.waiver_decision(vd, [_waiver()], "krateo-observability", W_SHA, fails)[0]
              for vd in ("red", "norun", "notested", "tree-tested", "testskipped", "running", "green")))

    # Malformed files fail loudly.
    good = {"waivers": [_waiver()]}
    check("a well-formed waiver parses with no errors", pc.validate_waivers(good)[1] == [], pc.validate_waivers(good))
    for field in ("component", "sha", "run", "check", "reason", "confirmed_by"):
        w = _waiver()
        del w[field]
        w2 = _waiver(**{field: "  "})
        check(f"malformed: missing/blank `{field}` -> errors",
              bool(pc.validate_waivers({"waivers": [w]})[1]) and bool(pc.validate_waivers({"waivers": [w2]})[1]))
    check("malformed: sha is not 40-hex -> error", bool(pc.validate_waivers({"waivers": [_waiver(sha="e7b1e1a9")]})[1]))
    check("malformed: non-numeric run -> error", bool(pc.validate_waivers({"waivers": [_waiver(run="abc")]})[1]))
    check("malformed: unknown field (typo) -> error", bool(pc.validate_waivers({"waivers": [dict(_waiver(), cheeck="x")]})[1]))
    check("malformed: `waivers` not a list -> error", bool(pc.validate_waivers({"waivers": {"a": 1}})[1]))
    check("malformed: stray top-level key -> error", bool(pc.validate_waivers({"waivers": [], "waiver": []})[1]))
    check("malformed: entry not a mapping -> error", bool(pc.validate_waivers({"waivers": ["x"]})[1]))
    with tempfile.TemporaryDirectory() as td:
        bad = pathlib.Path(td) / "w.yaml"
        bad.write_text("waivers: [ {unclosed\n")
        _, errs = pc.load_waivers(str(bad))
        check("malformed: unparseable YAML -> error", bool(errs), errs)
        # ...and main() itself exits non-zero rather than ignoring the file.
        saved = pc.WAIVERS_PATH
        pc.WAIVERS_PATH = str(bad)
        real_cp = pc.changed_pins
        pc.changed_pins = lambda base: {"pins": [], "compared": 0, "base_sha": "x"}
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = pc.main()
        finally:
            pc.WAIVERS_PATH, pc.changed_pins = saved, real_cp
        check("malformed file -> main() FAILS, even when no pin changed", rc == 1 and "REFUSED" in out.getvalue(), rc)
        absent = pc.load_waivers(str(pathlib.Path(td) / "none.yaml"))
        check("no waiver file -> no waivers, no error", absent == ([], []), absent)

    # Unused waiver: reported, not fatal (the report is a warning; nothing here turns it into a fail).
    stale = _waiver(sha="b" * 40)
    unused = pc.unused_waivers([_waiver(), stale], {("krateo-observability", W_SHA, W_CHECK, W_RUN)})
    check("a waiver whose sha is pinned nowhere is reported unused (and the used one is not)",
          unused == [stale], unused)
    src = (ROOT / ".github" / "scripts" / "check-pin-ci.py").read_text()
    i = src.index("for w in unused_waivers(")
    j = src.index("if failures:", i)
    check("the unused report is a ::warning:: and appends no failure",
          "::warning::" in src[i:j] and "failures.append" not in src[i:j])

    # The committed file must itself be valid.
    waivers, errs = pc.load_waivers()
    check(f"the committed pin-ci-waivers.yaml is valid ({len(waivers)} waiver(s))", not errs, errs)
    return failures, n


# ---------------------------------------------------------------------------------------------
# GitHub's own "Dependabot Updates" run (event dynamic, path dynamic/dependabot/dependabot-updates) is left out of the
# verdict when it FAILED, and NOTHING broader. Measured on krateo-platformops/observability run 51550032915.
# Each case drives the real ci_at() with a stubbed `sh`.
# ---------------------------------------------------------------------------------------------
D_RUN = "51550032915"
D_PATH = "dynamic/dependabot/dependabot-updates"


def _dependabot_fixtures():
    failures, n = [], 0

    def check(label, ok, got=""):
        nonlocal n
        n += 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f" -> {got}"))
        if not ok:
            failures.append(label)

    def verdict(runs, events, paths=None, runs_rc=0):
        restore = _stub_ci(runs, events, paths, runs_rc)
        try:
            return pc.ci_at("o/r", W_SHA)
        finally:
            restore()

    own = _run("test", "success", 1)
    dep = _run("Dependabot", "failure", D_RUN)
    v, d = verdict([own, dep], {"1": "push", D_RUN: "dynamic"}, {D_RUN: D_PATH})
    check("the failed GitHub Dependabot Updates run (dynamic + its path) is left out: green", v == "green", (v, d))
    check("... and it is NOT silent: the run number and the reason are in the output",
          D_RUN in d and "LEFT OUT" in d and "Dependabot Updates" in d, d)
    check("... and the count does not claim it passed (1 passed, not 2)", "all 1 passed" in d, d)

    v, d = verdict([own, dep], {"1": "push", D_RUN: "push"}, {D_RUN: ".github/workflows/dependabot.yml"})
    check("the same check name from a push run is red", v == "red", (v, d))
    v, d = verdict([own, dep], {"1": "push", D_RUN: "push"}, {D_RUN: D_PATH})
    check("its path with event push is red (both fields are needed)", v == "red", (v, d))
    v, d = verdict([own, dep], {"1": "push", D_RUN: "dynamic"}, {D_RUN: ".github/workflows/dependabot.yml"})
    check("event dynamic with a path inside .github/workflows stays dispatch-red", v == "dispatch-red", (v, d))
    for other in ("dynamic/dependabot/update-graph", "dynamic/github-code-scanning/codeql", "dynamic/copilot-pull-request-reviewer/x"):
        v, d = verdict([own, _run("analyze", "failure", "77")], {"1": "push", "77": "dynamic"}, {"77": other})
        check(f"event dynamic with another workflow ({other}) stays dispatch-red", v == "dispatch-red", (v, d))
    v, d = verdict([own, dep], {"1": "push", D_RUN: "dynamic"})
    check("event dynamic with no path in the answer stays dispatch-red", v == "dispatch-red", (v, d))
    v, d = verdict([own, dep], {"1": "push", D_RUN: "dynamic"}, {D_RUN: D_PATH + "/x"})
    check("a path that only STARTS like it is not enough (exact match)", v == "dispatch-red", (v, d))

    push_bad = _run("test", "failure", "2")
    v, d = verdict([push_bad, dep], {"2": "push", D_RUN: "dynamic"}, {D_RUN: D_PATH})
    check("this run plus a real failed push run is red", v == "red", (v, d))
    other_dispatch = _run("exercise", "failure", "88")
    v, d = verdict([own, dep, other_dispatch], {"1": "push", D_RUN: "dynamic", "88": "workflow_dispatch"}, {D_RUN: D_PATH})
    check("this run plus a failed workflow_dispatch run is still dispatch-red (only the Dependabot one is left out)",
          v == "dispatch-red" and "exercise" in d, (v, d))

    v, d = verdict([own, dep], {}, None, runs_rc=1)
    check("the list of runs unreadable: red as before, nothing left out", v == "red", (v, d))
    v, d = verdict([own, dep], {"1": "push", D_RUN: "dynamic"}, {D_RUN: D_PATH}, runs_rc=0)
    pc.LEFT_OUT.clear()
    v2, d2 = verdict([own, dep], {}, None, runs_rc=1)
    check("... and the earlier left-out note does not leak into the next call", "LEFT OUT" not in d2, d2)

    v, d = verdict([dep], {D_RUN: "dynamic"}, {D_RUN: D_PATH})
    check("when the left-out run is the ONLY run: notested, never green", v == "notested", (v, d))
    check("... and it says which run it left out", D_RUN in d, d)
    v, d = verdict([_run("lint", "success", "3"), dep], {"3": "push", D_RUN: "dynamic"}, {D_RUN: D_PATH})
    check("left out plus only a non-test success: notested, not green", v in ("notested", "notests", "tree-tested", "testskipped") and v != "green", (v, d))

    # THE FIXTURES CAN FAIL: with a broader rule (event only) the dispatch-red and red cases above would change.
    real = pc._is_github_dependabot_updates
    pc._is_github_dependabot_updates = lambda row: bool(row) and row.get("e") == "dynamic"
    try:
        v, _ = verdict([own, _run("analyze", "failure", "77")], {"1": "push", "77": "dynamic"}, {"77": "dynamic/github-code-scanning/codeql"})
    finally:
        pc._is_github_dependabot_updates = real
    check("control: a rule on the event alone WOULD turn another dynamic workflow green (so the cases above can fail)", v == "green", v)
    return failures, n


# The third blindness of one class (core-provider: filename lookup; portal 1.8.85: check-run name;
# krateo-observability 0.1.71: a tests/ DIRECTORY with descriptive filenames). Recognition is
# extended, never waived -- and in BOTH directions: the invocation must match, a mention must not.
OLD_TEST_CMD_RE = __import__("re").compile(
    r"(^|[\s/])test[-_][\w.-]+\.(py|sh|js|ts)"
    r"|(^|[\s/])[\w.-]+[-_]test\.(py|sh|js|ts)"
    r"|\bgo\s+test\b|\bpytest\b|\bnpm\s+(run\s+)?test\b|\byarn\s+test\b"
    r"|\bvitest\b|\bjest\b|\bhelm\s+unittest\b|\bgo\s+vet\b",
    __import__("re").I)
TESTS_DIR_POS = [  # the four real krateo-observability commands at 1b051543
    "bash charts/krateo-audit-worm/tests/e2e-kind.sh",
    "bash charts/krateo-slo-rollup/tests/e2e-kind.sh",
    "python3 tests/clickstack-upgrade-kind.py --self-test",
    "python3 tests/slo-dashboard-kind.py",
]
TESTS_DIR_EXTRA_POS = [
    "python3 -I tests/x.py", "./tests/x.sh", "set -e\ntests/run.sh", "make x && bash test/a.sh",
    "node tests/e2e.js",
]
EXISTING_POS = ["go test ./...", "helm unittest charts/x", "pytest -q", "npm test",
                "npm run test", "python3 scripts/test-foo.py", "python3 foo_test.py",
                "go vet ./...", "yarn test"]
TESTS_DIR_NEG = ["cat tests/fixtures/data.json", "cp -r tests/ /tmp/", "ls tests/",
                 "echo tests/x.py", "cat tests/README.md", "tests/README.md",
                 "grep -r foo tests/x.py"]


# ---------------------------------------------------------------------------------------------
# NON_CORRECTNESS_CHECKS: `release-notes / notes` must stop vetoing, and NOTHING else may stop.
# The two cases that carry the risk are "release-notes AND release-oci" and "release-notes AND
# lint": excluding one job must not drop the others from the failure set. Each drives the real
# ci_at() with a stubbed `sh`, and the `push` event is what the real failing run carried.
# ---------------------------------------------------------------------------------------------
RN = "release-notes / notes"


def _release_notes_fixtures():
    failures, n = [], 0

    def check(label, ok, got=""):
        nonlocal n
        n += 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f" -> {got}"))
        if not ok:
            failures.append(label)

    def verdict(runs, events, sha="a" * 40):
        restore = _stub_ci(runs, events)
        try:
            return pc.ci_at("o/r", sha)
        finally:
            restore()

    test_ok = _run("test", "success", 1)
    lint_ok = _run("lint", "success", 2)
    notes_bad = _run(RN, "failure", 3)
    ev = {"1": "push", "2": "push", "3": "push", "4": "push", "5": "push"}

    v, d = verdict([test_ok, lint_ok, notes_bad], ev)
    check("ONLY release-notes failed -> green (the new behaviour)", v == "green", (v, d))
    check("  ... and the ignored failure is PRINTED, not silent", RN in d and "IGNORED" in d, d)

    v, d = verdict([test_ok, lint_ok, _run("release-oci", "failure", 4), notes_bad], ev)
    check("release-notes AND release-oci failed -> STAYS red", v == "red" and "release-oci" in d, (v, d))
    check("  ... release-oci is named as the failure", "release-oci" in d, d)

    v, d = verdict([test_ok, _run("lint", "failure", 2), notes_bad], ev)
    check("release-notes AND lint failed -> STAYS red", v == "red" and "lint" in d, (v, d))

    v, d = verdict([test_ok, lint_ok, _run("release-oci", "failure", 4)], ev)
    check("release-oci alone failed -> red (unchanged)", v == "red", (v, d))

    v, d = verdict([test_ok, lint_ok, _run("release-tag", "failure", 4), notes_bad], ev)
    check("release-notes AND release-tag failed -> STAYS red (release-tag is not excluded)",
          v == "red", (v, d))

    v, d = verdict([test_ok, lint_ok, _run("release-notes / other", "failure", 4)], ev)
    check("a DIFFERENT job under the release-notes workflow is NOT excluded (exact name, no prefix)",
          v == "red", (v, d))

    v, d = verdict([test_ok, lint_ok, _run("release-notes", "failure", 4)], ev)
    check("the bare name `release-notes` is NOT excluded (exact name)", v == "red", (v, d))

    v, d = verdict([test_ok, lint_ok], ev)
    check("no failures -> green (unchanged), nothing reported ignored",
          v == "green" and "IGNORED" not in d, (v, d))

    # An UNREADABLE events map ({}) must not turn a red commit green; the exclusion sits before it.
    v, d = verdict([test_ok, _run("lint", "failure", 2), notes_bad], {})
    check("release-notes AND lint failed, run events UNREADABLE -> STAYS red", v == "red", (v, d))
    v, d = verdict([test_ok, lint_ok, notes_bad], {})
    check("ONLY release-notes failed, run events unreadable -> green (events are only read for failures)",
          v == "green", (v, d))

    # The exclusion removes a veto, it does not supply evidence: later verdicts still apply.
    v, d = verdict([lint_ok, notes_bad], ev)
    check("ONLY release-notes failed but NOTHING tests the code -> not green (still notested-class)",
          v != "green" and v != "red", (v, d))
    pend = dict(_run("lint", "success", 2), s="in_progress", c=None)
    v, d = verdict([test_ok, pend, notes_bad], ev)
    check("ONLY release-notes failed and another job still running -> running", v == "running", (v, d))

    # UNREADABLE: never silently green. Both stubs predate any exclusion logic.
    real = pc.sh
    try:
        pc.sh = lambda *a, check=False: ("", 1, "HTTP 403")
        v, d = pc.ci_at("o/r", "b" * 40)
        check("check-runs UNREADABLE (403) -> norun, with the reason", v == "norun" and "403" in d, (v, d))
        pc.sh = lambda *a, check=False: ("[]", 0, "")
        v, d = pc.ci_at("o/r", "c" * 40)
        check("NO check-run at all -> norun", v == "norun", (v, d))
        pc.sh = lambda *a, check=False: ("not json", 0, "")
        v, d = pc.ci_at("o/r", "d" * 40)
        check("check-runs UNPARSEABLE -> norun", v == "norun", (v, d))
    finally:
        pc.sh = real

    # The release-notes failure ALONE must not manufacture a pass out of a repo with only that.
    v, d = verdict([notes_bad], ev)
    check("a commit whose ONLY check-run is the failed release-notes -> not green", v != "green", (v, d))

    # The waiver mechanism must be untouched: a dispatch-red release-notes is still excluded
    # (it is not a failure at all) and a dispatch failure of another job is still dispatch-red.
    v, d = verdict([test_ok, _run("x", "failure", 6)], dict(ev, **{"6": "workflow_dispatch"}))
    check("a dispatch failure of another job is still dispatch-red (waiver path untouched)",
          v == "dispatch-red", (v, d))
    return failures, n


def _tests_dir_fixtures():
    failures, n = [], 0

    def check(label, ok):
        nonlocal n
        n += 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}")
        if not ok:
            failures.append(label)

    for c in TESTS_DIR_POS + TESTS_DIR_EXTRA_POS:
        check(f"tests/ dir invocation recognised: {c!r}", bool(pc.TEST_CMD_RE.search(c)))
    for c in TESTS_DIR_POS:  # the falsifier: the NEW alternative is what changed the answer
        check(f"falsifier: OLD regex misses {c!r}", not OLD_TEST_CMD_RE.search(c))
    for c in EXISTING_POS:
        check(f"existing convention still recognised: {c!r}", bool(pc.TEST_CMD_RE.search(c)))
    for c in TESTS_DIR_NEG:
        check(f"mention, not a run, NOT recognised: {c!r}", not pc.TEST_CMD_RE.search(c))
    return failures, n


MATRIX_DOC = {"jobs": {
    "clickstack-upgrade": {"strategy": {"matrix": {"v": [1]}}, "steps": [
        {"run": "python3 tests/clickstack-upgrade-kind.py"}]},
    "build": {"steps": [{"run": "make build"}]},
    "build-linux": {"name": "build (linux)", "steps": [{"run": "go test ./..."}]},
    "lint": {"steps": [{"run": "make lint"}]},
}}


def _old_jobs_that_ran(doc, ran):  # the derivation before the matrix-suffix candidate
    out = []
    for k, j in (doc.get("jobs") or {}).items():
        label = str(j.get("name") or k)
        if label in ran or k in ran:
            out.append((label, k, j))
    return out


def _matrix_fixtures():
    failures, n = [], 0

    def check(label, ok):
        nonlocal n
        n += 1
        print(f"  {'ok  ' if ok else 'FAIL'} {label}")
        if not ok:
            failures.append(label)

    mx = "clickstack-upgrade (0516cd2ef10fba2c97ccbf9e192922b4aaf7297b, 2.35.0)"
    got = [l for l, _, _ in pc._jobs_that_ran(MATRIX_DOC, {mx})]
    check("a matrix-labelled check-run resolves to its job", got == ["clickstack-upgrade"])
    check("falsifier: the old derivation does not resolve the matrix check-run",
          _old_jobs_that_ran(MATRIX_DOC, {mx}) == [])
    got = [l for l, _, _ in pc._jobs_that_ran(MATRIX_DOC, {"build (linux)"})]
    check("a display name ending in parentheses still matches itself", "build (linux)" in got)
    check("the stripped candidate only ADDS: the sibling `build` is a candidate but runs no test",
          "build" in got and not any(pc.TEST_CMD_RE.search(s.get("run", ""))
                                     for l, _, j in pc._jobs_that_ran(MATRIX_DOC, {"build (linux)"})
                                     if l == "build" for s in j["steps"]))
    got = [l for l, _, _ in pc._jobs_that_ran(MATRIX_DOC, {"lint"})]
    check("a plain name still matches only itself", got == ["lint"])
    check("an unrelated check-run matches nothing", pc._jobs_that_ran(MATRIX_DOC, {"zzz (1)"}) == [])
    return failures, n


def main():
    failures = []
    for label, text, targets, want in CASES:
        got = pc._resolve_make_targets(text, targets)
        ok = bool(got) == want
        if not ok:
            failures.append(label)
        print(f"  {'ok  ' if ok else 'FAIL'} {label:<48} -> {got!r}")

    # The asymmetry this guard is built on, asserted rather than assumed: the widening must not
    # make an untested green job pass.
    assert pc._resolve_make_targets(NO_TESTS, ["ci"]) is None, \
        "a make target that runs no tests must NOT be reported as tested"
    assert pc._resolve_make_targets(VET_ONLY, ["ci"]) is None, \
        "go vet runs no test code — a vet-only chain must NOT be reported as tested"

    # An UNRESOLVABLE makefile must be distinguishable from an untested one. Returning None for
    # both would reproduce the original defect in a new place: blindness reported as a finding.
    inc = pc._resolve_make_targets(INCLUDED, ["ci"])
    ok = inc is pc.UNRESOLVABLE
    print(f"  {'ok  ' if ok else 'FAIL'} {'an include yields UNRESOLVABLE, not None':<48} -> "
          f"{'UNRESOLVABLE' if ok else repr(inc)}")
    if not ok:
        failures.append("include must yield UNRESOLVABLE, not None")
    assert inc is not None, "an included makefile must not read as 'no tests'"

    print()
    prov_failures, prov_n = _provenance_fixtures()
    failures.extend(prov_failures)
    print()
    mc_failures, mc_n = _multichart_fixtures()
    failures.extend(mc_failures)
    print()
    base_failures, base_n = _base_cases()
    failures.extend(base_failures)
    print()
    w_failures, w_n = _waiver_fixtures()
    failures.extend(w_failures)
    print()
    td_failures, td_n = _tests_dir_fixtures()
    failures.extend(td_failures)
    print()
    mx_failures, mx_n = _matrix_fixtures()
    failures.extend(mx_failures)
    print()
    rn_failures, rn_n = _release_notes_fixtures()
    failures.extend(rn_failures)
    print()
    db_failures, db_n = _dependabot_fixtures()
    failures.extend(db_failures)
    if failures:
        print(f"::error::{len(failures)} fixture(s) failed: {', '.join(failures)}")
        return 1
    print(f"check-pin-ci-fixtures: OK — {len(CASES)} Makefile cases + {prov_n} provenance "
          f"cases + {mc_n} multi-chart-tag cases + {base_n} base-readability cases + {w_n} waiver cases + {td_n} tests-dir recognition cases + {mx_n} matrix-label cases + {rn_n} release-notes-exclusion cases, both directions + {db_n} dependabot-updates cases, "
          f"no network")
    return 0


if __name__ == "__main__":
    sys.exit(main())
