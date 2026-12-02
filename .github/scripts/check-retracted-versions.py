#!/usr/bin/env python3
"""CI guard: a pin must not point at a version its OWN REPO has retracted.

WHY THIS EXISTS, and it is a specific failure rather than a hypothetical.
installer#675 pinned frontend/frontend-crd/builder-gate 1.8.22 -> 1.8.24 at
2026-11-05T12:58:05Z. The frontend session had asked, in writing, that 1.8.24 NOT be pinned:
it was cut from their main before #624 merged, so its `allowedResources` enum carries 47
values where main carries 54 (missing columns, datagrids, eventlists, navmenus, routes,
routesloaders, tablists). That request reached one session and not the other, and NOTHING IN
EITHER REPO RECORDED IT -- 1.8.24's GitHub release is an ordinary one, prerelease=false with
normal notes, and a grep of frontend main found no marker. frontend confirmed that directly.

It was caught only because a human-equivalent read main's pins before cutting a tag and
noticed a commit they had not made. That is not a control; that is luck. Measured exposure
had it shipped: 057 and demo were both 0 objects outside the 47 (frontend's census: 326
values / 683 objects, and 298 values / 596 objects), so neither cluster I roll would have
broken. alpitour had THREE objects outside it -- Page/blueprints-page and
Page/compositions-page on `datagrids`, RoutesLoader/routes-loader on `routes`. And a CRD
tightening bites AT THE NEXT WRITE, not at the CRD apply, because stored objects are not
revalidated: the symptom would have been a failed helm release for whichever component next
wrote one of those kinds, surfacing long after the roll that caused it.

THE CONTRACT, as frontend specified it:

    retracted:
      - version: 1.8.24
        charts: [frontend-crds]
        use: 1.8.26
        reason: ...

MATCH ON THE `chart:` FIELD OF component-pins.yaml, NOT THE COMPONENT NAME. This is the
subtlety frontend called out and a test on their side refuses the wrong one: the component is
named `frontend-crd`, the chart is `frontend-crds`. Matching on the component name finds
nothing and the gate would pass silently -- the worst possible outcome for a guard. A pin with
no explicit `chart:` defaults to its component name, which is also correct, because for those
components the two coincide.

ONLY THE LISTED CHARTS ARE RETRACTED. frontend lists `frontend-crds` alone for 1.8.24: the app
and builder-gate at 1.8.24 do not carry the defect. So a retraction is (chart, version), never
a version across every chart that shares it.

FAILS CLOSED, like lint-pinned-crds. If the file cannot be read -- network, 404, bad YAML --
this gate FAILS rather than passing. A retraction list that silently becomes empty is worse
than none, because it reports safety it never checked. The one exception is the deliberate
pre-enable state below.

NAMES THE REF IT READ. `main` moves, so a run that says "read from main" is unfalsifiable a day
later. This resolves main to a commit SHA first and prints it, so the provenance is checkable.
That was frontend's own improvement on an earlier suggestion of mine, and it is better than
what I proposed.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

PINS = Path("chart/files/component-pins.yaml")
CHART = Path("chart/Chart.yaml")
SOURCES = Path(".github/retraction-sources.yaml")
RAW = "https://raw.githubusercontent.com/%s/%s/retracted-versions.yaml"
API_REF = "https://api.github.com/repos/%s/commits/main"

# The ENFORCE flag is GONE as of 2026-11-14. It existed because a gate that fails closed on a
# file not yet published would block every PR here for a reason unrelated to the PR -- true while
# frontend#628 was open, and it was flipped to True on 2026-11-05 when their list went live. With
# per-publisher sources that tolerance has a better home: a repo is only listed in SOURCES once
# its list exists, and an unlisted repo is simply not read. So a 404 on a LISTED repo now always
# fails closed, and the flag is one fewer thing that can be left in the wrong position. The
# reason a 404 must fail has not changed: a list that disappears is indistinguishable from every
# pin being clean, and the second is what a tolerated 404 would silently report.


def _get(url, token=None, accept=None):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "krateo-installer-ci")
    if accept:
        req.add_header("Accept", accept)
    if token:
        req.add_header("Authorization", "Bearer %s" % token)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8")


def resolve_sha(repo, token):
    """Resolve a repo's main to a commit SHA so the output names the ref it actually read."""
    try:
        return json.loads(_get(API_REF % repo, token, "application/vnd.github+json"))["sha"]
    except Exception as e:
        print("  could not resolve %s main to a commit: %s" % (repo, e))
        return None


def load_sources():
    """[(repo, {charts})] -- who publishes a list, and what each may speak for. None if broken."""
    if not SOURCES.is_file():
        return None
    try:
        d = yaml.safe_load(SOURCES.read_text()) or {}
    except Exception:
        return None
    out = []
    for src in (d.get("sources") or []):
        if not isinstance(src, dict) or not src.get("repo"):
            return None
        out.append((str(src["repo"]), {str(c) for c in (src.get("charts") or [])}))
    return out


def entry_versions(entry):
    """The versions an entry retracts, or None when its shape is invalid.

    `version: X` for one, or `versions: [X, Y, ...]` for several. A retracted RANGE is written
    as the explicit list of versions in it, NOT as bounds: comparing semver would add a way to
    be wrong (2.13.9 vs 2.13.90) to a file whose whole job is to be exact.

    Both keys at once is ambiguous and neither is empty. Either is an ERROR, never a skipped
    entry -- an entry this gate quietly ignores is an entry nobody is enforcing, which is the
    failure mode the list exists to remove.
    """
    one, many = entry.get("version"), entry.get("versions")
    if one is not None and many is not None:
        return None
    if one is not None:
        return [str(one)]
    if isinstance(many, list) and many:
        return [str(v) for v in many]
    return None


def _merge_base():
    """The PR's merge base, or None when this is not a pull request."""
    base = os.environ.get("GITHUB_BASE_REF")
    if not base:
        return None  # not a PR: check everything instead
    r = subprocess.run(["git", "merge-base", "origin/%s" % base, "HEAD"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def _at(ref, path):
    """`path` as of `ref`, parsed, or None when it cannot be read."""
    r = subprocess.run(["git", "show", "%s:%s" % (ref, path)], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return yaml.safe_load(r.stdout) or {}
    except Exception:
        return None


def changed_pins():
    """The pins this PR changes, against the merge base. Empty on a push to main."""
    mb = _merge_base()
    if mb is None:
        return None
    od = _at(mb, PINS)
    if od is None:
        return None
    oc = od.get("components") if isinstance(od, dict) else od
    before = {c["name"]: c.get("version") for c in (oc or [])}
    now = load_pins()
    return {n: v for n, v in now.items() if before.get(n) != v}


def load_deps():
    """Chart.yaml dependency name -> version.

    The bootstrap subcharts live HERE and never in the pin file, so a gate reading only the pins
    cannot see them. core-provider and core-provider-crds are the live example: core-provider
    asked that 2.13.85-2.13.94 never be pinned, and before this change a retraction entry for
    them would have matched nothing and the gate would have passed -- silently, which for a guard
    is the worst outcome there is.
    """
    if not CHART.is_file():
        return {}
    d = yaml.safe_load(CHART.read_text()) or {}
    deps = d.get("dependencies") if isinstance(d, dict) else None
    out = {}
    for c in (deps or []):
        if isinstance(c, dict) and c.get("name"):
            out[str(c["name"])] = c.get("version")
    return out


def changed_deps():
    """The Chart.yaml dependencies this PR changes, against the merge base."""
    mb = _merge_base()
    if mb is None:
        return None
    od = _at(mb, CHART)
    if od is None:
        return None
    before = {}
    for c in ((od.get("dependencies") or []) if isinstance(od, dict) else []):
        if isinstance(c, dict) and c.get("name"):
            before[str(c["name"])] = c.get("version")
    now = load_deps()
    return {n: v for n, v in now.items() if before.get(n) != v}


def index_entries(entries, repo=None, allowed=None):
    """((chart, version) -> (entry, repo)), and a list of shape/authority errors.

    `allowed` is the chart set this publisher may retract. An entry outside it is an error here,
    on the CONSUMER side, as well as in the publisher's own guard test -- a list that can retract
    anything is a list anyone can use to block anyone.
    """
    index, errs = {}, []
    for e in (entries or []):
        if not isinstance(e, dict):
            errs.append("%s: an entry is not a mapping" % repo)
            continue
        vers = entry_versions(e)
        if vers is None:
            errs.append("%s: entry for charts %s must carry exactly one of `version:` or a "
                        "non-empty `versions:`" % (repo, e.get("charts") or "(none)"))
            continue
        charts = [str(c) for c in (e.get("charts") or [])]
        if not charts:
            errs.append("%s: entry for %s names no charts" % (repo, vers))
            continue
        for ch in charts:
            if allowed is not None and ch not in allowed:
                errs.append("%s retracts chart %r, which it is NOT declared to publish "
                            "(declared: %s)" % (repo, ch, ", ".join(sorted(allowed)) or "none"))
                continue
            for v in vers:
                index[(ch, v)] = (e, repo)
    return index, errs


def evaluate(scope, charts, index):
    """[(name, chart, version, entry, repo)] for each `scope` member at a retracted version."""
    bad = []
    for name, ver in sorted((scope or {}).items()):
        chart = charts.get(name, name)
        hit = index.get((chart, str(ver)))
        if hit:
            entry, repo = hit
            bad.append((name, chart, ver, entry, repo))
    return bad


def load_pins():
    d = yaml.safe_load(PINS.read_text()) or {}
    comps = d.get("components") if isinstance(d, dict) else d
    return {c["name"]: c.get("version") for c in (comps or [])}


def pin_charts():
    """component name -> the chart it resolves to. Defaults to the component name."""
    d = yaml.safe_load(PINS.read_text()) or {}
    comps = d.get("components") if isinstance(d, dict) else d
    return {c["name"]: (c.get("chart") or c["name"]) for c in (comps or [])}


def select_scope(pins, deps, changed_p, changed_d):
    """(scope, origin): what this run checks, and which file each member is declared in.

    A pull request checks only the pins and dependencies it CHANGES against its merge base. When
    either changed-set is None (not a PR, or a base file unreadable) it checks everything.
    Pure, so the self-test can pin the changed-only behaviour without git.
    """
    if changed_p is None or changed_d is None:
        scope = dict(pins)
        scope.update(deps)
        origin = {n: str(PINS) for n in pins}
        origin.update({n: str(CHART) for n in deps})
        return scope, origin
    scope = dict(changed_p)
    scope.update(changed_d)
    origin = {n: str(PINS) for n in changed_p}
    origin.update({n: str(CHART) for n in changed_d})
    return scope, origin


def coverage(scope, charts, sources):
    """(checked, not_checked): scope members a declared publisher can speak for, and those none can.

    A member is CHECKABLE only when its CHART (not its component name) is in some declared
    source's chart set -- the same key evaluate() matches on. Everything else in `scope` is
    matched against an index that can never hold its chart, so reporting it as "checked" is a
    false denominator. Both lists are sorted by component name. Pure, so the self-test can hand
    it constructed pins and sources. Raises when the two lists do not sum to the scope: two
    numbers that do not add up must not be printed.
    """
    declared = set()
    for _, cs in sources:
        declared |= set(cs)
    checked, not_checked = [], []
    for name in sorted(scope or {}):
        (checked if charts.get(name, name) in declared else not_checked).append(name)
    if len(checked) + len(not_checked) != len(scope or {}):
        raise AssertionError("coverage does not reconcile: %d + %d != %d"
                             % (len(checked), len(not_checked), len(scope or {})))
    return checked, not_checked


def coverage_lines(scope, charts, sources, n_entries):
    """The success text: what was checked, and the NAMED population that was not."""
    checked, not_checked = coverage(scope, charts, sources)
    out = ["retracted-versions: OK -- %d of %d pin(s)/dependency(ies) checked against %d "
           "retraction entry(ies) from %d publisher(s), matched on the chart field rather than "
           "the component name." % (len(checked), len(scope), n_entries, len(sources))]
    if not_checked:
        names = ["%s (chart %s)" % (n, charts[n]) if charts.get(n, n) != n else n
                 for n in not_checked]
        out.append("NOT CHECKED: %d pin(s)/dependency(ies) whose chart no declared publisher "
                   "speaks for, so a retraction of any of these would be invisible here "
                   "(alphabetical by component name): %s" % (len(not_checked), ", ".join(names)))
    return out


def refusal_scope_line(scope, charts, sources):
    """One line for a REFUSAL: how much of the scope was examined. Never names the members.

    A refusal names the bad pin and implies it is the only finding; this says how many members
    no declared publisher could speak for, without burying the error under their names.
    """
    checked, not_checked = coverage(scope, charts, sources)
    return ("  scope: %d of %d pin(s)/dependency(ies) checked; %d not checked (no declared "
            "publisher speaks for their chart; names are listed on a passing run)"
            % (len(checked), len(scope), len(not_checked)))


def failure_lines(bad, origin):
    """The refusal text for each retracted pin, one string per printed line."""
    out = []
    for name, chart, ver, hit, repo in bad:
        out.append("  FAIL  %s points chart %s at %s, RETRACTED by its publisher %s "
                   "(this repo declares it in %s)" % (name, chart, ver, repo, origin.get(name, PINS)))
        out.append("          use instead: %s" % (hit.get("use") or "<not stated>"))
        out.append("          reason: %s" % (hit.get("reason") or "<not stated>"))
    return out


def main() -> int:
    if not PINS.is_file():
        print("::error::%s not found -- run from the repo root" % PINS)
        return 1
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    sources = load_sources()
    if sources is None:
        print("::error::%s is missing or malformed -- FAILING CLOSED. Without it this gate does "
              "not know whose retraction lists to read." % SOURCES)
        return 1
    if not sources:
        print("::error::%s declares no sources -- FAILING CLOSED. An empty source list reads "
              "exactly like every pin being clean." % SOURCES)
        return 1

    index, n_entries, shape_errors = {}, 0, []
    for repo, allowed in sources:
        sha = resolve_sha(repo, token)
        print("  %s -> %s" % (repo, RAW % (repo, sha or "main")))
        print("    ref: %s" % (("main @ %s" % sha[:7]) if sha
                               else "main (UNRESOLVED -- provenance not checkable)"))
        try:
            body = _get(RAW % (repo, sha or "main"), token)
        except urllib.error.HTTPError as e:
            print("::error::%s's retraction list is unreadable (HTTP %s) -- FAILING CLOSED. A "
                  "list that silently reads as empty reports a safety it never checked. If this "
                  "repo has not published one yet, remove it from %s rather than tolerating the "
                  "404." % (repo, e.code, SOURCES))
            return 1
        except Exception as e:
            print("::error::%s's retraction list is unreadable (%s) -- FAILING CLOSED."
                  % (repo, e))
            return 1
        try:
            doc = yaml.safe_load(body) or {}
        except Exception as e:
            print("::error::%s's retraction list is not valid YAML (%s) -- FAILING CLOSED."
                  % (repo, e))
            return 1
        entries = doc.get("retracted") or []
        idx, errs = index_entries(entries, repo, allowed)
        n_versions = len({v for _, v in idx})
        print("    entries: %d covering %d version(s); may retract: %s"
              % (len(entries), n_versions, ", ".join(sorted(allowed)) or "NOTHING"))
        shape_errors.extend(errs)
        clash = sorted(set(idx) & set(index))
        if clash:
            shape_errors.append("%s retracts %s, which another declared publisher already "
                                "retracts -- two publishers claim the same chart" % (repo, clash))
        index.update(idx)
        n_entries += len(entries)

    if shape_errors:
        for e in shape_errors:
            print("  SHAPE  %s" % e)
        print("::error::a retraction list is malformed, or retracts a chart its publisher is not "
              "declared to own -- FAILING CLOSED. An entry this gate skips is an entry nobody is "
              "enforcing, which is the failure the list exists to remove.")
        return 1

    pins, deps = load_pins(), load_deps()
    charts = dict(pin_charts())
    for n in deps:
        charts.setdefault(n, n)  # a Chart.yaml dependency's chart IS its name
    collisions = sorted(set(pins) & set(deps))
    if collisions:
        print("::error::%s appear in BOTH %s and %s. A retraction would be checked against one "
              "file's version and fixed in the other's, so this is an error rather than a "
              "precedence rule." % (collisions, PINS, CHART))
        return 1

    cp, cd = changed_pins(), changed_deps()
    scope, origin = select_scope(pins, deps, cp, cd)
    if cp is None or cd is None:
        print("  scope: EVERY pin and Chart.yaml dependency (%d + %d) -- not a pull request, or "
              "a base file could not be read" % (len(pins), len(deps)))
    else:
        print("  scope: %d changed by this PR -- %d pin(s), %d Chart.yaml dependency(ies)%s"
              % (len(scope), len(cp), len(cd),
                 (" -- " + ", ".join(sorted(scope))) if scope else ""))

    bad = evaluate(scope, charts, index)

    for line in failure_lines(bad, origin):
        print(line)

    if bad:
        print(refusal_scope_line(scope, charts, sources))
        print("::error::retracted-versions: a pin points at a version its own repo has "
              "retracted. This is the installer#675 class: frontend asked that 1.8.24 not be "
              "pinned, nothing in either repo recorded it, and it was pinned anyway and caught "
              "only by someone reading main's pins before a tag. Bump to the `use` version.")
        return 1

    print()
    for line in coverage_lines(scope, charts, sources, n_entries):
        print(line)
    print("WHAT THIS DOES NOT COVER: a repo absent from %s is not read at all, so its "
          "retractions are invisible here. Declared today: %s."
          % (SOURCES, ", ".join(r for r, _ in sources)))
    return 0


def self_test():
    """Offline. Proves the Chart.yaml scope is real and that the matcher can still fail."""
    ok = True

    # 1. The real worktree, through the readers main() uses. Non-vacuity: if either file stops
    #    yielding members, every case below passes while measuring nothing.
    pins, deps = load_pins(), load_deps()
    good = bool(pins) and bool(deps)
    print("%s  worktree: %d pin(s) from %s, %d dependency(ies) from %s"
          % ("ok  " if good else "FAIL", len(pins), PINS, len(deps), CHART))
    if not good:
        return False
    for n in ("core-provider", "core-provider-crds"):
        present = n in deps
        print("%s  %s reachable via %s: %s" % ("ok  " if present else "FAIL", n, CHART, present))
        if not present:
            ok = False
    both = sorted(set(pins) & set(deps))
    print("%s  no name in both files: %s" % ("ok  " if not both else "FAIL", both or "none"))
    if both:
        ok = False

    charts = dict(pin_charts())
    for n in deps:
        charts.setdefault(n, n)
    everything = dict(pins)
    everything.update(deps)

    def idx(entries, repo="krateo-platformops/x", allowed=None):
        i, e = index_entries(entries, repo, allowed)
        return i, e

    # 2. A retraction of a Chart.yaml DEPENDENCY must be caught. Structurally impossible before
    #    2026-11-14: core-provider is not a pin, so nothing matched it.
    i, e = idx([{"version": deps["core-provider"], "charts": ["core-provider"],
                 "use": "2.13.95", "reason": "synthetic"}])
    hit = evaluate(everything, charts, i)
    good = len(hit) == 1 and not e
    print("%s  synthetic retraction of a Chart.yaml dependency caught: %d (want 1), %d error(s)"
          % ("ok  " if good else "FAIL", len(hit), len(e)))
    if not good:
        ok = False

    # 3. The SAME chart at a version nothing points at must NOT match, or case 2 only proves the
    #    matcher keys on the chart name.
    i, _ = idx([{"version": "0.0.0-nonexistent", "charts": ["core-provider"]}])
    miss = evaluate(everything, charts, i)
    print("%s  same chart at an unused version not matched: %d (want 0)"
          % ("ok  " if not miss else "FAIL", len(miss)))
    if miss:
        ok = False

    # 4. `versions:` -- a retracted RANGE as the explicit list of versions in it. This is the
    #    shape core-provider needs for 2.13.85-2.13.94, ten versions in one entry. Both the
    #    pinned version and a version NOT in the list are checked, so a list that matched
    #    everything would fail here.
    live = deps["core-provider"]
    i, e = idx([{"versions": ["2.13.85", "2.13.86", live], "charts": ["core-provider"],
                 "use": "2.13.95", "reason": "synthetic range"}])
    hit = evaluate(everything, charts, i)
    i2, _ = idx([{"versions": ["2.13.85", "2.13.86"], "charts": ["core-provider"]}])
    miss2 = evaluate(everything, charts, i2)
    good = len(hit) == 1 and not miss2 and not e
    print("%s  `versions:` list: pinned version caught %d (want 1), unpinned-only list "
          "matched %d (want 0)" % ("ok  " if good else "FAIL", len(hit), len(miss2)))
    if not good:
        ok = False

    # 5. An entry's SHAPE must be an error, never a silent skip: both keys, or neither.
    _, e_both = idx([{"version": "1.0.0", "versions": ["1.0.0"], "charts": ["core-provider"]}])
    _, e_none = idx([{"charts": ["core-provider"]}])
    _, e_empty = idx([{"versions": [], "charts": ["core-provider"]}])
    _, e_nochart = idx([{"version": "1.0.0"}])
    good = all(len(x) == 1 for x in (e_both, e_none, e_empty, e_nochart))
    print("%s  invalid entry shapes are errors, not skips: both=%d neither=%d empty=%d "
          "nocharts=%d (want 1 each)" % ("ok  " if good else "FAIL", len(e_both), len(e_none),
                                         len(e_empty), len(e_nochart)))
    if not good:
        ok = False

    # 6. A publisher may only retract charts it is declared to publish -- enforced HERE, not
    #    only in the publisher's own test. And the error must not quietly index the entry anyway.
    i, e_auth = idx([{"version": live, "charts": ["core-provider"]}],
                    repo="krateo-platformops/frontend", allowed={"frontend", "frontend-crds"})
    leaked = evaluate(everything, charts, i)
    good = len(e_auth) == 1 and not leaked
    print("%s  a publisher retracting a chart it does not own: %d error(s) (want 1), %d "
          "match(es) leaked (want 0)" % ("ok  " if good else "FAIL", len(e_auth), len(leaked)))
    if not good:
        ok = False
    i, e_okauth = idx([{"version": pins["frontend-crd"], "charts": ["frontend-crds"]}],
                      repo="krateo-platformops/frontend",
                      allowed={"frontend", "frontend-crds", "builder-gate"})
    good = not e_okauth and len(evaluate(pins, charts, i)) == 1
    print("%s  the same publisher retracting a chart it DOES own is accepted: %s"
          % ("ok  " if good else "FAIL", good))
    if not good:
        ok = False

    # 7. frontend's chart-vs-component subtlety, still enforced after the refactor.
    if "frontend-crd" in pins:
        v = pins["frontend-crd"]
        i1, _ = idx([{"version": v, "charts": ["frontend-crds"]}])
        i2, _ = idx([{"version": v, "charts": ["frontend-crd"]}])
        by_chart, by_comp = evaluate(pins, charts, i1), evaluate(pins, charts, i2)
        good = len(by_chart) == 1 and not by_comp
        print("%s  frontend-crd matched by CHART, not component: chart=%d comp=%d (want 1, 0)"
              % ("ok  " if good else "FAIL", len(by_chart), len(by_comp)))
        if not good:
            ok = False
    else:
        print("FAIL  frontend-crd is not pinned -- case 7 cannot run")
        ok = False

    # 8. An empty list matches nothing and does not throw.
    i, e = idx([])
    none = evaluate(everything, charts, i)
    print("%s  empty retraction list matches nothing: %d (want 0), %d error(s)"
          % ("ok  " if (not none and not e) else "FAIL", len(none), len(e)))
    if none or e:
        ok = False

    # 9. SOURCES itself: it is an input to this gate, and a malformed one must fail rather than
    #    read as "no publishers". The declared chart set is frontend's own, confirmed by them.
    src = load_sources()
    good = src is not None and len(src) >= 1
    print("%s  %s parses: %s" % ("ok  " if good else "FAIL", SOURCES,
                                 [(r, len(c)) for r, c in (src or [])]))
    if not good:
        ok = False
    else:
        fe = [c for r, c in src if r == "krateo-platformops/frontend"]
        want = {"frontend", "frontend-crds", "builder-gate"}
        good = len(fe) == 1 and fe[0] == want
        print("%s  frontend declared for exactly %s: %s"
              % ("ok  " if good else "FAIL", sorted(want), sorted(fe[0]) if fe else None))
        if not good:
            ok = False

    # 10. The REFUSAL, end to end through the gate's own functions. Everything above proves the
    #     matcher can match; nothing above shows what a refused pin looks like, or that the
    #     changed-only scope and the unlisted-publisher hole are what they are documented to be.
    #     Synthetic data shaped like oasgen's real list (1.0.1 retracted, use: 1.0.0).
    ok = _refusal_cases(charts, everything) and ok

    print("\nself-test: %s" % ("PASS" if ok else "FAIL"))
    return ok


def _refusal_cases(real_charts, everything):
    """Cases asserted both ways. Calls index_entries, evaluate, select_scope and failure_lines --
    the same functions main() calls -- on in-memory data. No network, no git, no files read
    except through pin_charts() for the real component->chart map."""
    res = {"cases": 0, "fals": 0, "fail": 0}

    def check(label, cond, falsifier=False):
        res["cases"] += 1
        res["fals"] += 1 if falsifier else 0
        if not cond:
            res["fail"] += 1
        print("%s  %s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", label))

    repo = "krateo-platformops/oasgen-provider"
    owns = {"oasgen-provider", "oasgen-provider-crds", "controller-render-service"}
    entry = {"version": "1.0.1", "charts": sorted(owns), "use": "1.0.0",
             "reason": "synthetic: shaped like oasgen's real entry"}
    idx_all, errs = index_entries([entry], repo, owns)
    check("synthetic oasgen list indexes without error: %d error(s)" % len(errs), not errs)
    cmap = {n: real_charts.get(n, n) for n in ("oasgen-provider", "oasgen-provider-crd")}
    cmap["controller-render-service"] = "controller-render-service"

    # 1 + 2. refused at the retracted version, accepted at a sibling version of the same chart.
    bad = evaluate({"oasgen-provider": "1.0.1"}, cmap, idx_all)
    lines = failure_lines(bad, {"oasgen-provider": str(PINS)})
    txt = "\n".join(lines)
    check("1. pin at a retracted version is REFUSED: %d hit(s)" % len(bad), len(bad) == 1)
    check("1. message names component, version, replacement: %r" % lines[:2],
          bool(bad) and "oasgen-provider" in txt and "1.0.1" in txt
          and "use instead: 1.0.0" in txt and repo in txt)
    print("      refusal as printed by the gate:")
    for ln in lines:
        print("      | " + ln)
    check("2. same chart at a NON-retracted version is ACCEPTED: %d hit(s)"
          % len(evaluate({"oasgen-provider": "1.0.0"}, cmap, idx_all)),
          not evaluate({"oasgen-provider": "1.0.0"}, cmap, idx_all), falsifier=True)

    # 3. component name differs from chart name: matching is on the CHART.
    comp, chart = "oasgen-provider-crd", cmap["oasgen-provider-crd"]
    check("3. component %s resolves to chart %s (differs from its name)" % (comp, chart),
          chart != comp)
    hit = evaluate({comp: "1.0.1"}, cmap, idx_all)
    check("3. component named differently is REFUSED via its chart: %d hit(s)" % len(hit),
          len(hit) == 1 and hit[0][1] == chart)
    by_comp, _ = index_entries([{"version": "1.0.1", "charts": [comp], "use": "1.0.0"}], repo,
                               owns | {comp})
    check("3. an entry naming the COMPONENT retracts nothing: %d hit(s)"
          % len(evaluate({comp: "1.0.1"}, cmap, by_comp)),
          not evaluate({comp: "1.0.1"}, cmap, by_comp), falsifier=True)

    # 4. an entry listing only SOME charts retracts only those (frontend 1.8.24 shape).
    part, _ = index_entries([{"version": "1.8.24", "charts": ["frontend-crds"], "use": "1.8.26"}],
                            "krateo-platformops/frontend", {"frontend", "frontend-crds"})
    fcmap = {"frontend": "frontend", "frontend-crd": "frontend-crds"}
    check("4. listed chart retracted: %d hit(s)"
          % len(evaluate({"frontend-crd": "1.8.24"}, fcmap, part)),
          len(evaluate({"frontend-crd": "1.8.24"}, fcmap, part)) == 1)
    check("4. UNlisted sibling chart at the same version NOT retracted: %d hit(s)"
          % len(evaluate({"frontend": "1.8.24"}, fcmap, part)),
          not evaluate({"frontend": "1.8.24"}, fcmap, part), falsifier=True)

    # 5. only CHANGED pins are checked; an unchanged pin at a retracted version is not refused.
    pins5, deps5 = {"oasgen-provider": "1.0.1", "other": "2.0.0"}, {}
    sc_pr, org = select_scope(pins5, deps5, {"other": "2.0.0"}, {})
    check("5. PR scope holds only the changed pin: %s" % sorted(sc_pr), sorted(sc_pr) == ["other"])
    check("5. unchanged pin at a retracted version is NOT refused (documented behaviour): %d hit(s)"
          % len(evaluate(sc_pr, cmap, idx_all)), not evaluate(sc_pr, cmap, idx_all))
    sc_pr2, _ = select_scope(pins5, deps5, {"oasgen-provider": "1.0.1"}, {})
    check("5. the same pin, once CHANGED, is refused: %d hit(s)" % len(evaluate(sc_pr2, cmap, idx_all)),
          len(evaluate(sc_pr2, cmap, idx_all)) == 1, falsifier=True)
    sc_all, _ = select_scope(pins5, deps5, None, None)
    check("5. not a PR (changed-set None): EVERY pin is checked, so it is refused: %d hit(s)"
          % len(evaluate(sc_all, cmap, idx_all)), len(evaluate(sc_all, cmap, idx_all)) == 1,
          falsifier=True)

    # 6. a publisher absent from SOURCES is never read. main()'s fetch loop is not callable
    #    offline (it fetches and indexes in one loop), so this asserts what IS callable: a chart
    #    no declared publisher owns can enter the index through no declared source, and pins on
    #    such charts match nothing even at a version some outside list retracts.
    src = load_sources() or []
    declared = set()
    for _, cs in src:
        declared |= cs
    unowned = sorted(n for n, c in real_charts.items() if c not in declared)
    check("6. real pins whose chart no declared publisher owns (never checked): %d of %d"
          % (len(unowned), len(real_charts)), len(unowned) > 0)
    stranger = "krateo-platformops/not-declared"
    _, e6 = index_entries([{"version": "9.9.9", "charts": ["undeclared-chart"]}], stranger, owns)
    check("6. an undeclared publisher cannot retract a chart outside its declared set: "
          "%d error(s)" % len(e6), len(e6) == 1)
    check("6. a pin on a chart with no publisher is not checked: %d hit(s)"
          % len(evaluate({"x": "9.9.9"}, {"x": "undeclared-chart"}, idx_all)),
          not evaluate({"x": "9.9.9"}, {"x": "undeclared-chart"}, idx_all), falsifier=True)

    # 7. coverage(): the success line's denominator. Constructed inputs, so the result does not
    #    depend on what the live files happen to contain.
    srcs = [("krateo-platformops/frontend", {"frontend", "frontend-crds"}),
            ("krateo-platformops/snowplow", {"snowplow"})]
    ccmap = {"frontend": "frontend", "frontend-crd": "frontend-crds", "snowplow": "snowplow",
             "authn": "authn", "access-review": "access-review"}
    allcov = {"frontend": "1", "frontend-crd": "1", "snowplow": "1"}
    c, n = coverage(allcov, ccmap, srcs)
    check("7. every pin covered: %d of %d, none uncovered %s" % (len(c), len(allcov), n),
          len(c) == 3 and n == [])
    lines = coverage_lines(allcov, ccmap, srcs, 5)
    check("7. every pin covered: line says 3 of 3 and prints no NOT CHECKED",
          "3 of 3" in lines[0] and len(lines) == 1)
    nonecov = {"authn": "1", "access-review": "1"}
    c, n = coverage(nonecov, ccmap, srcs)
    check("7. none covered: 0 of %d, names all: %s" % (len(nonecov), n),
          c == [] and n == ["access-review", "authn"])
    lines = coverage_lines(nonecov, ccmap, srcs, 5)
    check("7. none covered: line says 0 of 2 and lists both",
          "0 of 2" in lines[0] and len(lines) == 2 and "access-review" in lines[1]
          and "authn" in lines[1])
    mixed = {"frontend": "1", "snowplow": "1", "authn": "1", "access-review": "1"}
    c, n = coverage(mixed, ccmap, srcs)
    check("7. mixed: %d + %d == %d and the named list is exactly the uncovered set %s"
          % (len(c), len(n), len(mixed), n),
          len(c) + len(n) == len(mixed) and n == ["access-review", "authn"]
          and c == ["frontend", "snowplow"])
    lines = coverage_lines(mixed, ccmap, srcs, 5)
    check("7. mixed: line reports 2 of 4, not the whole scope: %r" % lines[0][:60],
          "2 of 4" in lines[0] and "4 of 4" not in lines[0])
    check("7. FALSIFIER: the OLD count (len(scope)) reports 4 for the mixed case and would "
          "wrongly satisfy 'checked == total'",
          len(mixed) == 4 and len(c) != len(mixed), falsifier=True)
    # chart, not name: frontend-crd is in no source by NAME; its chart frontend-crds is.
    c, _ = coverage({"frontend-crd": "1"}, ccmap, srcs)
    check("7. covered by CHART although the component name is in no source: %s" % c,
          c == ["frontend-crd"] and "frontend-crd" not in srcs[0][1])
    wrong = dict(ccmap)
    wrong["frontend-crd"] = "frontend-crd"
    _, n = coverage({"frontend-crd": "1"}, wrong, srcs)
    check("7. FALSIFIER: matching on the NAME would call it uncovered: %s" % n,
          n == ["frontend-crd"], falsifier=True)
    lines = coverage_lines({"frontend-crd": "1", "authn": "1"},
                           dict(ccmap, authn="authn-chart"), srcs, 1)
    check("7. an uncovered pin whose chart differs from its name prints both: %r" % lines[-1][-40:],
          "authn (chart authn-chart)" in lines[-1])
    real_c, real_n = coverage(everything, real_charts, load_sources() or [])
    check("7. live files: %d checked + %d not checked == %d in scope, both non-empty"
          % (len(real_c), len(real_n), len(everything)),
          len(real_c) + len(real_n) == len(everything) and real_c and real_n)

    # 8. the REFUSAL path's scope line: one line, counts only, no names.
    rl = refusal_scope_line(mixed, ccmap, srcs)
    check("8. refusal scope line reports 2 of 4 checked, 2 not checked: %r" % rl,
          "2 of 4" in rl and "2 not checked" in rl)
    check("8. refusal scope line names NO uncovered pin and is a single line",
          "authn" not in rl and "access-review" not in rl and "\n" not in rl)
    rl_all = refusal_scope_line(allcov, ccmap, srcs)
    check("8. all covered: '3 of 3 ... 0 not checked'", "3 of 3" in rl_all and "0 not checked" in rl_all)
    # FALSIFIER: the absence the follow-up exists to remove. Capture main()'s refusal output
    # shape: with the line missing, the assertion below must fail.
    absent = "\n".join(failure_lines([("x", "x", "1", {"use": "2"}, "r/x")], {}))
    check("8. FALSIFIER: refusal output WITHOUT the scope line fails the 'of 4 checked' assertion",
          "of 4 checked" not in absent, falsifier=True)
    main_src = Path(__file__).read_text()
    i_bad = main_src.index("    if bad:\n        print(refusal_scope_line")
    i_err = main_src.index("::error::retracted-versions: a pin", i_bad)
    check("8. main() prints the scope line before the ::error:: on the refusal path",
          0 < i_err - i_bad < 200)

    good = res["fail"] == 0
    print("check-retracted-versions: %s -- %d case(s), %d falsifier(s), %d failure(s) "
          "(refusal and coverage cases only; the 14 checks above are separate)"
          % ("OK" if good else "FAIL", res["cases"], res["fals"], res["fail"]))
    return good


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        sys.exit(0 if self_test() else 1)
    sys.exit(main())
