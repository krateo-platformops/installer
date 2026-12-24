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
broken. an older cluster had THREE objects outside it -- Page/blueprints-page and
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
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

PINS = Path("chart/files/component-pins.yaml")
CHART = Path("chart/Chart.yaml")
SOURCES = Path(".github/retraction-sources.yaml")
RAW = "https://raw.githubusercontent.com/%s/%s/retracted-versions.yaml"
API_REF = "https://api.github.com/repos/%s/commits/main"
# Authenticated transport. raw.githubusercontent.com cannot read a PRIVATE repo, and its 404 is
# the same whether the file is absent or the repo is private. The Contents API with an App token
# reads private repos, and a 404 there means the file really is missing.
CONTENTS = "https://api.github.com/repos/%s/contents/retracted-versions.yaml?ref=%s"
# A publisher's own list of the charts it publishes (the `name:` of every charts/*/Chart.yaml). When a
# listed repo has one, IT is the authority for which charts that repo's retractions may speak for, and
# this repo's `charts:` copy is only checked against it. Absent: the copy in SOURCES stays the authority.
PUBLISHED_RAW = "https://raw.githubusercontent.com/%s/%s/published-charts.yaml"
PUBLISHED_CONTENTS = "https://api.github.com/repos/%s/contents/published-charts.yaml?ref=%s"
TOKEN_ENV = "RETRACTION_API_TOKEN"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
SOURCE_KEY = "org.opencontainers.image.source"

# The ENFORCE flag is GONE as of 2026-11-14. It existed because a gate that fails closed on a
# file not yet published would block every PR here for a reason unrelated to the PR -- true while
# frontend#628 was open, and it was flipped to True on 2026-11-05 when their list went live. With
# per-publisher sources that tolerance has a better home: a repo is only listed in SOURCES once
# its list exists, and an unlisted repo is simply not read. So a 404 on a LISTED repo now always
# fails closed, and the flag is one fewer thing that can be left in the wrong position. The
# reason a 404 must fail has not changed: a list that disappears is indistinguishable from every
# pin being clean, and the second is what a tolerated 404 would silently report.


def _get(url, token=None, accept=None, headers=None):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "krateo-installer-ci")
    if accept:
        req.add_header("Accept", accept)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if token:
        req.add_header("Authorization", "Bearer %s" % token)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8")


def api_token_for(repo, environ=None):
    """The App token for this repo's OWNER, or None. An installation token spans exactly one
    owner, so RETRACTION_API_TOKEN_<OWNER> (upper-cased, '-' -> '_') wins over the shared
    RETRACTION_API_TOKEN. Only ever read from the environment; never printed."""
    env = os.environ if environ is None else environ
    owner = repo.split("/")[0].upper().replace("-", "_")
    return env.get("%s_%s" % (TOKEN_ENV, owner)) or env.get(TOKEN_ENV) or None


def classify_http(code, authed):
    """(kind, text) for a non-200 answer. Never collapses the cases:
      missing  -- 404 while authenticated: the file genuinely does not exist
      unknown  -- 404 while UNauthenticated: absent, OR private and unreadable by this transport
      auth     -- 401/403: a credential problem, which says nothing about whether a list exists
      error    -- anything else
    All four fail closed."""
    if code == 404 and authed:
        return "missing", ("HTTP 404 via the authenticated Contents API: the file DOES NOT EXIST "
                           "in this repo (or the token's installation cannot see the repo)")
    if code == 404:
        return "unknown", ("HTTP 404 via UNauthenticated raw.githubusercontent.com: UNKNOWN whether "
                           "the file is absent or the repo is PRIVATE and unreadable without a "
                           "token. Most likely cause: %s is not set for this run" % TOKEN_ENV)
    if code in (401, 403):
        return "auth", ("HTTP %s is an AUTHENTICATION/AUTHORIZATION failure (%s) -- NOT an absent "
                        "file and NOT an empty list; the list was never read"
                        % (code, "token rejected or lacks access" if authed
                           else "rate limit or access denied, no token"))
    return "error", "HTTP %s" % code


def _fetch(raw, contents, repo, ref, api_token, token=None, get=None):
    """Returns (transport, body, kind, text). kind is 'ok' with a body, else a classify_http kind
    or 'net'. `get` is injectable for the self-test."""
    get = get or _get
    if api_token:
        transport, url = "GitHub Contents API (authenticated)", contents % (repo, ref)
    else:
        transport, url = "raw.githubusercontent.com (UNauthenticated)", raw % (repo, ref)
    try:
        if api_token:
            body = get(url, api_token, "application/vnd.github.raw",
                       {"X-GitHub-Api-Version": "2022-11-28"})
        else:
            body = get(url, token)
        return transport, body, "ok", ""
    except urllib.error.HTTPError as e:
        kind, text = classify_http(e.code, bool(api_token))
        return transport, None, kind, text
    except Exception as e:
        return transport, None, "net", "%s" % e


def fetch_list(repo, ref, api_token, token=None, get=None):
    """The publisher's retracted-versions.yaml. See _fetch."""
    return _fetch(RAW, CONTENTS, repo, ref, api_token, token, get)


def fetch_published(repo, ref, api_token, token=None, get=None):
    """The publisher's published-charts.yaml. See _fetch."""
    return _fetch(PUBLISHED_RAW, PUBLISHED_CONTENTS, repo, ref, api_token, token, get)


def read_published(body):
    """(charts, error) from the text of a published-charts.yaml. Pure. A file that does not hold a
    non-empty list of non-empty strings under `charts:` is an error, never an empty authority."""
    try:
        doc = yaml.safe_load(body)
    except Exception as e:
        return None, "is not valid YAML (%s)" % e
    charts = doc.get("charts") if isinstance(doc, dict) else None
    if not isinstance(charts, list) or not charts:
        return None, "has no non-empty `charts:` list"
    if not all(isinstance(c, str) and c.strip() for c in charts):
        return None, "`charts:` holds an entry that is not a non-empty string"
    return {c.strip() for c in charts}, None


def resolve_authority(repo, declared, outcome, pinned):
    """(effective, notes, errors) for ONE publisher. Pure.

    declared: the set this repo's SOURCES file names for the publisher.
    outcome:  (kind, body, text) as _fetch reports it for the publisher's published-charts.yaml.
    pinned:   every chart name this repo pins or depends on.

    The publisher's list, when it exists, REPLACES the declared set as the authority. The one
    disagreement that is dangerous is a chart this repo pins, declares for the publisher, and the
    publisher does NOT list: the declaration would authorise retractions for a chart its supposed
    publisher says it does not publish. That is an error. A chart the publisher lists and this repo
    does not declare is fine (the publisher's list wins, so a new chart needs no edit here). A
    declared chart nobody pins that the publisher does not list is only a stale line: noted.

    No file (404, authenticated or not: the retraction list was read through the same transport, so
    an unauthenticated 404 here means absent) keeps the declared set. Anything else unreadable, and a
    file that is not a list of charts, FAILS CLOSED: reading it as "nothing published" or as "no
    file" would drop or widen the authority silently."""
    kind, body, text = outcome
    if kind in ("missing", "unknown"):
        return set(declared), ["no published-charts.yaml: the `charts:` list of this repo's "
                               "sources file is the authority"], []
    if kind != "ok":
        return set(declared), [], ["%s's published-charts.yaml is unreadable [%s] -- %s -- FAILING "
                                   "CLOSED. It is not read as absent: the authority for this "
                                   "publisher's charts is unknown." % (repo, kind, text)]
    published, err = read_published(body)
    if err:
        return set(declared), [], ["%s's published-charts.yaml %s -- FAILING CLOSED." % (repo, err)]
    errors, notes = [], []
    danger = sorted((set(declared) & set(pinned)) - published)
    if danger:
        errors.append("%s declares %s in %s and this repo pins or depends on it, but the publisher's "
                      "own published-charts.yaml does not list it -- the two disagree in the dangerous "
                      "direction. Fix the declaration, or the publisher's list if it is incomplete."
                      % (repo, ", ".join(danger), SOURCES))
    extra = sorted(published - set(declared))
    if extra:
        notes.append("the publisher lists %d chart(s) this repo's sources file does not declare: %s "
                     "(its list is the authority)" % (len(extra), ", ".join(extra)))
    stale = sorted(set(declared) - published - set(pinned))
    if stale:
        notes.append("declared here, not listed by the publisher, not pinned: %s (a stale line)"
                     % ", ".join(stale))
    return published, notes, errors


def resolve_sha(repo, token):
    """Resolve a repo's main to a commit SHA so the output names the ref it actually read."""
    try:
        return json.loads(_get(API_REF % repo, token, "application/vnd.github+json"))["sha"]
    except Exception as e:
        print("  could not resolve %s main to a commit: %s" % (repo, e))
        return None


_OWNER_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def parse_sources(d):
    """(sources, aliases, errors) from a parsed sources document. Pure.

    sources: [(repo, {charts})] -- ONE entry per `repo:`, which is all the index arm ever reads.
    aliases: {former owner/repo: canonical repo} from each entry's optional `renamed_from:` list.
    errors: one string per defect; any error means the file is unusable (the caller fails closed).

    `renamed_from` exists because GitHub redirects a renamed repo's old name to the new one, so the
    SAME list answers under both. Published charts keep the old image.source forever. Declaring both
    names as sources reads that one list twice and trips the two-publishers clash; so the former
    name is only ever an alias, used by the forward arm, never a second fetch."""
    errors, sources, aliases, raw = [], [], {}, []
    for src in ((d or {}).get("sources") or []):
        if not isinstance(src, dict) or not src.get("repo"):
            errors.append("a source entry is not a mapping with a `repo:` key: %r" % (src,))
            continue
        repo = str(src["repo"])
        sources.append((repo, {str(c) for c in (src.get("charts") or [])}))
        rf = src.get("renamed_from")
        if rf is None:
            continue
        if not isinstance(rf, list):
            errors.append("%s: renamed_from must be a list of owner/repo strings, got %r" % (repo, rf))
            continue
        for f in rf:
            if not isinstance(f, str) or not _OWNER_REPO.match(f):
                errors.append("%s: renamed_from entry %r is not an owner/repo string" % (repo, f))
                continue
            raw.append((f, repo))
    declared = {r for r, _ in sources}
    for f, repo in raw:
        if f in declared:
            errors.append("%s: renamed_from names %s, which is also declared as a source's own "
                          "`repo:` -- reading it would fetch the same list twice and trip the "
                          "two-publishers clash" % (repo, f))
        elif f in aliases and aliases[f] != repo:
            errors.append("renamed_from %s is claimed by both %s and %s -- an annotation naming it "
                          "would map to two canonical owners" % (f, aliases[f], repo))
        else:
            aliases[f] = repo
    return sources, aliases, errors


def _read_sources_doc():
    if not SOURCES.is_file():
        return None
    try:
        parsed = parse_sources(yaml.safe_load(SOURCES.read_text()) or {})
    except Exception:
        return None
    return None if parsed[2] else parsed


def load_sources():
    """[(repo, {charts})] -- who publishes a list, and what each may speak for. None if broken."""
    parsed = _read_sources_doc()
    return None if parsed is None else parsed[0]


def load_aliases():
    """{former repo: canonical repo}. None if the sources file is broken (fail closed)."""
    parsed = _read_sources_doc()
    return None if parsed is None else parsed[1]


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


def sources_changed():
    """True when this PR edits SOURCES (or it cannot be compared). Not a PR -> False.

    A PR that removes a chart from a publisher's list changes no PIN, so the changed-only scope
    would be empty and the forward arm would check nothing -- the one edit it exists to catch."""
    mb = _merge_base()
    if mb is None:
        return False
    r = subprocess.run(["git", "show", "%s:%s" % (mb, SOURCES)], capture_output=True, text=True)
    if r.returncode != 0:
        return True
    return r.stdout != SOURCES.read_text()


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


# ---------------------------------------------------------------------------------------------
# THE FORWARD ARM: a pinned chart whose PUBLISHER is declared must appear in that publisher's list.
#
# WHY. index_entries() refuses a repo that retracts a chart it is not declared to publish (the
# REVERSE direction). Nothing refused the opposite: a pinned chart whose publisher IS declared but
# which is absent from that publisher's `charts:` list. A retraction of it would then be rejected
# by the reverse arm -- or never written, because the author consults the list -- and the gate
# would report it "not checked" in a NOT CHECKED line a human had to read. portal's `public-pages`
# sat in exactly that state: added to portal a day before the entry was written, pinned here, and
# uncovered until someone counted 17 against the publisher's 19.
#
# THE MAPPING. sources are keyed on a GitHub repo and pins carry a registry path, so neither
# yields the other. The PUBLISHED CHART does: it carries `org.opencontainers.image.source`, the
# repo it was built from (public-pages -> krateo-platformops/portal). That is read from the chart
# itself, not from a hand-kept table that could drift the way the charts list did.
#
# FOUR OUTCOMES FOR EVERY MEMBER OF THE SCOPE, and they must sum to the scope:
#   checked      annotation names a DECLARED repo and that repo's list contains the chart
#   undeclared   annotation names a repo this file does not declare (third parties, or ours not
#                yet declared) -- NOT-CHECKED, and not a failure: nobody vouches for it
#   no_source    the chart carries NO annotation -- we could not tell who publishes it. Reported
#                as its own category, never folded into `undeclared`: "nobody vouches for this" and
#                "we could not tell who publishes this" are different statements
#   failures     MISSING (declared publisher, chart not in its list), CONTRADICTED (annotation says
#                an undeclared repo but a declared source claims the chart), UNREADABLE (the chart
#                could not be pulled)
#
# UNREADABLE FAILS CLOSED, and says whether the error looks transient. A gate that skips a chart it
# could not read reports coverage it did not have; but a registry blip must not be mistaken for a
# defect, so each failure is labelled and a transient-looking one is retried first.
# ---------------------------------------------------------------------------------------------
_GH = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s#?]+?)(?:\.git)?/?$")
_TRANSIENT = ("timeout", "timed out", "eof", "connection reset", "connection refused",
              "tls handshake", "no such host", "temporarily", "too many requests", " 429", " 500",
              " 502", " 503", " 504", "bad gateway", "service unavailable")


def normalise_source(value):
    """'owner/repo' from an image.source annotation, or the raw string when it is not a GitHub URL."""
    v = str(value).strip()
    m = _GH.match(v)
    return "%s/%s" % (m.group(1), m.group(2)) if m else v


def chart_refs(scope):
    """{name: (oci ref, version)} for each scope member, from the pins and Chart.yaml dependencies.

    Mirrors how check-chart-requires-floors builds its ref: the pin's `repo:` (default registry
    when absent) joined to its `chart:` (component name when absent). A Chart.yaml dependency's
    chart IS its name and its registry is its `repository:`."""
    out = {}
    pd = yaml.safe_load(PINS.read_text()) or {}
    for c in ((pd.get("components") if isinstance(pd, dict) else pd) or []):
        if c["name"] in scope:
            out[c["name"]] = ("%s/%s" % ((c.get("repo") or DEFAULT_REPO).rstrip("/"),
                                         c.get("chart") or c["name"]), str(c.get("version")))
    if CHART.is_file():
        cd = yaml.safe_load(CHART.read_text()) or {}
        for d in ((cd.get("dependencies") if isinstance(cd, dict) else None) or []):
            if isinstance(d, dict) and d.get("name") in scope:
                out[d["name"]] = ("%s/%s" % ((d.get("repository") or DEFAULT_REPO).rstrip("/"),
                                             d["name"]), str(d.get("version")))
    return out


def helm_show_chart(ref, version):
    """(stdout, returncode, stderr) of `helm show chart`. The one network boundary of the forward arm."""
    try:
        p = subprocess.run(["helm", "show", "chart", ref, "--version", version],
                           capture_output=True, text=True, timeout=120)
        return p.stdout, p.returncode, p.stderr
    except subprocess.TimeoutExpired:
        return "", 124, "timeout"
    except FileNotFoundError:
        return "", 127, "helm is not installed"


def looks_transient(err):
    e = (err or "").lower()
    return any(t in e for t in _TRANSIENT)


def read_publisher(ref, version, show=helm_show_chart, attempts=3, pause=2.0):
    """('ok', repo) | ('none', None) | ('error', 'message [transient-looking|permanent-looking]').

    `none` is a chart that READ FINE and carries no image.source annotation -- distinct from
    `error`, which is a chart that could not be read at all. A transient-looking failure is
    retried before it is reported; a permanent-looking one (not found, 401/403) is not."""
    last = ""
    for i in range(attempts):
        out, rc, err = show(ref, version)
        if rc == 0:
            try:
                meta = yaml.safe_load(out) or {}
            except yaml.YAMLError as e:
                return "error", "unparseable Chart.yaml: %s [permanent-looking]" % e
            ann = meta.get("annotations") if isinstance(meta, dict) else None
            src = ann.get(SOURCE_KEY) if isinstance(ann, dict) else None
            return ("ok", normalise_source(src)) if src else ("none", None)
        last = (err or "").strip().replace("\n", " ")[:200]
        if not looks_transient(last):
            break
        if i + 1 < attempts:
            time.sleep(pause)
    return "error", "%s [%s]" % (last or "no error text", "transient-looking -- re-run before "
                                 "treating it as a defect" if looks_transient(last)
                                 else "permanent-looking")


def read_publishers(refs, read=read_publisher, workers=8):
    """{name: read_publisher(...)} in parallel -- one pull per chart, nothing else pulls them."""
    names = sorted(refs)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(zip(names, ex.map(lambda n: read(*refs[n]), names)))


def forward_classify(scope, charts, sources, pubs, aliases=None):
    """The four-way census. Pure. Raises when the parts do not sum to the scope.

    Returns lists of names for checked / undeclared / no_source, lists of (name, chart, repo) for
    missing / contradicted, (name, chart, detail) for unreadable, and repo_of: {name: repo}."""
    declared = {repo: cs for repo, cs in sources}
    aliases = aliases or {}
    claimed = set()
    for cs in declared.values():
        claimed |= set(cs)
    r = {"checked": [], "undeclared": [], "no_source": [], "missing": [], "contradicted": [],
         "unreadable": [], "repo_of": {}}
    for name in sorted(scope or {}):
        chart = charts.get(name, name)
        status, val = pubs.get(name, ("error", "no result recorded for this member"))
        if status == "error":
            r["unreadable"].append((name, chart, val))
        elif status == "none":
            r["no_source"].append(name)
        else:
            r["repo_of"][name] = val
            val = aliases.get(val, val)  # a FORMER name resolves to its canonical source
            if val in declared:
                if chart in declared[val]:
                    r["checked"].append(name)
                else:
                    r["missing"].append((name, chart, val))
            elif chart in claimed:
                r["contradicted"].append((name, chart, val))
            else:
                r["undeclared"].append(name)
    parts = sum(len(r[k]) for k in ("checked", "undeclared", "no_source", "missing",
                                    "contradicted", "unreadable"))
    if parts != len(scope or {}):
        raise AssertionError("forward census does not reconcile: %d != %d" % (parts, len(scope or {})))
    return r


def forward_failures(r, sources_path=SOURCES):
    """One string per failing member."""
    out = []
    for name, chart, repo in r["missing"]:
        out.append("  FAIL  %s: chart %s is published by %s, which %s declares, but %s's `charts:` "
                   "list does not contain it -- a retraction of it would be invisible. Add %s to "
                   "that list (the publisher's own list is the authority)."
                   % (name, chart, repo, sources_path, repo, chart))
    for name, chart, repo in r["contradicted"]:
        out.append("  FAIL  %s: chart %s says it was built from %s, which %s does NOT declare, yet "
                   "a declared source lists the chart. The two disagree about who publishes it; "
                   "fix the declaration." % (name, chart, repo, sources_path))
    for name, chart, detail in r["unreadable"]:
        out.append("  FAIL  %s: chart %s could not be read to find its publisher -- %s. FAILING "
                   "CLOSED: an unread chart is coverage this gate did not have." % (name, chart, detail))
    return out


def forward_lines(scope, charts, sources, r):
    """The census as printed. The denominator is the scope; the parts are printed and sum to it."""
    n = len(scope)
    nf = len(r["missing"]) + len(r["contradicted"]) + len(r["unreadable"])
    out = ["publisher-forward: %d in scope = %d checked + %d not-checked (publisher not declared) "
           "+ %d no-source-annotation (cannot tell who publishes) + %d failing"
           % (n, len(r["checked"]), len(r["undeclared"]), len(r["no_source"]), nf)]
    if r["undeclared"]:
        out.append("  NOT CHECKED, publisher not declared in %s: %s"
                   % (SOURCES, ", ".join("%s -> %s" % (m, r["repo_of"][m]) for m in r["undeclared"])))
    if r["no_source"]:
        out.append("  NO %s ANNOTATION, so who publishes these is UNKNOWN (not the same as "
                   "undeclared): %s" % (SOURCE_KEY, ", ".join(r["no_source"])))
    return out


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

    aliases = load_aliases()
    if aliases is None:
        print("::error::%s is missing or malformed (renamed_from) -- FAILING CLOSED." % SOURCES)
        return 1

    pinned_names = set(dict(pin_charts()).values()) | set(load_deps())
    effective_sources, pub_errors = [], []
    index, n_entries, shape_errors = {}, 0, []
    for repo, declared_charts in sources:
        api_token = api_token_for(repo)
        sha = resolve_sha(repo, api_token or token)
        ref = sha or "main"
        transport, body, kind, text = fetch_list(repo, ref, api_token, token)
        print("  %s" % repo)
        print("    transport: %s" % transport)
        print("    ref: %s" % (("main @ %s" % sha[:7]) if sha
                               else "main (UNRESOLVED -- provenance not checkable)"))
        if kind != "ok":
            print("::error::%s's retraction list is unreadable [%s] via %s -- %s -- FAILING CLOSED. "
                  "A list that silently reads as empty reports a safety it never checked. Only if "
                  "the repo has genuinely not published one, remove it from %s rather than "
                  "tolerating the failure." % (repo, kind, transport, text, SOURCES))
            return 1
        try:
            doc = yaml.safe_load(body) or {}
        except Exception as e:
            print("::error::%s's retraction list is not valid YAML (%s) -- FAILING CLOSED."
                  % (repo, e))
            return 1
        pub_transport, pub_body, pub_kind, pub_text = fetch_published(repo, ref, api_token, token)
        allowed, pub_notes, perrs = resolve_authority(
            repo, declared_charts, (pub_kind, pub_body, pub_text), pinned_names)
        for n in pub_notes:
            print("    published-charts: %s" % n)
        if pub_kind == "ok" and not perrs:
            print("    published-charts: read via %s; the publisher lists %d chart(s)"
                  % (pub_transport, len(allowed)))
        pub_errors.extend(perrs)
        effective_sources.append((repo, allowed))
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

    if pub_errors:
        for e in pub_errors:
            print("  PUBLISHED  %s" % e)
        print("::error::a publisher's published-charts.yaml is unreadable or disagrees with %s -- "
              "FAILING CLOSED." % SOURCES)
        return 1

    sources = effective_sources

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
    if sources_changed():
        print("  %s changed in this PR: checking EVERY pin and dependency, not only the changed ones"
              % SOURCES)
        cp = cd = None
    scope, origin = select_scope(pins, deps, cp, cd)
    if cp is None or cd is None:
        print("  scope: EVERY pin and Chart.yaml dependency (%d + %d) -- not a pull request, or "
              "a base file could not be read" % (len(pins), len(deps)))
    else:
        print("  scope: %d changed by this PR -- %d pin(s), %d Chart.yaml dependency(ies)%s"
              % (len(scope), len(cp), len(cd),
                 (" -- " + ", ".join(sorted(scope))) if scope else ""))

    bad = evaluate(scope, charts, index)

    # THE FORWARD ARM. Reads each scope member's published chart for its publisher. Runs BEFORE the
    # refusal block below so both kinds of failure are printed in one run; the verdict is combined
    # after it. The pull count and wall time are printed: the cost is a measurement, not a claim.
    t0 = time.time()
    refs = chart_refs(scope)
    fwd = forward_classify(scope, charts, sources, read_publishers(refs), aliases)
    print("  forward arm: read %d chart(s) in %.1fs, one pull each" % (len(refs), time.time() - t0))
    fwd_lines = forward_failures(fwd)
    for line in forward_lines(scope, charts, sources, fwd):
        print(line)
    for line in fwd_lines:
        print(line)

    for line in failure_lines(bad, origin):
        print(line)

    if bad:
        print(refusal_scope_line(scope, charts, sources))
        print("::error::retracted-versions: a pin points at a version its own repo has "
              "retracted. This is the installer#675 class: frontend asked that 1.8.24 not be "
              "pinned, nothing in either repo recorded it, and it was pinned anyway and caught "
              "only by someone reading main's pins before a tag. Bump to the `use` version.")
        return 1

    if fwd_lines:
        print("::error::retracted-versions: %d pinned chart(s) are published by a DECLARED "
              "publisher whose `charts:` list does not name them, disagree with their declaration, "
              "or could not be read (labelled transient-looking or permanent-looking above; a "
              "transient-looking one is a registry blip to re-run, not a defect in the pin)."
              % len(fwd_lines))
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
    ok = _forward_cases(charts, everything) and ok
    ok = _transport_cases() and ok
    ok = _published_cases() and ok
    ok = _fail_closed_control() and ok

    print("\nself-test: %s" % ("PASS" if ok else "FAIL"))
    return ok


def _fail_closed_control():
    """Standing two-arm control on the list fetch, driven through the REAL main().

    A. a declared publisher's list is UNREADABLE (HTTPError / non-HTTP exception / invalid YAML)
       -> main() must return 1.
    B. the list is PRESENT and empty (`retracted: []`) -> main() must return 0.
    Both in one run: if A and B ever produce the same exit code, the gate has stopped telling
    "unreadable" from "nothing retracted".

    Guards a transport swap (e.g. to the Contents API, or `gh api` stdout) that stops RAISING on
    a 404: its JSON body `{"message": "Not Found"}` parses as a valid mapping with no `retracted`
    key and reads as "nothing retracted". That is NOT pinned here: today's gate would pass such a
    body (it relies on _get raising), so asserting it would demand a new guard, which is out of
    scope. This control makes the raising contract load-bearing; a port that stops raising and
    returns 0 for the A cases below turns it RED.

    Seam: the module-level `_get` (plus resolve_sha, load_sources and the git readers, stubbed so
    no network or git is touched). Everything from main()'s fetch try/except through the
    yaml.safe_load, the entries read and the final verdict is real code. NOT covered: the real
    urllib.request.urlopen raising on a non-200 (the stub raises in its place), and the Contents
    API transport itself."""
    import contextlib
    import io
    g = globals()
    names = ["_get", "resolve_sha", "load_sources", "changed_pins", "changed_deps",
             "sources_changed", "read_publishers", "chart_refs"]
    saved = {n: g[n] for n in names}
    state = {}

    def fake_get(url, token=None, accept=None):
        if "published-charts.yaml" in url:  # this control is about the retraction list: no published file
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        r = state["body"]
        if isinstance(r, BaseException):
            raise r
        return r

    g.update(_get=fake_get, resolve_sha=lambda repo, token: "a" * 40,
             load_sources=lambda: [("example/publisher", {"example-chart"})],
             changed_pins=lambda: set(), changed_deps=lambda: set(),
             sources_changed=lambda: False, read_publishers=lambda refs: {},
             chart_refs=lambda scope: [])
    herr = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
    # (label, fetch result, expected exit)
    cases = [
        ("A  HTTPError 404", herr, 1),
        ("A  non-HTTP exception", OSError("connection reset"), 1),
        ("A  invalid YAML", "retracted: [unclosed\n  - : :\n", 1),
        ("B  present and empty list", "retracted: []\n", 0),
    ]
    ok = True
    codes = {}
    try:
        for label, body, want in cases:
            state["body"] = body
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    rc = main()
                except SystemExit as e:
                    rc = e.code
            codes[label[0]] = codes.get(label[0], set()) | {rc}
            good = rc == want
            print("%s  fail-closed control %-40s exit %s (want %s)"
                  % ("ok  " if good else "FAIL", label, rc, want))
            if not good:
                ok = False
                print("      " + buf.getvalue().strip().replace("\n", "\n      ")[-600:])
    finally:
        g.update(saved)
    differ = codes.get("A") == {1} and codes.get("B") == {0}
    print("%s  arms DIFFER in one run: unreadable=%s, present-empty=%s"
          % ("ok  " if differ else "FAIL", sorted(codes.get("A", [])), sorted(codes.get("B", []))))
    return ok and differ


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


def _forward_cases(real_charts, everything):
    """The forward arm, asserted both ways. Offline: `show` is injected, no registry, no git."""
    res = {"cases": 0, "fals": 0, "fail": 0}

    def check(label, cond, falsifier=False):
        res["cases"] += 1
        res["fals"] += 1 if falsifier else 0
        if not cond:
            res["fail"] += 1
        print("%s  %s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", label))

    srcs = [("krateo-platformops/portal", {"portal", "alerts-page"}),
            ("krateo-platformops/snowplow", {"snowplow"})]
    cm = {"portal": "portal", "public-pages": "public-pages", "alerts-page": "alerts-page",
          "snowplow": "snowplow", "cnpg": "cloudnative-pg", "kagent": "kagent",
          "ghost": "ghost", "mixed-up": "alerts-page"}
    P = lambda repo: ("ok", repo)
    scope = {n: "1" for n in cm}

    # 1. declared publisher, chart NOT in its list -> a failure that names the chart and repo.
    r = forward_classify({"public-pages": "1"}, cm, srcs, {"public-pages": P("krateo-platformops/portal")})
    lines = forward_failures(r)
    check("1. declared publisher, chart absent from its list is a FAILURE: %d missing" % len(r["missing"]),
          len(r["missing"]) == 1 and len(lines) == 1 and "public-pages" in lines[0]
          and "krateo-platformops/portal" in lines[0])
    r2 = forward_classify({"alerts-page": "1"}, cm, srcs, {"alerts-page": P("krateo-platformops/portal")})
    check("1. FALSIFIER: the same publisher with the chart LISTED is checked, no failure: %s / %d"
          % (r2["checked"], len(forward_failures(r2))),
          r2["checked"] == ["alerts-page"] and not forward_failures(r2), falsifier=True)

    # 2. third party with NO declared publisher: NOT-CHECKED, and NOT a failure.
    r = forward_classify({"cnpg": "1"}, cm, srcs, {"cnpg": P("cloudnative-pg/cloudnative-pg")})
    check("2. undeclared publisher is NOT-CHECKED and does not fail: %s, %d failure(s)"
          % (r["undeclared"], len(forward_failures(r))),
          r["undeclared"] == ["cnpg"] and not forward_failures(r), falsifier=True)

    # 3. NO annotation is its own category, distinct from undeclared.
    r = forward_classify({"kagent": "1", "cnpg": "1"}, cm, srcs,
                         {"kagent": ("none", None), "cnpg": P("cloudnative-pg/cloudnative-pg")})
    check("3. no annotation is a THIRD category, not folded into undeclared: no_source=%s "
          "undeclared=%s" % (r["no_source"], r["undeclared"]),
          r["no_source"] == ["kagent"] and r["undeclared"] == ["cnpg"] and not forward_failures(r))
    txt = "\n".join(forward_lines({"kagent": 1, "cnpg": 1}, cm, srcs, r))
    check("3. the printed census names both groups under different headings",
          "NO %s ANNOTATION" % SOURCE_KEY in txt and "publisher not declared" in txt
          and "kagent" in txt and "cloudnative-pg/cloudnative-pg" in txt)

    # 4. an annotation naming an undeclared repo while a declared source claims the chart.
    r = forward_classify({"mixed-up": "1"}, cm, srcs, {"mixed-up": P("someone/else")})
    check("4. annotation vs declaration CONTRADICT -> failure: %d" % len(r["contradicted"]),
          len(r["contradicted"]) == 1 and len(forward_failures(r)) == 1)

    # 5. an unreadable chart FAILS CLOSED; a member with no recorded result does too.
    r = forward_classify({"ghost": "1", "portal": "1"}, cm, srcs,
                         {"ghost": ("error", "not found [permanent-looking]")})
    check("5. unreadable chart fails closed, and so does a member with NO result: %d failure(s)"
          % len(forward_failures(r)), len(r["unreadable"]) == 2 and len(forward_failures(r)) == 2)

    # 6. the census sums to the scope with every category present.
    pubs = {"portal": P("krateo-platformops/portal"), "alerts-page": P("krateo-platformops/portal"),
            "public-pages": P("krateo-platformops/portal"), "snowplow": P("krateo-platformops/snowplow"),
            "cnpg": P("cloudnative-pg/cloudnative-pg"), "kagent": ("none", None),
            "ghost": ("error", "x"), "mixed-up": P("someone/else")}
    r = forward_classify(scope, cm, srcs, pubs)
    parts = [len(r[k]) for k in ("checked", "undeclared", "no_source", "missing", "contradicted",
                                 "unreadable")]
    check("6. checked + undeclared + no_source + missing + contradicted + unreadable == scope: "
          "%s sums to %d of %d" % ("+".join(map(str, parts)), sum(parts), len(scope)),
          sum(parts) == len(scope) and all(parts))
    check("6. the printed line states the same denominator: %r"
          % forward_lines(scope, cm, srcs, r)[0][:95],
          forward_lines(scope, cm, srcs, r)[0].startswith(
              "publisher-forward: %d in scope = %d checked + %d not-checked" % (len(scope), parts[0], parts[1])))

    # 11. renamed_from: a FORMER repo name is an alias of the canonical source, never a second source.
    asrc = [("o/new", {"c1", "c2"}), ("o/other", {"c3"})]
    al = {"o/old": "o/new"}
    acm = {"c1": "c1", "c2": "c2", "c3": "c3", "c9": "c9", "tp": "tp"}
    P2 = lambda n, repo: forward_classify({n: "1"}, acm, asrc, {n: ("ok", repo)}, al)
    r = P2("c1", "o/old")
    check("11. annotation naming the FORMER repo is checked, not contradicted: %s / %s"
          % (r["checked"], r["contradicted"]),
          r["checked"] == ["c1"] and not r["contradicted"] and not forward_failures(r))
    r = forward_classify({"c1": "1"}, acm, asrc, {"c1": ("ok", "o/old")})
    check("11. FALSIFIER: the same annotation WITHOUT the alias is contradicted: %s" % r["contradicted"],
          r["contradicted"] == [("c1", "c1", "o/old")], falsifier=True)
    r = P2("c2", "o/new")
    check("11. annotation naming the CANONICAL repo is still checked: %s" % r["checked"],
          r["checked"] == ["c2"] and not forward_failures(r))
    r = P2("tp", "third/party")
    check("11. FALSIFIER: a genuinely undeclared third-party repo stays undeclared: %s" % r["undeclared"],
          r["undeclared"] == ["tp"] and not forward_failures(r), falsifier=True)
    r = P2("c9", "o/old")
    check("11. FALSIFIER: a chart missing from the canonical list stays missing via the former name: %s"
          % r["missing"], r["missing"] == [("c9", "c9", "o/new")] and len(forward_failures(r)) == 1,
          falsifier=True)
    r = P2("c3", "o/old")
    check("11. FALSIFIER: the alias grants only the canonical source's charts (c3 is o/other's): %s"
          % r["missing"], r["missing"] == [("c3", "c3", "o/new")], falsifier=True)
    sc = {"c1": "1", "c2": "1", "c9": "1", "tp": "1"}
    r = forward_classify(sc, acm, asrc, {"c1": ("ok", "o/old"), "c2": ("ok", "o/new"),
                                         "c9": ("ok", "o/old"), "tp": ("ok", "third/party")}, al)
    check("11. the four forward outcomes still sum to the scope with an alias in play",
          sum(len(r[k]) for k in ("checked", "undeclared", "no_source", "missing", "contradicted",
                                  "unreadable")) == len(sc))

    # 12. the index arm sees ONE row per canonical repo, so a list reachable under both names cannot
    #     clash. A clash is what reading it under both names produced (CI run on the two-row form).
    one = [("o/new", {"c1"})]
    two = [("o/new", {"c1"}), ("o/old", {"c1"})]
    ents = [{"charts": ["c1"], "versions": ["0.1.0"], "use": "0.2.0"}]
    def clashes(srcs):
        seen, n = set(), 0
        for repo, allowed in srcs:
            idx, _ = index_entries(ents, repo, allowed)
            n += 1 if set(idx) & seen else 0
            seen |= set(idx)
        return n
    sd = {"sources": [{"repo": "o/new", "charts": ["c1"], "renamed_from": ["o/old"]}]}
    s_, a_, e_ = parse_sources(sd)
    check("12. one list under a canonical row + alias builds the index once: %d row(s), %d clash(es), "
          "alias %s" % (len(s_), clashes(s_), a_), len(s_) == 1 and clashes(s_) == 0 and not e_
          and a_ == {"o/old": "o/new"})
    check("12. FALSIFIER: the same list declared under BOTH names does clash: %d" % clashes(two),
          clashes(two) == 1, falsifier=True)

    # 13. validation: each defect is REFUSED, and the message names the offender.
    def refused(sources_list, needle):
        _, _, e = parse_sources({"sources": sources_list})
        return bool(e) and any(needle in m for m in e)
    check("13. a former name that is also a declared `repo:` is REFUSED, naming it",
          refused([{"repo": "o/new", "charts": ["c"], "renamed_from": ["o/old"]},
                   {"repo": "o/old", "charts": ["c"]}], "o/old"))
    check("13. a former name equal to the entry's own repo is REFUSED",
          refused([{"repo": "o/new", "charts": ["c"], "renamed_from": ["o/new"]}], "o/new"))
    check("13. the same former name under TWO sources is REFUSED, naming it and both owners",
          refused([{"repo": "o/a", "charts": ["c"], "renamed_from": ["o/old"]},
                   {"repo": "o/b", "charts": ["d"], "renamed_from": ["o/old"]}], "o/old")
          and refused([{"repo": "o/a", "charts": ["c"], "renamed_from": ["o/old"]},
                       {"repo": "o/b", "charts": ["d"], "renamed_from": ["o/old"]}], "o/b"))
    check("13. renamed_from that is not a list is REFUSED",
          refused([{"repo": "o/a", "charts": ["c"], "renamed_from": "o/old"}], "must be a list"))
    check("13. renamed_from entries that are not owner/repo are REFUSED (%s)"
          % ["bad", "a/b/c", 7, ""],
          all(refused([{"repo": "o/a", "charts": ["c"], "renamed_from": [x]}], "not an owner/repo")
              for x in ("bad", "a/b/c", 7, "")))
    check("13. FALSIFIER: a well-formed alias, and a repeat under ONE source, are accepted",
          not parse_sources({"sources": [{"repo": "o/a", "charts": ["c"],
                                          "renamed_from": ["o/old", "o/old"]}]})[2]
          and not parse_sources({"sources": [{"repo": "o/a", "charts": ["c"]}]})[2], falsifier=True)
    live_a = load_aliases()
    check("13. live: the sources file parses, and krateo-agentiko/agentiko-sml aliases to agentiko-slm: %s"
          % live_a, live_a is not None
          and live_a.get("krateo-agentiko/agentiko-sml") == "krateo-agentiko/agentiko-slm")
    check("13. live: the former name is NOT also a declared source",
          "krateo-agentiko/agentiko-sml" not in {r for r, _ in (load_sources() or [])})

    # 7. read_publisher through an injected show(): ok / none / error, and retry behaviour.
    def stub(rc, out="", err=""):
        calls = []
        def show(ref, ver):
            calls.append(1)
            return out, rc, err
        return show, calls
    chart_with = "name: x\nannotations:\n  %s: https://github.com/krateo-platformops/portal.git\n" % SOURCE_KEY
    show, calls = stub(0, chart_with)
    check("7. annotation read and normalised: %s" % (read_publisher("r", "1", show),),
          read_publisher("r", "1", show) == ("ok", "krateo-platformops/portal"))
    show, _ = stub(0, "name: x\nannotations:\n  other: y\n")
    show2, _ = stub(0, "name: x\n")
    check("7. chart that reads FINE with no annotation is `none`, not an error: %s / %s"
          % (read_publisher("r", "1", show)[0], read_publisher("r", "1", show2)[0]),
          read_publisher("r", "1", show)[0] == "none" and read_publisher("r", "1", show2)[0] == "none")
    show, calls = stub(1, "", "Error: failed to perform FetchReference: not found")
    st, msg = read_publisher("r", "1", show, pause=0)
    check("7. a NOT-FOUND chart is an error labelled permanent and is NOT retried: %d call(s), %r"
          % (len(calls), msg[-24:]), st == "error" and len(calls) == 1 and "permanent-looking" in msg)
    show, calls = stub(1, "", "Get https://ghcr.io/v2/: net/http: TLS handshake timeout")
    st, msg = read_publisher("r", "1", show, pause=0)
    check("7. a TRANSIENT-looking failure is retried 3 times then reported AS transient: %d call(s), %r"
          % (len(calls), msg[-60:]), st == "error" and len(calls) == 3 and "transient-looking" in msg)
    def flaky(ref, ver, _n=[0]):
        _n[0] += 1
        return ("", 1, "i/o timeout") if _n[0] < 3 else (chart_with, 0, "")
    check("7. a blip that clears on the third attempt is NOT a failure: %s"
          % (read_publisher("r", "1", flaky, pause=0),),
          read_publisher("r", "1", flaky, pause=0) == ("ok", "krateo-platformops/portal"))

    # 8. normalise_source.
    n = normalise_source
    check("8. normalise: .git, trailing slash, http, non-github kept raw: %s"
          % [n("https://github.com/a/b.git"), n("https://github.com/a/b/"), n("http://github.com/a/b"),
             n("https://gitlab.com/a/b")],
          [n("https://github.com/a/b.git"), n("https://github.com/a/b/"), n("http://github.com/a/b"),
           n("https://gitlab.com/a/b")] == ["a/b", "a/b", "a/b", "https://gitlab.com/a/b"])

    # 9. the LIVE sources and pins. portal's declared list must carry what portal publishes that we
    #    pin, and chart_refs must resolve EVERY member -- else read_publishers silently reads fewer.
    live = dict(load_sources() or [])
    portal = live.get("krateo-platformops/portal", set())
    # 23 since 2026-12-24, when groups-page was first pinned as a component and added to the portal publisher row
    # (portal tag 1.8.319 carries helm/groups-page; portal's retracted-versions.yaml names it nowhere), so a retraction of it is enforceable.
    # 22 since 2026-12-16, when blueprint-onboarding-page was first pinned as a component (installer#1779)
    # and added to the portal publisher row, probed at portal tag 1.8.304, so a retraction of it is enforceable.
    # 21 since 2026-12-06, when access-requests-page was first pinned as a component (installer#1390)
    # and added to the portal publisher row so a retraction of it is enforceable.
    # 20 since 2026-12-02: services-page was added when portal retracted it (published once at
    # 1.8.278, then the chart was removed in portal#663). The count is asserted on purpose -- it is
    # what catches a chart being dropped from the declaration, which would make that publisher's
    # retraction of it silently unenforceable. Move it deliberately, with the reason, never to
    # make a run go green.
    check("9. live: portal declares public-pages, builder-publish AND services-page, 23 in all: %d"
          % len(portal),
          {"public-pages", "builder-publish", "services-page"} <= portal and len(portal) == 23)
    refs = chart_refs(everything)
    check("9. live: chart_refs resolves every scope member: %d of %d" % (len(refs), len(everything)),
          len(refs) == len(everything))
    pp = [n for n, c in real_charts.items() if c == "public-pages"]
    check("9. live: the public-pages pin resolves to .../charts/public-pages: %s"
          % [refs[n][0] for n in pp], len(pp) == 1 and refs[pp[0]][0].endswith("/charts/public-pages"))
    cp = [n for n in everything if refs[n][0].startswith("oci://ghcr.io/krateo-platformops/charts/")
          and n == "core-provider"]
    check("9. live: a Chart.yaml DEPENDENCY resolves too: %s" % [refs[n] for n in cp], len(cp) == 1)
    # builder-publish is in the list but pinned nowhere: the forward arm cannot reach it.
    pinned_charts = set(real_charts.values())
    check("9. builder-publish is listed but NOT pinned, so the forward arm cannot enforce it",
          "builder-publish" in portal and "builder-publish" not in pinned_charts)

    # 10. main() runs the forward arm and fails on it.
    src = Path(__file__).read_text()
    check("10. main() classifies, prints, and returns 1 on forward failures",
          "forward_classify(scope, charts, sources, read_publishers(refs), aliases)" in src
          and "    if fwd_lines:" in src and src.index("    if fwd_lines:") > src.index("    if bad:\n        print(refusal_scope_line"))

    good = res["fail"] == 0
    print("check-retracted-versions forward arm: %s -- %d case(s), %d falsifier(s), %d failure(s)"
          % ("OK" if good else "FAIL", res["cases"], res["fals"], res["fail"]))
    return good


def _transport_cases():
    """The fetch transport and its outcome classes. Offline: `get` is injected and main() is run
    with fetch_list/resolve_sha/load_sources stubbed. No credential is read or needed -- the
    'token' below is a literal dummy string, never a real value."""
    import contextlib
    import io
    res = {"cases": 0, "fals": 0, "fail": 0}

    def check(label, cond, falsifier=False):
        res["cases"] += 1
        res["fals"] += 1 if falsifier else 0
        if not cond:
            res["fail"] += 1
        print("%s  %s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", label))

    def http(code):
        return urllib.error.HTTPError("http://x", code, "m", {}, None)

    def raising(code):
        def g(url, token=None, accept=None, headers=None):
            raise http(code)
        return g

    # 1. classify_http keeps the four outcomes apart.
    k404a, t404a = classify_http(404, True)
    k404u, t404u = classify_http(404, False)
    k401, t401 = classify_http(401, True)
    k403, t403 = classify_http(403, False)
    check("T1. 404 AUTHENTICATED = 'missing', says the file does not exist: %s" % k404a,
          k404a == "missing" and "DOES NOT EXIST" in t404a, falsifier=True)
    check("T2. 404 UNAUTHENTICATED = 'unknown', names the missing token and the private-repo case: %s"
          % k404u, k404u == "unknown" and TOKEN_ENV in t404u and "PRIVATE" in t404u
          and "DOES NOT EXIST" not in t404u, falsifier=True)
    check("T3. 401 and 403 = 'auth', never read as absence or an empty list: %s/%s" % (k401, k403),
          k401 == k403 == "auth" and "NOT an absent file" in t401 and "NOT an absent file" in t403
          and "DOES NOT EXIST" not in t401 + t403, falsifier=True)
    check("T4. the 404-authed, 404-unauthed and auth texts are pairwise distinct",
          len({t404a, t404u, t401}) == 3, falsifier=True)

    # 2. fetch_list: transport, URL and headers per mode, and the kind it reports.
    seen = []

    def rec(url, token=None, accept=None, headers=None):
        seen.append((url, token, accept, headers))
        return "retracted: []\n"
    tr, body, kind, _ = fetch_list("o/r", "abc", "DUMMY", None, get=rec)
    url, tok, acc, hdr = seen[-1]
    check("T5. with a token: Contents API URL, Bearer-capable token, raw Accept, API version, "
          "transport line names it",
          kind == "ok" and url == "https://api.github.com/repos/o/r/contents/retracted-versions.yaml?ref=abc"
          and tok == "DUMMY" and acc == "application/vnd.github.raw"
          and hdr == {"X-GitHub-Api-Version": "2022-11-28"} and "Contents API (authenticated)" in tr
          and body == "retracted: []\n")
    tr, _, kind, _ = fetch_list("o/r", "abc", None, None, get=rec)
    check("T6. without a token: the existing raw URL, and the transport line says UNauthenticated",
          seen[-1][0] == RAW % ("o/r", "abc") and "UNauthenticated" in tr and kind == "ok")
    req = []
    orig = urllib.request.urlopen

    class _R:
        def __enter__(s): return s
        def __exit__(s, *a): return False
        def read(s): return b"x"

    def fake(r, timeout=0):
        req.append(r)
        return _R()
    urllib.request.urlopen = fake
    try:
        _get("https://api.github.com/x", "DUMMY", "application/vnd.github.raw",
             {"X-GitHub-Api-Version": "2022-11-28"})
    finally:
        urllib.request.urlopen = orig
    h = {k.lower(): v for k, v in req[0].header_items()}
    check("T7. _get puts Authorization: Bearer, Accept, API version and a GENERIC User-Agent on the wire",
          h.get("authorization") == "Bearer DUMMY" and h.get("accept") == "application/vnd.github.raw"
          and h.get("x-github-api-version") == "2022-11-28" and h.get("user-agent") == "krateo-installer-ci")
    for code, authed, want in ((404, True, "missing"), (404, False, "unknown"),
                               (401, True, "auth"), (403, True, "auth"), (403, False, "auth")):
        _, b, k, _ = fetch_list("o/r", "main", "DUMMY" if authed else None, None, get=raising(code))
        check("T8. fetch_list: HTTP %d %s -> %r with NO body" % (code, "authed" if authed else "unauthed", k),
              k == want and b is None, falsifier=True)

    def boom(url, token=None, accept=None, headers=None):
        raise urllib.error.URLError("dns")
    _, b, k, _ = fetch_list("o/r", "main", "DUMMY", None, get=boom)
    check("T8b. fetch_list: a network error is 'net' with NO body, never an empty list: %r" % k,
          k == "net" and b is None, falsifier=True)

    # 3. owner-scoped token lookup.
    env = {"RETRACTION_API_TOKEN": "A", "RETRACTION_API_TOKEN_KRATEO_BLUEPRINTS": "B"}
    check("T9. api_token_for: owner-specific beats shared; shared is the fallback; none -> None",
          api_token_for("krateo-blueprints/x", env) == "B" and api_token_for("krateo-platformops/x", env) == "A"
          and api_token_for("krateo-platformops/x", {}) is None)

    # 4. main() end to end: every non-ok outcome returns 1 and prints its own distinct reason.
    g = globals()
    saved = {n: g[n] for n in ("fetch_list", "resolve_sha", "load_sources")}
    outs = {}
    try:
        g["resolve_sha"] = lambda repo, token: None
        g["load_sources"] = lambda: [("o/r", {"c"})]
        for kind in ("missing", "unknown", "auth", "error", "net"):
            g["fetch_list"] = lambda repo, ref, a, t=None, _k=kind: (
                "T", None, _k, classify_http({"missing": 404, "unknown": 404, "auth": 403}.get(_k, 500),
                                              _k == "missing")[1])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main()
            outs[kind] = (rc, buf.getvalue())
        g["fetch_list"] = lambda repo, ref, a, t=None: ("T", "retracted: [\n", "ok", "")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_bad = main()
    finally:
        g.update(saved)
    check("T10. main() FAILS CLOSED (rc 1) on every unreadable kind: %s"
          % {k: v[0] for k, v in outs.items()},
          all(v[0] == 1 for v in outs.values()) and len(outs) == 5, falsifier=True)
    check("T11. main() prints the kind and the transport on the error line",
          all(("[%s]" % k) in v[1] and "via T" in v[1] and "FAILING CLOSED" in v[1] for k, v in outs.items()))
    check("T12. main() messages differ between 404-authed, 404-unauthed and 403",
          len({outs[k][1] for k in ("missing", "unknown", "auth")}) == 3
          and "DOES NOT EXIST" in outs["missing"][1] and TOKEN_ENV in outs["unknown"][1]
          and "AUTHENTICATION" in outs["auth"][1], falsifier=True)
    check("T13. a body that fetched but is invalid YAML still fails closed (unchanged)", rc_bad == 1,
          falsifier=True)

    good = res["fail"] == 0
    print("check-retracted-versions transport arm: %s -- %d case(s), %d falsifier(s), %d failure(s)"
          % ("OK" if good else "FAIL", res["cases"], res["fals"], res["fail"]))
    return good


def _published_cases():
    """published-charts.yaml as the authority for a publisher's charts, in BOTH directions, and the
    fail-closed arms. Offline: `get` is injected; main() runs with the fetchers stubbed."""
    import contextlib
    import io
    res = {"cases": 0, "fals": 0, "fail": 0}

    def check(label, cond, falsifier=False):
        res["cases"] += 1
        res["fals"] += 1 if falsifier else 0
        if not cond:
            res["fail"] += 1
        print("%s  %s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", label))

    def listing(*names):
        return "charts:\n" + "".join("  - %s\n" % n for n in names)

    declared = {"a", "b"}
    # 1. The publisher lists a chart this repo does not declare: its list is the authority.
    eff, notes, errs = resolve_authority("o/r", declared, ("ok", listing("a", "b", "c"), ""), {"a", "x"})
    check("P1. a chart the publisher lists and we do not declare is accepted, the publisher's list wins",
          eff == {"a", "b", "c"} and not errs and any("c" in n for n in notes), falsifier=True)
    i_new, e_new = index_entries([{"version": "1.0.1", "charts": ["c"], "use": "1.0.0", "reason": "r"}],
                                 "o/r", eff)
    i_old, e_old = index_entries([{"version": "1.0.1", "charts": ["c"], "use": "1.0.0", "reason": "r"}],
                                 "o/r", declared)
    check("P2. the same retraction of `c` is accepted with the publisher's list and refused with our copy",
          not e_new and bool(i_new) and bool(e_old), falsifier=True)

    # 2. The dangerous direction: we declare AND pin a chart the publisher does not list.
    eff, notes, errs = resolve_authority("o/r", declared, ("ok", listing("a"), ""), {"a", "b"})
    check("P3. a chart we pin and declare that the publisher does not list is an ERROR naming it",
          len(errs) == 1 and "b" in errs[0] and "dangerous" in errs[0], falsifier=True)
    eff, notes, errs = resolve_authority("o/r", declared, ("ok", listing("a"), ""), {"a"})
    check("P4. the same chart, declared but NOT pinned, is only a stale-line note",
          not errs and any("stale" in n and "b" in n for n in notes) and eff == {"a"})

    # 3. No file: our copy stays the authority, for both flavours of 404.
    for kind in ("missing", "unknown"):
        eff, notes, errs = resolve_authority("o/r", declared, (kind, None, "t"), {"a", "b"})
        check("P5. no published-charts.yaml (%s): our copy stays the authority, no error" % kind,
              eff == declared and not errs and bool(notes))

    # 4. Unreadable or malformed: FAIL CLOSED, never read as absent.
    for kind in ("auth", "error", "net"):
        eff, notes, errs = resolve_authority("o/r", declared, (kind, None, "boom"), {"a"})
        check("P6. unreadable [%s] fails closed and says FAILING CLOSED" % kind,
              len(errs) == 1 and "FAILING CLOSED" in errs[0] and "boom" in errs[0], falsifier=True)
    for label, body in (("invalid YAML", "charts: [\n"), ("no charts key", "other: 1\n"),
                        ("empty list", "charts: []\n"), ("not a mapping", "- a\n"),
                        ("a non-string entry", "charts:\n  - a\n  - 3\n"), ("a blank entry", "charts:\n  - ''\n")):
        eff, notes, errs = resolve_authority("o/r", declared, ("ok", body, ""), {"a"})
        check("P7. a published file with %s fails closed and the authority stays declared" % label,
              len(errs) == 1 and "FAILING CLOSED" in errs[0] and eff == declared, falsifier=True)

    # 5. The transport: right URL per mode.
    seen = []

    def rec(url, token=None, accept=None, headers=None):
        seen.append((url, token, accept))
        return listing("a")

    fetch_published("o/r", "abc", "tok", None, rec)
    fetch_published("o/r", "abc", None, None, rec)
    fetch_list("o/r", "abc", "tok", None, rec)
    check("P8. published-charts.yaml is fetched from Contents API / raw, retracted-versions.yaml unchanged",
          seen[0][0] == "https://api.github.com/repos/o/r/contents/published-charts.yaml?ref=abc"
          and seen[1][0] == "https://raw.githubusercontent.com/o/r/abc/published-charts.yaml"
          and seen[2][0] == "https://api.github.com/repos/o/r/contents/retracted-versions.yaml?ref=abc")

    # 6. main() end to end with the fetchers stubbed: an unreadable or disagreeing file returns 1.
    g = globals()
    saved = {n: g[n] for n in ("fetch_list", "fetch_published", "resolve_sha", "load_sources", "pin_charts", "load_deps")}
    outs = {}
    try:
        g["resolve_sha"] = lambda repo, token: None
        g["load_sources"] = lambda: [("o/r", {"c"})]
        g["pin_charts"] = lambda: {"c": "c"}
        g["load_deps"] = lambda: {}
        g["fetch_list"] = lambda repo, ref, a, t=None: ("T", "retracted: []\n", "ok", "")
        for name, ans in (("auth", ("T", None, "auth", "denied")), ("disagree", ("T", listing("z"), "ok", ""))):
            g["fetch_published"] = lambda repo, ref, a, t=None, _a=ans: _a
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main()
            outs[name] = (rc, buf.getvalue())
    finally:
        g.update(saved)
    check("P9. main() returns 1 on an unreadable published file and on one that disagrees, naming it",
          all(v[0] == 1 and "published-charts.yaml" in v[1] and "FAILING CLOSED" in v[1] for v in outs.values())
          and len(outs) == 2, falsifier=True)

    good = res["fail"] == 0
    print("check-retracted-versions published-charts arm: %s -- %d case(s), %d falsifier(s), %d failure(s)"
          % ("OK" if good else "FAIL", res["cases"], res["fals"], res["fail"]))
    return good


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-retracted-versions.py", allow_abbrev=False,
                                 description='retracted-versions gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    if "--self-test" in sys.argv[1:]:
        sys.exit(0 if self_test() else 1)
    sys.exit(main())
