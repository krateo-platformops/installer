#!/usr/bin/env python3
"""CI guard: a pin bump must point at a commit whose OWN repo CI was green.

WHY THIS EXISTS. On 2026-10-27 this repo pinned frontend 1.8.12 and rolled it to
krateo-057. That tag is commit 191e7f65, whose `test` job on main was FAILURE, with 52
tests silently not collecting. Nothing objected, because:

  - the pin PR's checks are about the CHART (pin-kinds, pin-fields, feature-keys,
    fill-defaults, no-unknowns) and the reviewer verified chart contents by unpacking
    both artifacts and diffing them -- all correct, and all about the chart;
  - the component's release workflows (release-oci / release-notes / release-tag) are
    TAG-TRIGGERED and independent of `test`, so a tag cuts cleanly over a red main.

A green release workflow is not a green repo. Every check in the path was about the
chart; none was about the code.

HOW IT RESOLVES THE REPO, without a hardcoded map. A published chart names its own
source repositories in its `sources` annotation, and its `appVersion` is the app repo's
tag. So for each changed pin:

    chart version -> helm show chart -> appVersion + sources[]
    for each source repo that HAS a tag == appVersion:
        tag -> commit sha -> that repo's test workflow conclusion at that sha

TWO OUTCOMES ARE FAILURES, and the second is the worse one:

    conclusion == failure   the code was red at that commit
    no run exists           NOTHING EVER TESTED that commit, which reads
                            identically to "nothing was wrong"

NOT-FOUND IS NOT A PASS. If no source repo carries a tag matching appVersion, this
reports UNRESOLVED and fails, rather than silently approving. A guard that cannot find
its subject must say so -- an unresolvable pin is exactly where an untested commit hides.
"""
import base64
import json
import os
import re
import subprocess
import sys

import yaml



# A GitHub App token is PER INSTALLATION, i.e. per org, and `create-github-app-token` mints it for
# exactly one owner. The workflow used to mint one for ${{ github.repository_owner }} alone, which
# made every pin outside krateo-platformops unreadable -- 26 of 68 (krateo-agentiko 17,
# krateo-blueprints 9), all of them private, so the repo-scoped GITHUB_TOKEN cannot see them either.
# That is not a permissions bug to tune: one token CANNOT span two orgs.
#
# So the workflow now mints one token per org and exports each as PIN_CI_TOKEN_<OWNER>, and every
# `gh api repos/<owner>/...` call is routed to the token for THAT owner. The owner is already in the
# slug at every call site, so it is read out of the argv here rather than threaded through a dozen
# signatures -- one place to get right instead of twelve to keep in step.
_OWNER_IN_PATH = re.compile(r"^/?repos/([^/]+)/")

def _token_env_for(args):
    """GH_TOKEN override for a `gh api repos/<owner>/...` call, or None to use the default."""
    for a in args:
        m = _OWNER_IN_PATH.match(str(a))
        if not m:
            continue
        owner = m.group(1)
        key = "PIN_CI_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", owner).upper()
        tok = os.environ.get(key)
        TOKEN_USE.setdefault(owner, "per-org App token" if tok else
                             "default GITHUB_TOKEN (no per-org App token)")
        LAST_OWNER.append(owner)
        return tok
    return None


# Which token answered for which owner. Printed at the end, because "26 pins went unverified" must
# name the org whose App installation is missing rather than read as a mysterious drop in coverage.
TOKEN_USE = {}

# Owners whose read ACTUALLY FAILED on a permission/visibility error. Separate from TOKEN_USE on
# purpose: having no per-org token is only a PROBLEM if something was then unreadable. The first
# version warned on "no token" alone and cried wolf the moment krateo-blueprints was made public --
# the repo read fine, the gate passed, and it still told the reader to go install a GitHub App. A
# warning that fires on a successful run is worse than none, because it trains the next person to
# scroll past the one that matters.
BLIND_OWNERS = set()
LAST_OWNER = []


def note_unreadable(slug):
    """Called where a repo read is refused, so the warning names only orgs we were actually blind to."""
    owner = slug.split("/")[0] if "/" in slug else slug
    key = "PIN_CI_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", owner).upper()
    if not os.environ.get(key):
        BLIND_OWNERS.add(owner)


def sh(*args, check=False):
    env = None
    tok = _token_env_for(args)
    if tok:
        env = dict(os.environ, GH_TOKEN=tok, GITHUB_TOKEN=tok)
    p = subprocess.run(args, capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        print(f"::error::command failed: {' '.join(args)}\n{p.stderr.strip()[:500]}")
        sys.exit(1)
    return p.stdout.strip(), p.returncode, p.stderr.strip()


class BaseUnreadable(Exception):
    """The base ref (or a pin file inside it) could not be read.

    A THIRD OUTCOME, deliberately not folded into "no pins changed". changed_pins() used to
    `continue` past a failed `git show`, so an unreadable base returned the same empty list as a
    PR that changes no pin, and main() printed "no pin version changed in this PR -- nothing to
    check" and exited 0. A gate that cannot see its own input must not report on it."""


def _resolve_base(base_ref, root):
    """Resolved commit SHA of base_ref, or raise BaseUnreadable quoting git's own error."""
    out, rc, err = sh("git", "-C", root, "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}")
    if rc != 0 or not out:
        raise BaseUnreadable(
            f"base ref '{base_ref}' does not resolve to a commit "
            f"(git rev-parse --verify '{base_ref}^{{commit}}' exit {rc}: {err or 'no output'}). "
            f"The workflow must fetch the base branch before this gate runs.")
    return out


def changed_pins(base_ref, root="."):
    """Compare pins against base_ref. Returns {"pins": [...], "compared": int, "base_sha": str}.

    Three outcomes, not two: pins changed (pins non-empty), no pins changed (pins empty, compared
    > 0), and base unreadable (raises BaseUnreadable). `compared` is the denominator: how many pin
    entries in the working tree were set against the base, so "0 changed of 95" is distinguishable
    from "0 compared"."""
    out = []
    compared = 0
    base_sha = _resolve_base(base_ref, root)
    for path, loader in (("chart/files/component-pins.yaml", "pins"),
                         ("chart/Chart.yaml", "deps")):
        # Read at the RESOLVED SHA: the ref resolved above, so a failure here is the PATH being
        # absent inside a readable base -- a different fault from an unresolvable ref.
        before, rc, err = sh("git", "-C", root, "show", f"{base_sha}:{path}")
        if rc != 0:
            raise BaseUnreadable(
                f"base ref '{base_ref}' resolves to {base_sha} but '{path}' cannot be read in it "
                f"(git show '{base_sha}:{path}' exit {rc}: {err or 'no output'})")
        try:
            after = open(os.path.join(root, path)).read()
        except FileNotFoundError:
            raise BaseUnreadable(f"'{path}' is missing from the working tree, so it cannot be "
                                 f"compared against {base_ref} @ {base_sha}")
        b = yaml.safe_load(before) or {}
        a = yaml.safe_load(after) or {}
        if loader == "pins":
            bm = {c["name"]: c for c in (b.get("components") or []) if isinstance(c, dict)}
            am = {c["name"]: c for c in (a.get("components") or []) if isinstance(c, dict)}
        else:
            bm = {d["name"]: d for d in (b.get("dependencies") or [])}
            am = {d["name"]: d for d in (a.get("dependencies") or [])}
        for name, entry in am.items():
            compared += 1
            old = (bm.get(name) or {}).get("version")
            new = entry.get("version")
            if new and old != new:
                out.append({
                    "name": name,
                    "chart": entry.get("chart", name),
                    "version": new,
                    "previous": old,
                    "repo": entry.get("repository") or entry.get("repo"),
                    # EXPLICIT, PER PIN, NEVER INFERRED. See the `upstream` arm in main().
                    "upstream": bool(entry.get("upstream")),
                    # Same philosophy, different question: `upstream` says "this chart's app
                    # belongs to someone else, assert nothing"; `ciRepo` says "assert THIS repo
                    # and do not guess from `sources`". Both must be written by hand in a
                    # reviewed diff, because an inferred exemption is how a Krateo component
                    # drifts into unverified without anyone choosing it.
                    "ciRepo": (entry.get("ciRepo") or "").strip() or None,
                    "source_file": path,
                })
    return {"pins": out, "compared": compared, "base_sha": base_sha}


def chart_metadata(oci_repo, chart, version):
    txt, rc, _err = sh("helm", "show", "chart", f"{oci_repo}/{chart}", "--version", version)
    if rc != 0:
        return None
    try:
        return yaml.safe_load(txt) or {}
    except yaml.YAMLError:
        return None


# STAMPED PROVENANCE beats inference, and it was there all along.
#
# This gate resolved a pin by GUESSING: appVersion -> a tag of the same name in a `sources` repo ->
# that commit. For a WRAPPER chart that link does not exist by construction, because the appVersion
# names somebody else's app:
#     krateo-observability     0.1.28  appVersion 3.2.0    = its clickstack DEPENDENCY
#     otel-collector-daemonset 0.1.18  appVersion 0.158.0  = upstream opentelemetry-collector
# Neither can ever match a tag in a Krateo repo, so both reported UNRESOLVED and failed -- a true
# statement about the inference, read as a finding about the pin. Measured on installer#687.
#
# Every chart in this estate already publishes its own provenance as standard OCI annotations,
# and this gate never looked:
#     org.opencontainers.image.revision  the exact source commit
#     org.opencontainers.image.source    the source repository URL
# Verified present on all six charts checked (krateo-observability 7d444aad, the two collectors
# 61347d84 / 6eda6111, github-provider-kog cdae2bc6, core-provider 35a1f230, authn 75aedb15).
#
# WHY THIS IS NOT THE `sources`-AIMED-UPSTREAM ROUTE, which was proposed and rejected: resolving
# appVersion against ClickStack's or upstream collector's OWN tags would make this gate assert
# SOMEBODY ELSE'S CI. That is not a weaker version of the same claim -- it is a different claim
# wearing the same green tick, which is the exact failure this gate exists to catch. The stamp
# points at the commit THIS CHART WAS BUILT FROM, in the repo that built it, so the sentence
# "the code this pin deploys was tested by the people who wrote it" survives intact.
#
# THE STAMP IS THE FALLBACK, NOT THE PRIMARY -- see the ordering comment in main(). Inference
# runs first because when it resolves it points at the APP's own repo, which is the stronger claim.
# The detail line names the route used, so a reader can tell which claim was actually checked.
STAMP_REVISION = "org.opencontainers.image.revision"
STAMP_SOURCE = "org.opencontainers.image.source"


def stamped_provenance(meta):
    """(slug, sha) from the chart's own OCI annotations, or (None, None) when unstamped.

    A 40-hex revision only: a short or absent value is NOT trusted into a silent pass, it simply
    declines and lets the inference fallback report whatever it reports."""
    ann = (meta or {}).get("annotations") or {}
    sha = str(ann.get(STAMP_REVISION) or "").strip()
    src = str(ann.get(STAMP_SOURCE) or "").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None, None
    slug = repo_slug(src)
    return (slug, sha) if slug else (None, None)


def repo_slug(url):
    m = re.search(r"github\.com[:/]+([^/]+/[^/.]+)", url or "")
    return m.group(1) if m else None


def repo_readable(slug):
    """Can this token see the repo at all? Distinguishes NO ACCESS from NO SUCH TAG.

    CI runs with the repo-scoped GITHUB_TOKEN, which CANNOT read a PRIVATE repo in another org.
    26 of this chart's 66 pins are cross-org (krateo-agentiko, krateo-blueprints), and several of
    those repos are private -- so in CI their tag lookups fail for a reason that has nothing to do
    with the pin. Without this distinction the gate reports "appVersion X matches no tag", which
    sends the reader looking for a tag that exists. Measured: the same lookup succeeds from a
    developer token and fails in CI, so a local run is NOT equivalent to the CI run.
    """
    _, rc, _err = sh("gh", "api", f"repos/{slug}", "--jq", ".full_name")
    if rc != 0:
        note_unreadable(slug)
    return rc == 0


def tag_sha(slug, tag):
    out, rc, _err = sh("gh", "api", f"repos/{slug}/git/ref/tags/{tag}",
                 "--jq", '.object.sha + " " + .object.type')
    if rc != 0:
        return None
    sha, _, kind = out.partition(" ")
    # ANNOTATED TAGS: /git/ref/tags/X returns the TAG OBJECT's sha, not the commit's. Checking CI
    # against the tag-object sha finds nothing and reads as "no CI ran" -- it produced three bogus
    # verdicts before this dereference was added.
    if kind.strip() == "tag":
        out2, rc2, _err = sh("gh", "api", f"repos/{slug}/git/tags/{sha}", "--jq", ".object.sha")
        return out2 or None if rc2 == 0 else None
    return sha or None


def resolve_chart_tag(slug, chart, version, lookup=None):
    """(tag, sha, prefixed). PREFER `<chart>-<version>`; fall back to the bare `<version>` only
    when the prefixed tag does not exist. `lookup` is injectable so the preference is testable
    offline.

    WHY. A repo that ships SEVERAL charts cannot use the bare version as a tag, because two charts
    would claim it -- so it tags `<chart>-<version>`. But it may ALSO carry bare tags from an
    earlier life. krateo-platformops/observability does:
        refs/tags/0.1.20                              -> 8acd78be  an old krateo-observability
                                                                   release; charts/otel-collector-
                                                                   tailsampling DOES NOT EXIST there
        refs/tags/otel-collector-tailsampling-0.1.20  -> 86a4b1db  the actual chart release
    Resolving the bare tag first checked an unrelated commit and reported, confidently, that it had
    no code tests -- a true statement about the wrong commit, presented as a finding about the
    release. The bare tags 0.1.15, 0.1.16, 0.1.20, 0.1.21, 0.1.22 and 0.1.23 all exist there.

    `chart` is the name the REGISTRY sees: a pin's `chart:` key when present, else its `name`
    (frontend-crd ships `frontend-crds`)."""
    lookup = lookup or tag_sha
    prefixed = f"{chart}-{version}"
    sha = lookup(slug, prefixed)
    if sha:
        return prefixed, sha, True
    sha = lookup(slug, str(version))
    if sha:
        return str(version), sha, False
    return None, None, False


def _tree_paths(slug, sha):
    """(paths, truncated). (None, None) if unreadable."""
    out, rc, _err = sh("gh", "api", f"repos/{slug}/git/trees/{sha}?recursive=1",
                       "--jq", "{t: .truncated, p: [.tree[].path]}")
    if rc != 0:
        return None, None
    try:
        d = json.loads(out or "{}")
    except json.JSONDecodeError:
        return None, None
    return d.get("p") or [], bool(d.get("t"))


def _read_file(slug, sha, path):
    """File text at `sha`, or None if it cannot be read."""
    out, rc, _err = sh("gh", "api", f"repos/{slug}/contents/{path}?ref={sha}",
                       "-H", "Accept: application/vnd.github.raw")
    return out if rc == 0 else None


# How many Chart.yaml files may be READ to look for a chart by name when no conventional path holds
# it. Beyond this a repo is a catalogue (krateo-gcp-blueprint has 183), and reading them all per pin
# is not a gate's job.
ASSERT_READ_CAP = 12
_SEMVER_RE = re.compile(r"^v?\d+\.\d+\.\d+")


def _candidate_order(chart, chart_yamls):
    """Chart.yaml paths most likely to be THIS chart's, best first. Layouts measured across the
    three registries' source repos, not invented: charts/<chart>/ (observability, core-provider),
    helm/<chart>/ (nightly-review), operator/<chart>/ (krateo-gcp-blueprint), root and chart/
    (single-chart repos), and <group>/<suffix>/ where the chart is `<group>-<suffix>` (krateo-
    openstack-blueprint: blueprints/openstack/capabilities holds `openstack-capabilities`)."""
    def rank(path):
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        base = parent.rsplit("/", 1)[-1] if parent else ""
        if path == f"charts/{chart}/Chart.yaml":
            return 0
        if base == chart:
            return 1
        if path in ("Chart.yaml", "chart/Chart.yaml"):
            return 2
        if base and base != "chart" and chart.endswith("-" + base):
            return 3
        return None
    ranked = sorted((r, p) for p in chart_yamls for r in [rank(p)] if r is not None)
    return [p for _, p in ranked]


def assert_chart_at(chart, version, prefixed, paths, truncated, read):
    """(ok, detail). ASSERT that the commit a tag resolved to actually carries this chart at this
    version -- PART 2 of the multi-chart fix, and the part that is the repair.

    Preferring `<chart>-<version>` fixes today. This converts the NEXT wrong resolution from a
    confident verdict about an unrelated commit into a loud refusal. `paths` is the commit's tree
    and `read(path)` returns that file's text or None.

    The question is "does a Chart.yaml at this commit say name == chart and version == version?",
    asked of the conventional locations first and, failing that, of every Chart.yaml in the tree
    when there are few enough to read:

      found, name and version match            -> ACCEPT.
      found, name matches, COMMITTED semver
        differs from the pin                   -> REFUSE (kagent-crds 0.1.6 resolves to a commit
                                                  whose kagent-crds says 0.1.3).
      found, name matches, version is a
        non-semver placeholder                 -> ACCEPT, and say so. nightly-review and
                                                  clickhouse-mcp-server keep `version: CHART_VERSION`
                                                  in source and stamp it at release, so equality
                                                  cannot be demanded of them.
      no Chart.yaml names this chart           -> REFUSE (observability@8acd78be: six charts, none
                                                  of them otel-collector-tailsampling).
      a file is in the tree but unreadable,
        or the tree is truncated               -> REFUSE: absence cannot be asserted.
      > ASSERT_READ_CAP Chart.yaml files, none
        by a conventional name, BARE tag       -> ACCEPT with an explicit NOT-ASSERTED note (a
                                                  catalogue repo). A PREFIXED tag names this chart
                                                  outright, so there it is REFUSED instead.

    A single-chart repo is NOT special-cased: its chart is found at root, chart/ or helm/<chart>/
    by the same search, and a layout the search cannot see is reported, never implied checked."""
    chart_yamls = sorted(p for p in paths if p == "Chart.yaml" or p.endswith("/Chart.yaml"))
    tried = []

    def examine(path):
        """None if this file is not this chart; else (ok, detail)."""
        tried.append(path)
        text = read(path)
        if text is None:
            return False, f"{path} is in the tree but could not be read"
        try:
            meta = yaml.safe_load(text) or {}
        except yaml.YAMLError as e:
            return False, f"{path} does not parse ({e})"
        if not isinstance(meta, dict) or str(meta.get("name")) != chart:
            return None
        got = str(meta.get("version"))
        if got == str(version):
            return True, f"{path}: name={chart} version={got}"
        if _SEMVER_RE.match(got):
            return False, f"{path}: name={chart} but COMMITTED version {got}, pin is {version}"
        return True, (f"{path}: name={chart} version={got!r} (release-time placeholder, not a "
                      f"version claim, so not asserted)")

    for path in _candidate_order(chart, chart_yamls):
        r = examine(path)
        if r is not None:
            return r
    rest = [p for p in chart_yamls if p not in tried]
    if len(chart_yamls) <= ASSERT_READ_CAP:
        for path in rest:
            r = examine(path)
            if r is not None:
                return r
    elif not prefixed and not truncated:
        return True, (f"NOT ASSERTED: {len(chart_yamls)} Chart.yaml files, more than the "
                      f"{ASSERT_READ_CAP} this reads, and none at a path that names `{chart}`")
    if truncated:
        return False, (f"no Chart.yaml naming `{chart}` was found, but the commit's tree is "
                       f"TRUNCATED, so its absence cannot be asserted")
    shape = (f"the tag `{chart}-{version}` names this chart" if prefixed
             else f"the bare tag `{version}` is an unrelated release")
    return False, (f"no Chart.yaml at this commit names `{chart}` (examined {len(tried)} of "
                   f"{len(chart_yamls)}; e.g. {', '.join(chart_yamls[:2]) or 'none in tree'}): "
                   f"{shape}")


def verify_chart_commit(slug, sha, chart, version, prefixed):
    paths, truncated = _tree_paths(slug, sha)
    if paths is None:
        return False, f"the tree at {sha[:8]} could not be read, so its chart cannot be asserted"
    return assert_chart_at(chart, version, prefixed, paths, truncated,
                           lambda path: _read_file(slug, sha, path))


# Recognises a check-run that TESTS CODE, as opposed to building, scanning or publishing it.
# Built from the names actually in use across this estate, not from imagination:
#
#   frontend        test · kind · drift · gate · a11y · css-tokens
#   sse-proxy       go test                              (added in sse-proxy#28/#31)
#   core-provider   test-core-provider · test-chart-inspector · test-composition-dynamic-controller
#   snowplow        (NONE — build, lint, preflight, release-*, security/* only)
#
# It is a RECOGNISER and it FAILS CLOSED: when nothing matches, the pin fails rather than
# passes. That direction is the whole point. The earlier version of this guard only failed
# on "no check-run of ANY kind", which let two real pins through vacuously on the day it
# was written: sse-proxy 1.1.9 (11 check-runs, none a test) and snowplow 1.12.56 (13, none
# a test) -- the latter pinned and rolled to krateo-057 behind a guard reporting it green.
#
# A false negative here (a real test suite this pattern does not recognise) is a LOUD,
# correctable failure: widen the pattern. A false positive is a silent pass, which is the
# failure this guard exists to end. Keep the asymmetry.
TEST_RUN_RE = re.compile(r"(^|[^a-z])(go )?test(s|ing)?([^a-z]|$)|^(vet|kind|drift|gate)$", re.I)


def _run_id_from_url(url):
    """The workflow-run id out of a check-run's details_url.

    details_url is .../actions/runs/<run_id>/job/<job_id>. The RUN id is what the runs API is
    keyed by; the job id is not. Returns None rather than guessing.
    """
    import re as _re
    m = _re.search(r"/actions/runs/(\d+)", url or "")
    return m.group(1) if m else None


def _run_meta(slug, sha):
    """{run_id: {"e": triggering event, "p": workflow path}} for every workflow run at `sha`, or {} if unreadable.

    `p` is the run's `path` field. For a workflow written in a repository it is that file's path
    (.github/workflows/<file>); for GitHub's own dynamic workflows it is a path that is not a file of
    the repository (see _is_github_dependabot_updates). An unreadable answer is {} = UNKNOWN.
    """
    out, rc, _err = sh("gh", "api", f"repos/{slug}/actions/runs?head_sha={sha}&per_page=100",
                       "--jq", '[.workflow_runs[] | {i:(.id|tostring), e:.event, p:.path}]')
    if rc != 0:
        return {}
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {}
    return {r["i"]: {"e": r.get("e"), "p": r.get("p")} for r in rows if r.get("i")}


# GitHub's own search for newer dependencies ("Dependabot Updates") is a DYNAMIC workflow: it has no file in
# the repository. Measured 2026-12-24 on krateo-platformops/observability, run 51550032915 (commit
# cfcb4afc), read with `gh api repos/<slug>/actions/runs/<id>`:
#     event: "dynamic"   path: "dynamic/dependabot/dependabot-updates"   actor / triggering_actor: dependabot[bot]
#     name and display_title: "github_actions in / for ... - Update #1820475438"   (the check-run is named "Dependabot")
# That run failed because GitHub could not find its own updater image ("No such image:
# dependabot-updater-github-actions") and "This workflow run cannot be retried". It says nothing about the
# commit. Approved by the owner of this gate: leave out ONLY this, nothing broader.
#
# WHICH FIELDS, and why not the others. The run's `name` and the check-run's name are chosen freely by any
# workflow file (`name:`, `run-name:`, a job called "Dependabot"), so they prove nothing. The actor can also
# be a person (the "Check for updates" button runs the same workflow as that person). `event` and `path` are
# not chosen by a workflow: a repository workflow's event is one of its `on:` triggers, and `dynamic` is not
# a trigger one can write; its path is the file under .github/workflows/, never `dynamic/...`. So the rule needs
# BOTH `event == "dynamic"` AND `path == DEPENDABOT_UPDATES_PATH`, exactly. A workflow file of one's own cannot
# produce this pair as far as the documented trigger list and the file location go; that is a property of
# GitHub, not something this script can prove, which is why the left-out runs are always printed.
# The other dynamic workflows (dependency graph, CodeQL default setup, copilot) have other paths and stay judged.
DEPENDABOT_UPDATES_PATH = "dynamic/dependabot/dependabot-updates"
LEFT_OUT = {}


def _is_github_dependabot_updates(row):
    return bool(row) and row.get("e") == "dynamic" and row.get("p") == DEPENDABOT_UPDATES_PATH


def _run_events(slug, sha):
    """{run_id: triggering event} for every workflow run at `sha`, or {} if unreadable.

    {} means UNKNOWN, and the caller must then treat every failure as the code's. An unreadable
    events map must never turn a red commit green: that would be this gate reporting a pass for
    something it could not read, which is the exact failure this file exists to prevent.
    """
    out, rc, _err = sh("gh", "api", f"repos/{slug}/actions/runs?head_sha={sha}&per_page=100",
                       "--jq", '[.workflow_runs[] | {i:(.id|tostring), e:.event}]')
    if rc != 0:
        return {}
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {}
    return {r["i"]: r.get("e") for r in rows if r.get("i")}


# ---------------------------------------------------------------------------------------------
# DECLARED WAIVERS for `dispatch-red`  (.github/pin-ci-waivers.yaml)
#
# WHY. The `dispatch-red` verdict asks someone to "record, on this PR, why that dispatch failure
# is expected" -- but the gate never read a PR comment, so recording it changed nothing. And the
# failure cannot be cleared from the component's side: ci_at() judges EVERY check-run at the sha,
# not the latest per name, so a failed manual run stays attached to the commit for good and a green
# re-dispatch does not help. That left "merge while red" or "never pin this version". A waiver is
# the third option: a judgement a person made, written down in a reviewed diff, with their name.
#
# THE RULES, each asserted in check-pin-ci-fixtures.py:
#   1. It converts `dispatch-red` and NOTHING ELSE. `red` (a failed push/pull_request run, the
#      commit's own CI) is never waivable -- waiver_decision() refuses any other verdict by itself,
#      and ci_at() never reaches `dispatch-red` while a push/pull_request run is failing.
#   2. NARROW: component AND full sha AND exact check name AND run id. EVERY dispatch failure at
#      that commit must be covered, so a different failing check at the same sha still blocks.
#   3. PRINTED on every run it is used: component, sha, run, confirmer, reason.
#   4. An unused waiver is REPORTED (warning), so the file does not collect dead entries.
#   5. A malformed file FAILS the gate. A waiver file that silently does nothing is worse than none.
#   6. Nothing is deleted and no existing check is relaxed.
# ---------------------------------------------------------------------------------------------
WAIVERS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                            ".github", "pin-ci-waivers.yaml")
WAIVER_REQUIRED = ("component", "sha", "run", "check", "reason", "confirmed_by")
WAIVER_KNOWN = WAIVER_REQUIRED + ("job",)
DISPATCH_FAILS = {}


def load_waivers(path=None):
    """(waivers, errors). A missing file is no waivers; anything present but wrong is an error."""
    path = path or WAIVERS_PATH
    if not os.path.exists(path):
        return [], []
    try:
        with open(path) as f:
            doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        return [], [f"{path}: unreadable or unparseable: {e}"]
    return validate_waivers(doc)


def validate_waivers(doc):
    if doc is None:
        return [], []
    if not isinstance(doc, dict) or set(doc) - {"waivers"}:
        return [], ["top level must be a mapping with the single key `waivers`"]
    items = doc.get("waivers")
    if items is None:
        return [], []
    if not isinstance(items, list):
        return [], ["`waivers` must be a list"]
    out, errors = [], []
    for i, w in enumerate(items):
        where = f"waivers[{i}]"
        if not isinstance(w, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        bad = False
        for k in WAIVER_REQUIRED:
            v = w.get(k)
            if v is None or not str(v).strip():
                errors.append(f"{where}: missing mandatory field `{k}`")
                bad = True
        for k in sorted(set(w) - set(WAIVER_KNOWN)):
            errors.append(f"{where}: unknown field `{k}` (a typo here would silently narrow nothing)")
            bad = True
        if bad:
            continue
        if not re.fullmatch(r"[0-9a-f]{40}", str(w["sha"])):
            errors.append(f"{where}: `sha` must be a full 40-hex commit sha, got {str(w['sha'])!r}")
            continue
        if not re.fullmatch(r"\d+", str(w["run"])):
            errors.append(f"{where}: `run` must be a numeric workflow run id, got {str(w['run'])!r}")
            continue
        out.append({k: str(w[k]).strip() for k in WAIVER_KNOWN if w.get(k) is not None})
    return out, errors


def waiver_decision(verdict, waivers, component, sha, fails):
    """(waived, matched_waivers). Only `dispatch-red` is ever waivable, and only if EVERY dispatch
    failure at the commit is covered by a waiver naming the same component, sha, check and run."""
    if verdict != "dispatch-red" or not fails:
        return False, []
    matched = []
    for f in fails:
        hit = [w for w in waivers
               if w["component"] == component and w["sha"] == sha
               and w["check"] == f["n"] and f.get("run") and w["run"] == str(f["run"])]
        if not hit:
            return False, []
        matched.append(hit[0])
    return True, matched


def describe_waiver(w):
    return (f"WAIVER APPLIED: component={w['component']} sha={w['sha']} run={w['run']} "
            f"check={w['check']!r} confirmed_by={w['confirmed_by']!r} reason: "
            f"{' '.join(w['reason'].split())}")


def unused_waivers(waivers, used_keys):
    """Waivers that did not convert a dispatch-red in this run."""
    return [w for w in waivers
            if (w["component"], w["sha"], w["check"], w["run"]) not in used_keys]


# ---------------------------------------------------------------------------------------------
# CHECK-RUNS THAT ARE NOT EVIDENCE ABOUT THE CODE  (excluded from the FAILURE set, by exact name)
#
# WHY. ci_at() treats any failed check-run as the commit being red -- deliberately, because a
# component's own CI failing for any reason is not a commit to pin. `release-notes / notes` was in
# that set only because it is one of the component's release workflows, never because it is a
# correctness signal: it GENERATES RELEASE NOTES. It builds nothing, tests nothing, scans nothing
# and publishes no artifact, so its failure says nothing about whether the chart or image is sound.
#
# WHAT BROKE. The org's Claude note-generation token goes over its usage limit, so
# `release-notes / notes` fails on EVERY release across the org. THIS HAS RECURRED; it is not a
# one-off. First outage: over limit until 2026-12-07T19:00Z. Second outage, live as of 2026-12-16:
# the limit resets 2026-12-21T19:00Z (reported independently by two component owners). Expect more.
# The lines below are the FIRST outage's evidence, measured at each release's tagged commit,
# 2026-12-02, each with exactly ONE failing check-run:
#     krateo-agentiko/kagent                 0.1.28 (d1e491c3)  12 check-runs, failure: release-notes / notes
#     krateo-platformops/identity-lifecycle  0.6.4  (c274446d)  16 check-runs, failure: release-notes / notes
#     krateo-agentiko/agentgateway-policies  0.4.5  (0ab41d17)  20 check-runs, failure: release-notes / notes
# and on kagent 0.1.28 every substantive job is green (package-and-push, lint, lint-docs,
# retracted, security / chart|detect|filesystem|sbom).
#
# WHY NOT A WAIVER. A waiver converts only `dispatch-red`; this run's event is `push`, so the verdict
# is `red`, which is never waivable. And it is PERMANENT rather than temporary: ci_at() judges EVERY
# check-run at the sha, not the latest per name, so a re-run after the token resets ADDS a check-run
# and leaves the failed one attached to a commit that a release tag points at forever. Without this,
# every release tagged during the outage is unpinnable for good.
#
# HOW NARROW. Exactly the names below, compared for EQUALITY -- no prefix, no pattern, no workflow
# class. `release-oci` and `release-tag` are NOT here: they build, publish and tag, and a failure in
# them is about the artifact. The exclusion removes these check-runs from the `bad` set ONLY; every
# other failed check-run is still collected and still returns `red` (a commit failing release-notes
# AND lint is red on lint). The waiver mechanism is untouched.
#
# WHAT IT DOES NOT DO. It does not make the commit green. It only stops this one job from vetoing;
# the pending check, the test-evidence requirement and every later verdict (notested, testskipped,
# ...) still apply to what is left. A commit with NO check-run at all, or an unreadable one, returns
# `norun` before this is consulted, so it can never turn blindness into a pass.
#
# Every ignored failure is PRINTED in the verdict detail, so the exclusion is never silent.
# Asserted in check-pin-ci-fixtures.py (_release_notes_fixtures).
# ---------------------------------------------------------------------------------------------
NON_CORRECTNESS_CHECKS = frozenset({"release-notes / notes"})
IGNORED_FAILS = {}


def ci_at(slug, sha, chart=None):
    """_ci_at_core() plus a note naming any NON_CORRECTNESS_CHECKS failure it ignored."""
    verdict, detail = _ci_at_core(slug, sha, chart)
    left = LEFT_OUT.get((slug, sha))
    if left:
        detail += " [LEFT OUT of the verdict: " + "; ".join(
            f"run {x['run']} ({x['n']}): {x['reason']}" for x in left) + "]"
    ignored = IGNORED_FAILS.get((slug, sha))
    if ignored:
        detail += (f" [IGNORED non-correctness check-run failure(s), see NON_CORRECTNESS_CHECKS: "
                   f"{ignored}]")
    return verdict, detail


def _ci_at_core(slug, sha, chart=None):
    """(verdict, detail). verdict in {green, red, norun, notested, running}.

    Uses the commit's CHECK-RUNS, not a guessed workflow filename. Guessing was the first
    implementation and it was silently blind: core-provider has no `test.yaml` at all --
    its tests run as `test-core-provider` et al -- so a filename lookup returned "unknown"
    and PASSED.

    Any failed check-run is a failure, including lint or image verification: if a
    component's own CI is red for any reason, that is not a commit to pin.
    """
    out, rc, _err = sh("gh", "api", f"repos/{slug}/commits/{sha}/check-runs?per_page=100",
                 "--jq", '[.check_runs[] | {n:.name, c:.conclusion, s:.status, u:.details_url}]')
    if rc != 0:
        # Say what the API actually refused with. Collapsing 403/404/rate-limit into one
        # opaque "could not read" cost an afternoon of guessing at token scopes: the gate
        # knew the reason and threw it away.
        why = (_err or "no stderr").replace("\n", " ")[:200]
        return "norun", f"could not read check-runs for {sha[:8]}: {why}"
    try:
        runs = json.loads(out or "[]")
    except json.JSONDecodeError:
        return "norun", f"unparseable check-runs for {sha[:8]}"
    if not runs:
        return "norun", f"NO check-run of any kind for {sha[:8]}"

    BAD_CONCLUSIONS = ("failure", "timed_out", "cancelled", "action_required")
    IGNORED_FAILS.pop((slug, sha), None)  # a stale entry from an earlier call must not leak in
    # Drop ONLY the exact-named non-correctness check-runs; every other failure stays in bad_runs.
    ignored = sorted({r["n"] for r in runs
                      if r.get("c") in BAD_CONCLUSIONS and r.get("n") in NON_CORRECTNESS_CHECKS})
    # "all N passed" must NOT count a run we ignored: one of them FAILED. Reporting 12 passed
    # when 11 passed and 1 was ignored is exactly the kind of sentence this gate exists to refuse,
    # and the appended IGNORED note does not make the count true.
    n_counted = len([r for r in runs if r.get("n") not in NON_CORRECTNESS_CHECKS])
    if ignored:
        IGNORED_FAILS[(slug, sha)] = ignored
    bad_runs = [r for r in runs if r.get("c") in BAD_CONCLUSIONS
                and r.get("n") not in NON_CORRECTNESS_CHECKS]
    meta = {}
    LEFT_OUT.pop((slug, sha), None)
    if bad_runs:
        # GitHub's own "Dependabot Updates" runs (event dynamic AND its fixed path) that FAILED are left out, and
        # named. Everything else is judged as before; an unreadable list of runs leaves nothing out.
        meta = _run_meta(slug, sha)
        left = [r for r in bad_runs if _is_github_dependabot_updates(meta.get(_run_id_from_url(r.get("u") or "")))]
        if left:
            LEFT_OUT[(slug, sha)] = [{"n": r["n"], "run": _run_id_from_url(r.get("u") or ""),
                                      "reason": "failed run of GitHub's own Dependabot Updates (event dynamic, path "
                                                + DEPENDABOT_UPDATES_PATH + "); it is about dependency updates, not this commit"}
                                     for r in left]
            gone = {id(r) for r in left}
            runs = [r for r in runs if id(r) not in gone]
            bad_runs = [r for r in bad_runs if id(r) not in gone]
            n_counted = len([r for r in runs if r.get("n") not in NON_CORRECTNESS_CHECKS])
            if not runs:
                return "notested", (f"the only check-run(s) at {sha[:8]} were GitHub's own Dependabot Updates run(s) "
                                    f"left out of the verdict: nothing tested this code")
    bad = sorted({r["n"] for r in bad_runs})
    pending = sorted({r["n"] for r in runs if r.get("s") != "completed"})
    if bad:
        # A MANUAL DISPATCH IS NOT THE COMMIT'S CI, and conflating the two reported a release as
        # broken on the evidence that its fix WORKS.
        #
        # Measured 2026-11-24 on core-provider 2.13.129 (bf0a422e). Two check-runs named
        # `exercise (kind)`, both workflow_dispatch, dispatched two seconds apart by the release's
        # author: one exercising 2.13.129 PASSED, one exercising 2.13.128 FAILED -- the latter a
        # deliberate NEGATIVE CONTROL for #636, whose failure is its wanted outcome and which the
        # release notes cite as evidence. A green control would have proved nothing. All four
        # `push` runs at that commit were green (release-tag, preflight-refs, lint, security).
        # This gate called the commit RED and blocked the pin.
        #
        # So the triggering EVENT decides what a failure is evidence about:
        #   push / pull_request  -- ran because the code arrived. A failure is the code's.
        #   workflow_dispatch / schedule / repository_dispatch -- ran because a human or a timer
        #     asked, with inputs this gate cannot see. The run may target a DIFFERENT version
        #     entirely, as it did here, so its failure says nothing about this commit.
        #
        # IT IS RECLASSIFIED, NOT FORGIVEN. A dispatch failure still FAILS THIS GATE, under its own
        # verdict and its own message, because "not the commit's CI" is not the same as "fine" and
        # a gate must not make a judgement call that belongs to a person. What changes is that the
        # message now says what is true: a manual run failed, the commit's own CI did not.
        # Passing it would need a named, recorded exception -- deliberately NOT built here, by the
        # author who was blocked by this gate when writing it.
        events = {k: v.get("e") for k, v in meta.items()}
        if events:
            def _ev(r):
                rid = _run_id_from_url(r.get("u") or "")
                return events.get(rid)
            code_bad = sorted({r["n"] for r in bad_runs if _ev(r) in ("push", "pull_request", None)})
            disp_bad = sorted({"%s [%s]" % (r["n"], _ev(r)) for r in bad_runs
                               if _ev(r) not in ("push", "pull_request", None)})
            if code_bad:
                return "red", f"{len(runs)} check-runs at {sha[:8]}, FAILED: {code_bad[:4]}"
            if disp_bad:
                # Structured form of the same failures, for the waiver matcher. The text in
                # `detail` is for people; matching on prose would be matching on a message that
                # someone will reword. Keyed by (slug, sha) so a second pin at another commit
                # cannot read this one's failures.
                DISPATCH_FAILS[(slug, sha)] = [
                    {"n": r["n"], "run": _run_id_from_url(r.get("u") or ""), "ev": _ev(r)}
                    for r in bad_runs if _ev(r) not in ("push", "pull_request", None)]
                n_push = sum(1 for e in events.values() if e in ("push", "pull_request"))
                return "dispatch-red", (
                    f"{len(runs)} check-runs at {sha[:8]}: the commit's own CI "
                    f"({n_push} push/pull_request run(s)) is NOT failing, but a manually "
                    f"triggered run failed: {disp_bad[:4]}. A dispatch can target another "
                    f"version, so this is not a verdict on this commit -- and not a pass either. "
                    f"Someone must state why that failure is expected.")
        return "red", f"{len(runs)} check-runs at {sha[:8]}, FAILED: {bad[:4]}"
    if pending:
        return "running", f"{len(runs)} check-runs at {sha[:8]}, still running: {pending[:3]}"

    # Everything green -- but green at WHAT? A commit whose only checks build, scan and
    # publish it has not been tested, and "CI was green" would be read as "the code was
    # tested". That does not follow, and a check-run COUNT cannot separate the two either
    # (11 for an untested repo against 13 for another untested one).
    # A TEST-SHAPED RUN IS EVIDENCE ONLY IF IT ACTUALLY SUCCEEDED.
    #
    # This line used to match on the NAME alone, and that was fail-open. `skipped` and `neutral`
    # are in neither the `bad` set above (which lists failure/timed_out/cancelled/action_required)
    # nor `pending` (status != completed), so a skipped test run fell straight through to the name
    # match and reported:
    #
    #     test conclusion=skipped  ->  green  "all 2 passed at <sha>, incl. ['test']"
    #
    # i.e. the gate claimed the code was tested by a job that did not run. Measured by stubbing the
    # check-runs response, 2026-11-11, while answering whether a job named exactly `test` would be
    # recognised -- the answer was yes, and this was sitting behind it. A conditional test job
    # (paths filter, draft guard, `github.event_name` condition, a skippable `needs:`) is common
    # enough that this was a live hole, not a theoretical one.
    tested = sorted({r["n"] for r in runs
                     if TEST_RUN_RE.search(r["n"] or "") and r.get("c") == "success"})
    if tested:
        return "green", f"all {n_counted} passed at {sha[:8]}, incl. {tested[:3]}"

    # Distinct verdict, because the remedy is distinct. "nothing tested the code" would send
    # someone to wire a suite that already exists; the fix here is to stop the existing job from
    # skipping on the commit that gets tagged.
    inert = sorted({f'{r["n"]}={r.get("c")}' for r in runs
                    if TEST_RUN_RE.search(r["n"] or "") and r.get("c") != "success"})
    if inert:
        return "testskipped", (f"all {n_counted} check-runs at {sha[:8]} are non-failing, but the "
                               f"only test-shaped run(s) did not RUN: {inert[:4]}. A skipped or "
                               f"neutral job is not evidence. Make that job unconditional on the "
                               f"ref that gets tagged -- do NOT wire new tests, and do NOT widen "
                               f"TEST_RUN_RE; the suite exists and its name was recognised.")

    # THE NAME IS NOT THE EVIDENCE. A check-run is named after its workflow JOB, and a job that
    # runs tests need not say so in its name: krateo-platformops/portal runs nine suites under
    # names like `composition-architecture` (three test-*.py scripts) and `builder-crs`. Judging
    # by name alone produced a FALSE `notested` on portal 1.8.85 and blocked a roll on a regex.
    #
    # So before reporting notested, resolve each GREEN check-run to its job in the workflow files
    # AT THE PINNED COMMIT and look at what that job actually runs. This can only convert a false
    # notested into green; it cannot excuse a failure, because failures are judged above and never
    # reach here. And it is anchored to jobs that ACTUALLY RAN AND PASSED — a test job defined in
    # the workflow but skipped or failed is not evidence.
    ran = {(r["n"] or "").split(" /")[0].strip() for r in runs}
    invoked = _test_invocations(slug, sha, ran)
    if invoked:
        return "green", (f"all {n_counted} passed at {sha[:8]}; no check-run NAME says test, but "
                         f"{len(invoked)} green job(s) invoke one: " +
                         ", ".join(f"{j} -> {s}" for j, s in sorted(invoked)) +
                         ". LIMIT: this names the jobs that ran green on the COMMIT; in a monorepo "
                         "some may exercise a different chart than the pinned one, so green means "
                         "this commit was tested, not that this chart was")
    # Distinguish "unrecognised" from "absent" by looking at the tree, not at names.
    has_tests, examined, sample = _repo_has_test_paths(slug, sha, chart)
    if has_tests is False:
        return "notests", (f"all {n_counted} check-runs passed at {sha[:8]}; repo has NO test suite "
                           f"— {examined} paths examined at that commit, none test-shaped. Nothing "
                           f"to run, so green is honest here (chart-only repo).")
    # A FOURTH CASE, and the message matters as much as the verdict. The tests may have RUN, green,
    # on a DIFFERENT commit whose tree is byte-identical — which is the same code. This is the
    # normal shape when a repo runs its test job on `pull_request` only: the squash commit pushed to
    # main (the one that gets tagged) never acquires a test check-run, while the PR head it was
    # squashed from has one. Hit live on krateo-platformops/authn 0.29.0: tagged 71cc990 and PR #51
    # head 143d86d share tree 39c059b3, and `checks / test` passed on the head.
    #
    # Reporting that as "they exist and did not run" is FALSE and actively harmful: it sends someone
    # to wire tests that already exist and already passed on this exact code. So resolve the
    # commit's PR, compare TREES (not messages, not dates), and if a test check-run passed on an
    # identical tree, say so and give the real remedy — run the checks job on push to main so the
    # tagged commit carries its own evidence.
    #
    # It still REFUSES. The tag is what gets pinned, and a tag with no test evidence of its own is a
    # genuine release-process gap; the component owner who hit this agreed and fixed the process
    # rather than ask for the gate to be loosened. But it refuses for the true reason.
    tt = _tested_on_identical_tree(slug, sha)
    if tt:
        other, tree, names = tt
        return "tree-tested", (
            f"the TAGGED COMMIT {sha[:8]} carries no test check-run ({len(runs)} green, none a "
            f"test) — BUT THE CODE IS TESTED: {other[:8]} has the byte-identical tree "
            f"{tree[:8]} and {names} "
            f"passed there. So the tests exist AND ran — on the PR head, not on the squash commit "
            f"that got tagged. The gap is the release process, not the suite: run the test job on "
            f"push to main (or on the tag) so the tagged commit carries its own test check-run. Do "
            f"NOT widen TEST_RUN_RE for this and do NOT wire new tests — both already exist.")

    unreadable = "" if has_tests is True else " (could not read the repo tree to check for a suite)"
    return "notested", (f"all {n_counted} check-runs passed at {sha[:8]} but NONE tests code — "
                        f"neither by name nor by what any green job runs "
                        f"(saw: {sorted({r['n'].split(' /')[0] for r in runs})[:6]})"
                        f"{unreadable}. The repo DOES contain test-shaped paths"
                        f"{' e.g. ' + ', '.join(sample) if sample else ''}, and no commit with an "
                        f"identical tree has a passing test check-run either, so they did not run.")


def _tested_on_identical_tree(slug, sha):
    """(other_sha, tree_sha, names) if a test check-run passed on a commit with the SAME tree.

    Trees are compared, not commit messages or timestamps: an identical tree IS identical code,
    which is the only thing that makes the other commit's test result transferable. Anything that
    cannot be established is returned as None rather than guessed.
    """
    def api(path):
        out, rc, _err = sh("gh", "api", path, "-H", "Accept: application/vnd.github+json")
        if rc != 0:
            return None
        try:
            return json.loads(out)
        except Exception:
            return None

    def tree_of(c):
        d = api(f"repos/{slug}/commits/{c}")
        return ((d or {}).get("commit") or {}).get("tree", {}).get("sha")

    tree = tree_of(sha)
    if not tree:
        return None
    prs = api(f"repos/{slug}/commits/{sha}/pulls")
    for pr in prs if isinstance(prs, list) else []:
        head = (pr.get("head") or {}).get("sha")
        if not head or head == sha or tree_of(head) != tree:
            continue
        cr = ((api(f"repos/{slug}/commits/{head}/check-runs?per_page=100") or {})
              .get("check_runs") or [])
        green = sorted({c.get("name") for c in cr
                        if c.get("conclusion") == "success"
                        and TEST_RUN_RE.search(c.get("name") or "")})
        if green:
            return head, tree, green[:3]
    return None


# A THIRD CASE, distinct from both green and notested: the repo HAS NO TEST SUITE AT ALL.
#
# `notested` conflates two very different things — "tests exist and this guard did not recognise
# them" and "there is nothing to test". The guard's own remedy text offered only the first
# ("wire tests, or widen TEST_RUN_RE"), which is unactionable for a chart-only blueprint repo that
# ships YAML and has no code. Hit live on krateo-blueprints/github-provider-kog 0.6.0: 158 paths,
# zero test-shaped, workflows limited to lint / preflight-refs / release-* / security.
#
# THE ABSENCE MUST BE PROVEN, NOT INFERRED. This reads the git tree AT THE PINNED COMMIT and looks
# for test-shaped paths. A failure to match a NAME is not evidence of absence — that is the same
# error as reading an empty list as a real zero. So a repo is exempt only when the tree itself
# contains nothing testable, and the detail line says how many paths were examined so a reader can
# see the instrument looked.
TEST_PATH_RE = re.compile(r"(_test\.(go|py|ts|js)$|(^|/)tests?/|\.spec\.(ts|js)$|(^|/)test_[^/]+\.py$)")


def _repo_has_test_paths(slug, sha, chart=None):
    """(has_tests, examined, sample). Reads the tree at `sha`; (None, 0, []) if unreadable.

    SCOPED TO THE CHART'S OWN SUBTREE IN A MONOREPO. The proven-absence exemption asks "is there
    anything here to test?" and a per-REPO answer is the wrong granularity for a repo that ships
    many charts: one sibling's tests deny the exemption to a chart that has nothing testable.
    Measured on krateo-platformops/observability at 7d444aad -- 8 charts, 153 paths:
        krateo-audit-worm          test-shaped 1
        krateo-slo-rollup          test-shaped 5
        krateo-observability       test-shaped 0
        otel-collector-daemonset   test-shaped 0
        otel-collector-deployment  test-shaped 0
        krateo-sse-proxy           test-shaped 0   (+2 more at 0)
    Whole-repo total 7, so the exemption was DENIED TO ALL EIGHT -- including the six with nothing
    of their own -- because two siblings have tests. Scoping to `charts/<chart>/` when that prefix
    exists in the tree fixes it; absent the prefix it falls back to the whole repo, which is the
    pre-existing behaviour for a single-chart repo and is correct there."""
    out, rc, _err = sh("gh", "api", f"repos/{slug}/git/trees/{sha}?recursive=1",
                 "--jq", "[.tree[].path]")
    if rc != 0:
        return None, 0, []
    try:
        paths = json.loads(out or "[]")
    except json.JSONDecodeError:
        return None, 0, []
    scope = None
    if chart:
        prefix = f"charts/{chart}/"
        if any(p.startswith(prefix) for p in paths):
            scope = prefix
    if scope:
        paths = [p for p in paths if p.startswith(scope)]
    hits = [p for p in paths if TEST_PATH_RE.search(p)]
    return (len(hits) > 0), len(paths), hits[:3]


MAKE_RE = re.compile(r"\bmake\s+(?:-[\w-]+\s+)*([\w.-]+(?:\s+[\w.-]+)*)")


# STRICTER than TEST_CMD_RE, and used ONLY by the Makefile resolution below: a reached recipe line
# must run an actual TEST RUNNER. `go vet` is static analysis -- it executes no test code -- so a
# repo whose only green job is `make lint` must NOT read as tested. TEST_CMD_RE keeps `go vet`
# because it predates this change and is also consulted by the direct-command arm; widening the
# Makefile arm to inherit that would have been a NEW false positive introduced by a bug fix, which
# is how the guard got into trouble in the first place. Raised by provider-runtime on #600.
# The pre-existing `go vet` acceptance in the DIRECT arm is left alone deliberately and flagged in
# the PR rather than changed silently here: tightening it could newly fail pins that already
# passed, which is a behaviour change and not this fix.
TEST_RUNNER_RE = re.compile(
    r"(^|[\s/])test[-_][\w.-]+\.(py|sh|js|ts)"
    r"|(^|[\s/])[\w.-]+[-_]test\.(py|sh|js|ts)"
    r"|\bgo\s+test\b|\bpytest\b|\bnpm\s+(run\s+)?test\b|\byarn\s+test\b"
    r"|\bvitest\b|\bjest\b|\bhelm\s+unittest\b|\bgotestsum\b|\bginkgo\b",
    re.I)

# Recursive make inside a recipe: `$(MAKE) test`, `${MAKE} test`, `make test`. Followed like a
# prerequisite -- not following it would be a fresh blind spot of exactly the shape this PR fixes.
RECURSIVE_MAKE_RE = re.compile(r"(?:\$[({]MAKE[)}]|\bmake)\s+(?:-[\w-]+\s+)*([\w.-]+)")

# An `include`d makefile is a part of the recipe graph this parser cannot see. It must produce
# "cannot resolve", NOT "no tests" -- the whole lesson of the false negative this PR fixes is that
# an instrument's blindness must not be reported as a finding about the world.
INCLUDE_RE = re.compile(r"^[-\s]*include\s+\S", re.M)
UNRESOLVABLE = object()


def _resolve_make_targets(makefile_text, targets):
    """PURE half of the Makefile resolution: does `make <targets>` reach a test command?

    Split from the fetch so it is testable with no network -- the fetching wrapper below is a
    thin shim, and every rule in here is exercised by fixtures in
    .github/scripts/check-pin-ci-fixtures.py.

    Minimal Makefile model: `target: prereqs ## help` plus tab-indented recipe lines. Resolves
    the named targets transitively through their prerequisites, cycle-safe, and matches
    TEST_CMD_RE against the recipe lines actually REACHED.

    Returns the matched command string, or None.
    """
    if INCLUDE_RE.search(makefile_text):
        return UNRESOLVABLE
    rules, cur = {}, None
    for line in makefile_text.splitlines():
        if line.startswith("\t") and cur:
            rules[cur][1].append(line.strip())
            continue
        m = re.match(r"^([A-Za-z0-9_.\-/%]+)\s*:(?!=)\s*(.*)$", line)
        if m:
            cur = m.group(1)
            deps = m.group(2).split("##")[0].split()
            rules.setdefault(cur, ([], []))
            rules[cur] = (rules[cur][0] + deps, rules[cur][1])
    seen, queue = set(), list(targets)
    while queue:
        t = queue.pop()
        if t in seen or t not in rules:
            continue
        seen.add(t)
        deps, recipe = rules[t]
        for r in recipe:
            m = TEST_RUNNER_RE.search(r)
            if m:
                return m.group(0).strip()
            rec = RECURSIVE_MAKE_RE.search(r)
            if rec:
                queue.append(rec.group(1))
        queue.extend(deps)
    return None


def _make_targets_test(repo, sha, targets):
    """Does `make <target>` reach a test command, resolving the Makefile at `sha`?

    WHY THIS EXISTS. A step that runs `make check` matches no TEST_CMD_RE pattern, and correctly
    so -- the target name says nothing about what runs. But declining to resolve it produced a
    FALSE verdict: this guard reported incident-controller 0.5.1 as "CI is green but NOTHING
    TESTED THE CODE" when .github/workflows/check.yaml runs `make check`, whose chain is
    `check: build lint test check-generate lint-charts` and whose `test:` recipe is
    `go test -race -cover ./...`. The job log at 8bfc229a shows the race-enabled suite running
    with coverage on three packages. alert-provider 0.2.54 is the same shape at 033e9476.

    The pin was blocked on the guard's blindness, and I reported that blindness to the user as a
    finding about the repo -- "6 _test.go files and ZERO go test references across five
    workflows". The grep was true of the literal strings I searched (`go test`, `gotestsum`,
    `ginkgo`, `make test`) and false as the claim I drew from it, because the repo spells it
    `make check`. A fifth spelling I never looked for.

    STRICTNESS IS PRESERVED. This widens what the guard can SEE, not what it will ACCEPT:
      make build -> `build:` reaches no test command        -> still not tested
      make lint  -> `lint: go vet ./...`                    -> NOT tested (vet runs no tests)
      make check -> reaches `go test -race -cover ./...`    -> tested
    A green job that genuinely runs no tests still fails: the match is on reached recipe text.

    No Makefile is not a failure -- the caller falls back to the direct-command match.
    """
    raw, rc, _err = sh("gh", "api", f"/repos/{repo}/contents/Makefile?ref={sha}", "--jq", ".content")
    if rc != 0 or not raw:
        return None
    try:
        text = base64.b64decode(raw).decode("utf-8", "replace")
    except ValueError:
        return None
    return _resolve_make_targets(text, targets)


# Invocations that constitute "this job tested the code". Deliberately about the COMMAND, not the
# job's name: a script called test-*.py, a test runner, or a language's test subcommand.
TEST_CMD_RE = re.compile(
    r"(^|[\s/])test[-_][\w.-]+\.(py|sh|js|ts)"      # scripts/test-foo.py
    r"|(^|[\s/])[\w.-]+[-_]test\.(py|sh|js|ts)"      # foo_test.py
    r"|\bgo\s+test\b|\bpytest\b|\bnpm\s+(run\s+)?test\b|\byarn\s+test\b"
    r"|\bvitest\b|\bjest\b|\bhelm\s+unittest\b|\bgo\s+vet\b"
    # A script that lives under a `test/` or `tests/` DIRECTORY and is EXECUTED: the directory is the
    # convention, the filename is free (`tests/e2e-kind.sh`, `tests/slo-dashboard-kind.py`).
    # Legitimate evidence because the repo itself declares that directory as its test suite, and
    # anchored to an invocation, not a path mention: the script must be the operand of an
    # interpreter (`bash`, `python3 -I`, `node`, ...) or sit in command position (line start or
    # after `;` `&` `|`). So `echo tests/x.py`, `cat tests/fixtures/data.json`, `cp -r tests/ /tmp`
    # and `ls tests/` stay unmatched. Third instance of one class (see core-provider, portal
    # 1.8.85 above and in ci_at): extend the recognition, never add a waiver.
    r"|(^|[;&|]\s*|\b(bash|sh|zsh|python3?|node|tsx|ts-node|deno)\s+(-[\w-]+\s+)*)"
    r"(\./)?([\w.-]+/)*tests?/[\w.-]+\.(py|sh|js|ts)\b",
    re.I | re.M)


_MATRIX_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _jobs_that_ran(doc, ran_names):
    """[(label, job_key, job)] for the workflow jobs whose check-run is among ran_names.

    A check-run carries the job's display name, falling back to its key. THIRD distinct blindness
    of this resolver (after the filename-only regex and name-vs-key): GitHub APPENDS the matrix
    values to a matrix job's check-run name, `clickstack-upgrade (0516cd2e, 2.35.0)`, so a matrix
    job's check-run never equals its job key and the job -- the one that actually exercised the
    pinned chart -- was silently dropped while sibling jobs were listed. Match BOTH the raw name
    and the suffix-stripped one. Never replace the raw with the stripped: a display name may
    legitimately end in parentheses (`name: "build (linux)"`), and the stripped form only ever
    ADDS a candidate, so it can turn a miss into a hit but never a correct hit into a wrong one.
    """
    names = set(ran_names)
    names |= {_MATRIX_SUFFIX_RE.sub("", n) for n in ran_names}
    out = []
    for job_key, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        label = str(job.get("name") or job_key)
        if label in names or job_key in names:
            out.append((label, job_key, job))
    return out


def _test_invocations(repo, sha, ran_names):
    """{(job, script)} for workflow jobs that BOTH ran green and invoke something test-shaped.

    Reads the workflow files at the pinned commit, so it describes the tree that was released
    rather than whatever main says today.
    """
    # sh() returns (stdout, returncode) — not a string. Unpacking it is the whole reason the
    # first version of this fallback silently found nothing: json.loads got a tuple, raised, and
    # a blanket `except` turned the breakage into "no tests here". A fallback that cannot
    # distinguish its own failure from a negative result is worse than no fallback, so the
    # excepts below are narrow and anything unexpected is REPORTED rather than swallowed.
    body, rc, _err = sh("gh", "api", f"/repos/{repo}/contents/.github/workflows?ref={sha}")
    if rc != 0:
        print(f"  note: could not list {repo}'s workflows at {sha[:8]} (gh rc={rc}); "
              f"falling back to the name check alone")
        return set()
    try:
        listing = json.loads(body)
    except json.JSONDecodeError as e:
        print(f"  note: {repo}'s workflow listing at {sha[:8]} was not JSON ({e}); "
              f"falling back to the name check alone")
        return set()
    out = set()
    for entry in listing if isinstance(listing, list) else []:
        name = entry.get("name", "")
        if not name.endswith((".yml", ".yaml")):
            continue
        raw, rc, _err = sh("gh", "api", f"/repos/{repo}/contents/.github/workflows/{name}?ref={sha}",
                     "--jq", ".content")
        if rc != 0 or not raw:
            print(f"  note: could not read {repo}:.github/workflows/{name} at {sha[:8]}")
            continue
        try:
            text = base64.b64decode(raw).decode("utf-8", "replace")
            doc = yaml.safe_load(text) or {}
        except (ValueError, yaml.YAMLError) as e:
            print(f"  note: {name} at {sha[:8]} did not parse ({type(e).__name__}); skipping it")
            continue
        for label, job_key, job in _jobs_that_ran(doc, ran_names):
            for step in (job.get("steps") or []):
                run = step.get("run") if isinstance(step, dict) else None
                if not isinstance(run, str):
                    continue
                m = TEST_CMD_RE.search(run)
                if m:
                    out.add((label, m.group(0).strip()))
                    break
                # `make <target>` matches nothing above, and must not: the target name says
                # nothing about what runs. Resolve it through the Makefile at this commit.
                mk = MAKE_RE.search(run)
                if mk:
                    cmd = _make_targets_test(repo, sha, mk.group(1).split())
                    if cmd is UNRESOLVABLE:
                        # Say what we could not see. Reporting this as "no tests" is the exact
                        # error this PR exists to fix.
                        print(f"  note: {repo}'s Makefile at {sha[:8]} uses `include`, which this "
                              f"parser does not follow — cannot resolve `make {mk.group(1)}`; "
                              f"not claiming tested on its behalf")
                    elif cmd:
                        out.add((label, f"make {mk.group(1)} -> {cmd}"))
                        break
    return out


def main():
    base = os.environ.get("BASE_REF", "origin/main")
    oci = os.environ.get("OCI_REPO", "oci://ghcr.io/krateo-platformops/charts")

    try:
        res = changed_pins(base)
    except BaseUnreadable as e:
        print(f"::error::pin-ci REFUSES: cannot read its input, so it cannot judge it. {e}")
        print("pin-ci: REFUSED — base unreadable; this is NOT a pass and NOT 'no pin changed'")
        return 1
    # BEFORE the "no pin changed" early return: a PR that only edits the waiver file changes no
    # pin, and a malformed file must not slip through as "nothing to check".
    WAIVERS, waiver_errors = load_waivers()
    USED = set()
    if waiver_errors:
        for e in waiver_errors:
            print(f"::error::pin-ci: malformed waiver file {os.path.relpath(WAIVERS_PATH)}: {e}")
        print("pin-ci: REFUSED — a waiver file that cannot be read as written must not be "
              "silently ignored")
        return 1
    pins = res["pins"]
    denom = f"{len(pins)} changed of {res['compared']} pin entries compared against {base} @ {res['base_sha']}"
    if not pins:
        print(f"pin-ci: no pin version changed in this PR — nothing to check ({denom})")
        return 0
    print(f"pin-ci: {denom}")

    failures = []
    for pin in pins:
        name, chart, version = pin["name"], pin["chart"], pin["version"]
        oci_repo = pin["repo"] if (pin["repo"] or "").startswith("oci://") else oci
        meta = chart_metadata(oci_repo, chart, version)
        if meta is None:
            failures.append(f"{name} {version}: chart {oci_repo}/{chart} is NOT PULLABLE — "
                            f"cannot verify anything about it")
            continue
        app = str(meta.get("appVersion") or "").strip()
        sources = [s for s in (meta.get("sources") or []) if s]
        if not app:
            # A CRD-only chart (frontend-crd, snowplow-crd, core-provider-crds) ships no
            # image, so there is no component commit to check. NOT a failure -- treating it
            # as one would block every CRD pin bump and the guard would be turned off.
            print(f"  {name} {pin['previous']} -> {version}  n/a (chart declares no appVersion: "
                  f"no image, so no component CI to check)")
            continue

        checked = []
        # ORDER MATTERS, AND GETTING IT WRONG IS A SILENT FALSE PASS. I implemented the stamp
        # FIRST and it introduced exactly that, caught by the regression test below:
        #   otel-collector-deployment 0.3.13 declares appVersion 1.0.5, whose commit in
        #   krateo-platformops/otel-collector has 12 green check-runs and NOTHING testing the code
        #   while three _test.go files sit in the tree. That refusal was correct and valuable.
        #   With the stamp first, the gate resolved to the CHART's repo instead
        #   (observability@61347d84, 4 paths, no tests -> honest-green exemption) and PASSED it.
        # The stamp answers "was the chart's repo verified". Inference answers "was the APP's own
        # repo verified". For a chart wrapping Krateo's OWN image the second is the claim that
        # matters, and substituting the first is the same error as aiming the gate at an upstream
        # project's CI: a different claim wearing the same green tick.
        #
        # So: INFERENCE FIRST, because when it resolves it is pointing at the app's own repo.
        # The stamp is the FALLBACK, used only when appVersion names somebody else's app and no
        # Krateo tag can match -- which is precisely the wrapper-chart case it exists for.
        # CHART VERSION BEATS appVersion WHEN BOTH NAME A TAG IN THE SAME REPO.
        #
        # Found live 2026-11-07, on this gate's FIRST successful run against a private
        # krateo-agentiko chart -- the credential had never worked before, so this path had never
        # actually executed against one:
        #
        #   repo-mcp-server   chart 0.1.6, appVersion 0.1.0
        #   krateo-agentiko/repo-mcp-server tags:  0.1.6 -> 499565be ...  0.1.0 -> 832ace4f
        #
        # appVersion->tag resolved to 832ace4f: "Extract repo-mcp-server from
        # krateo-agentiko/autopilot", 2026-08-31. A REAL commit, and the wrong one. The gate then
        # called the pin red on ['index', 'lint', 'security / filesystem'] -- while at the commit
        # that actually cut chart 0.1.6 only ['index'] fails and the other two PASS.
        #
        # That is worse than failing to resolve. It is a confident verdict from invalid evidence:
        # anyone fixing `lint` and `security / filesystem` would have fixed nothing, and anyone
        # dismissing the gate as over-strict would ALSO have been wrong, because the pin is red on
        # a check the gate never named.
        #
        # THE RULE: a repo that tags 0.1.6 and publishes chart 0.1.6 has a direct correspondence --
        # that tag IS the release which cut the chart. appVersion is a weaker link: it may lag (as
        # here) or name a different artifact entirely (the wrapper case documented above).
        #
        # This does NOT re-introduce the stamp-first regression. The stamp aims at the CHART's repo
        # instead of the APP's, which substitutes a different claim; this still resolves inside the
        # `sources` repos and still asserts the app repo's own CI. It only picks the better tag
        # within them, and the detail line names which route was used either way.
        # TODO(installer): ADD AN EXPLICIT PER-PIN `ciRepo:` KEY AND PREFER IT OVER THIS LOOP.
        #
        # THE DEFECT. This loop trusts `sources` to list only repos the chart was BUILT FROM, and
        # resolves a tag inside each of them. But `sources` is free-form chart metadata: authors
        # legitimately list a dependency, an upstream project or an API spec there. When such a repo
        # happens to carry a tag whose name equals this chart's version, `chartVersion->tag` matches
        # inside a repo that never produced this chart, and the gate then asserts THAT repo's CI.
        # Nothing distinguishes the two cases: both produce a real repo, a real tag and a real
        # commit, so the verdict is confident and the evidence is unrelated to the pin.
        #
        # HOW IT SURFACED, 2026-11-11. keycloak-config-kog 0.5.1 listed
        #     https://github.com/krateo-platformops/oasgen-provider
        # in its chart `sources` -- correctly, as the provider its CRs are generated by. But
        # oasgen-provider carries an ancient tag `0.5.1` pointing at commit 8db3473d, from long
        # before it reached its current 0.56.0. So `chartVersion->tag 0.5.1` resolved into
        # oasgen-provider at 8db3473d and the gate demanded CI for a keycloak chart from a commit in
        # a different repo, a different project and a different era. It refused the pin -- correctly
        # by accident, for a reason that was false.
        #
        # This is the SAME CLASS as the repo-mcp-server collision documented immediately above, and
        # the fix there (prefer chartVersion over appVersion) does not reach it: both routes are
        # inferences about WHICH REPO, and the repo is the part that was wrong. Choosing a better
        # tag inside the wrong repo cannot help.
        #
        # THE DESIGN. Same shape as the `upstream:` flag, and for the same reason -- EXPLICIT, PER
        # PIN, NEVER INFERRED:
        #
        #     - name: keycloak-config-kog
        #       chart: keycloak-config-kog
        #       version: 0.5.2
        #       ciRepo: krateo-blueprints/krateo-keycloak-operator-kog   # <- the authority
        #
        # When `ciRepo` is set it is the ONLY repo whose CI is asserted, and `sources` is not
        # consulted for resolution at all. When it is absent, behaviour is exactly today's, so this
        # is additive and no existing pin changes verdict. Resolution inside `ciRepo` keeps the
        # existing precedence (chartVersion->tag, then appVersion->tag unless `upstream`).
        #
        # WHY NOT the alternatives, so they are not re-proposed:
        #   - "drop the offending source from the chart" -- pushes an installer gate's problem into
        #     a component's published metadata, and deletes information that was correct. We asked
        #     keycloak-config-kog to do this for 0.5.2 and it was right THERE (oasgen-provider was
        #     not a build input), but it is not a general answer: a chart may genuinely be built
        #     from a repo that also has a colliding tag.
        #   - "require the tag to point at a commit that contains the chart path" -- a tree probe per
        #     candidate repo, more API calls, and still only a heuristic.
        #   - "take the first source only" -- silently positional, and wrong the moment someone
        #     reorders a list that has no defined order.
        #
        # UNTIL THIS LANDS, the failure mode to recognise: a pin refused with a `[chartVersion->tag]`
        # route naming a repo that has nothing to do with the component. Check the resolved slug in
        # the detail line before believing the verdict -- the route is printed precisely so this is
        # visible, which is the only reason the keycloak case was caught rather than worked around.
        # `ciRepo`, WHEN SET, IS THE ONLY REPO WHOSE CI IS ASSERTED, and `sources` is not
        # consulted for resolution at all. Resolution INSIDE it keeps the existing precedence
        # (chartVersion->tag, then appVersion->tag unless `upstream`), so a pin that names its
        # own repo behaves exactly as a correctly-inferred one would.
        #
        # WHY THIS AND NOT STAMP-FIRST, which was tried and closed as #1101 on 2026-11-21:
        # making org.opencontainers.image.source the primary resolver looks tidier and is
        # WRONG, because it answers a different question. The stamp names the CHART's repo;
        # the inference targets the APP's repo. For a chart wrapping Krateo's own image the
        # second is the claim that matters. Measured on 2026-11-06:
        # otel-collector-deployment 0.3.13's app commit had 12 green check-runs and NOTHING
        # testing the code with three _test.go files in the tree -- a correct refusal -- and
        # stamp-first resolved to the chart's repo (observability@61347d84, honest-green
        # exemption) and PASSED it. check-pin-ci-fixtures.py asserts the stamp stays behind
        # `if not checked:` for exactly that reason, and this change does not disturb it.
        #
        # ZENDESK-KOG IS WHY THIS LANDED. Its `sources` legitimately list oasgen-provider --
        # the provider its CRs are generated by -- and oasgen-provider carries an ancient
        # `0.3.1` tag with no check-runs. EVERY source is consulted and ANY unresolvable one
        # refuses the pin, so when its owner added the correct repo as the FIRST source at
        # 0.3.1 the gate STILL refused: the right repo resolved green, the wrong one still
        # resolved norun. Adding a source cannot outvote another source. Only naming the
        # authority can.
        resolve_in = [pin["ciRepo"]] if pin["ciRepo"] else [repo_slug(s) for s in sources]
        for slug in resolve_in:
            if not slug:
                continue
            route, sha = None, None
            cv_tag, cv_sha, cv_prefixed = resolve_chart_tag(slug, chart, version)
            how = "ciRepo" if pin["ciRepo"] else "sources"
            if cv_sha:
                # PART 2: the tag resolved, but does that commit carry THIS chart at THIS version?
                # A wrong resolution is refused here, loudly, instead of being judged as the release.
                a_ok, a_detail = verify_chart_commit(slug, cv_sha, chart, version, cv_prefixed)
                if not a_ok:
                    failures.append(
                        f"{name} {version}: {slug} tag `{cv_tag}` -> {cv_sha[:8]} REFUSED — that "
                        f"commit does not carry chart `{chart}` at {version}: {a_detail}. The gate "
                        f"would be judging a commit that is not this release. Not a pass.")
                    continue
                route, sha = f"chartVersion->tag {cv_tag} via {how}; chart asserted: {a_detail}", cv_sha
            elif not pin["upstream"]:
                av_sha = tag_sha(slug, app)
                if av_sha:
                    route, sha = f"appVersion->tag {app} via {how}", av_sha
            if not sha:
                continue
            verdict, detail = ci_at(slug, sha, chart)
            checked.append((slug, verdict, f"[{route}] {detail}", sha))

        if not checked:
            st_slug, st_sha = stamped_provenance(meta)
            if st_slug and st_sha:
                verdict, detail = ci_at(st_slug, st_sha, chart)
                checked.append((st_slug, verdict,
                                f"[stamped {st_sha[:8]} -- appVersion {app} matched no Krateo tag, "
                                f"so this is the CHART's own commit, not the app's] {detail}",
                                st_sha))

        if not checked and pin["upstream"]:
            # DECLARED THIRD-PARTY APP (`upstream: true` on the pin). The gate's claim is "the
            # component's own CI was green at its tagged commit", and for a chart whose app
            # belongs to another project there is no such claim to make: asserting upstream's CI
            # is the route this file already records as PROPOSED AND REJECTED a few hundred lines
            # above, because a green tick from someone else's pipeline is a different claim wearing
            # the same colour.
            #
            # So this does NOT verify anything -- it says so, by name, instead of passing quietly.
            # What still protects the pin: check-pins asserts the chart RESOLVES in the registry,
            # and any chartVersion->tag route in a Krateo `sources` repo is still asserted above
            # (keycloak-operator 0.2.3 is exactly that case: its krateo-blueprints chart commit is
            # checked, only the upstream keycloak/keycloak-k8s-resources appVersion route is not).
            #
            # WHY THE FLAG IS EXPLICIT AND NEVER INFERRED: an inferred exemption is precisely how a
            # Krateo component would drift into "unverified" without anyone choosing it -- the
            # failure mode this gate exists to prevent. Marking a Krateo-owned component `upstream`
            # is a lie that must be made by hand, in a reviewed diff, in the pins file.
            print(f"  {name} {pin['previous']} -> {version}  app {app}  external "
                  f"(declared upstream: the app belongs to another project, so no Krateo CI is "
                  f"asserted for it; the chart still had to resolve in the registry)")
            continue

        if not checked:
            # WHY it did not resolve matters: "no such tag" is the pin's problem, "cannot read
            # the repo" is this gate's. Reporting the first when it is the second sends the reader
            # hunting for a tag that exists.
            slugs = [repo_slug(s) for s in sources if repo_slug(s)]
            unreadable = [s for s in slugs if not repo_readable(s)]
            if unreadable and len(unreadable) == len(slugs):
                failures.append(
                    f"{name} {version}: UNVERIFIABLE — this token cannot read "
                    f"{', '.join(unreadable)}, so appVersion {app} could not be resolved to a "
                    f"commit. The tag may well exist. In CI the repo-scoped GITHUB_TOKEN cannot "
                    f"read a PRIVATE repo in another org, and 26 of this chart's pins are "
                    f"cross-org — so a local run of this script is NOT equivalent to the CI run. "
                    f"FIX: install the krateo-pin-ci GitHub App on the owning org — the workflow "
                    f"already mints a token PER ORG and uses it when present, and the "
                    f"'credential used per source org' lines above name the org that has none. "
                    f"DO NOT reach for a fine-grained PAT: this org's picker offers no Checks "
                    f"permission at all (verified across the whole contiguous A-C range), so a PAT "
                    f"resolves the tag and then 403s on /check-runs. Adding Actions:Read does not "
                    f"help either — Actions covers workflows, runs and artifacts, not the Checks "
                    f"API. That was measured, and an afternoon was spent on it. "
                    f"Do NOT 'fix' it by removing the source or the appVersion. Still a failure: "
                    f"unverifiable is not a pass.")
            else:
                failures.append(
                    f"{name} {version}: UNRESOLVED — appVersion {app} matches no tag in any of "
                    f"{slugs or 'sources: (none declared)'}"
                    f"{' (readable: ' + ', '.join(s for s in slugs if s not in unreadable) + ')' if unreadable else ''}. "
                    f"Not a pass: an unresolvable pin is where an untested commit hides.")
            continue

        for slug, verdict, detail, ci_sha in checked:
            # ONE line per pin per source. The `notests` arm used to print a second line, which
            # read as the check disagreeing with itself — the same defect verify-roll.sh had when
            # it emitted `ok` and `FAIL` for one object.
            shown = "n/a" if verdict == "notests" else verdict
            print(f"  {name} {pin['previous']} -> {version}  app {app}  {slug}: {shown} ({detail})")
            if verdict == "red":
                failures.append(f"{name} {version}: {slug} CI was RED at the tagged commit — {detail}")
            elif verdict == "running":
                print(f"    note: {slug} CI still in progress — not failing, but the pin is "
                      f"unverified until it completes")
            elif verdict == "norun":
                failures.append(f"{name} {version}: {slug} has NO CI run for the tagged commit — "
                                f"{detail}. Nothing tested this code; that is not the same as it passing.")
            elif verdict == "notested":
                failures.append(
                    f"{name} {version}: {slug} CI is green but NOTHING TESTED THE CODE — {detail}. "
                    f"Either wire tests in that repo, or widen TEST_RUN_RE if its suite is simply "
                    f"named something this guard does not recognise. Passing here would report "
                    f"'CI was green' for a commit nothing tested.")
            elif verdict == "tree-tested":
                # Distinct from notested ON PURPOSE. The remedy is the opposite: do not touch the
                # suite or this regex, fix the release process. Saying "nothing tested the code"
                # here would be false and would send someone to wire tests that already pass.
                failures.append(f"{name} {version}: {slug} — {detail}")
            elif verdict == "testskipped":
                failures.append(f"{name} {version}: {slug} — {detail}")
            elif verdict == "dispatch-red":
                waived, matched = waiver_decision(verdict, WAIVERS, name, ci_sha,
                                                  DISPATCH_FAILS.get((slug, ci_sha), []))
                if waived:
                    # Never silent: a judgement was applied and the log says by whom.
                    for w in matched:
                        USED.add((w["component"], w["sha"], w["check"], w["run"]))
                        print(f"    {describe_waiver(w)}")
                    continue
                failures.append(
                    f"{name} {version}: {slug} — {detail} Resolve it by adding a declared waiver "
                    f"to .github/pin-ci-waivers.yaml (component, full sha, run id, the exact check "
                    f"name, a reason and who confirmed it) -- it must match the failing check AND "
                    f"run, and it can never waive a failed push/pull_request run. Do not delete "
                    f"the run and do not relax this gate.")
            elif verdict != "green" and verdict != "notests":
                # FAIL CLOSED ON A VERDICT THIS DISPATCH DOES NOT KNOW. Until this arm existed the
                # chain ended at `tree-tested` with no `else`, so a verdict added to ci_at() and not
                # wired here printed its line and PASSED the pin. That is the same failure this
                # whole file exists to end: a gate that reports something it never checked. If you
                # add a verdict to ci_at(), you will land here until you give it an arm.
                failures.append(f"{name} {version}: {slug} — unhandled CI verdict "
                                f"{verdict!r} ({detail}). This is a gate bug: ci_at() returned a "
                                f"verdict the dispatch in main() does not handle. Failing closed "
                                f"rather than passing a pin on an unread verdict.")

    # WHICH TOKEN ANSWERED FOR WHICH OWNER. Printed on success AND failure, because the whole reason
    # this gate was silently useless for 26 of 68 pins is that it never said which credential it had
    # used. "UNVERIFIABLE" has to name the org whose App installation is missing, or the next person
    # debugs token scopes for an afternoon -- which is exactly what it cost me.
    if TOKEN_USE:
        print("pin-ci: credential used per source org:")
        for owner in sorted(TOKEN_USE):
            print(f"  {owner}: {TOKEN_USE[owner]}")
        if BLIND_OWNERS:
            print(f"::warning::pin-ci: could not read a repo in {', '.join(sorted(BLIND_OWNERS))} and "
                  f"has no per-org App token for it, so those pins are UNVERIFIABLE. Either install "
                  f"the krateo-pin-ci GitHub App on that org — the workflow already mints a token per "
                  f"org and uses it when present — or make the source repo public, which is what "
                  f"krateo-blueprints/github-provider-kog did. Do NOT reach for a fine-grained PAT: "
                  f"this org's picker has no Checks permission at all, so a PAT resolves the tag and "
                  f"then 403s on /check-runs.")

    for w in unused_waivers(WAIVERS, USED):
        print(f"::warning::pin-ci: waiver for {w['component']} @ {w['sha'][:8]} (check "
              f"{w['check']!r}, run {w['run']}) was not used by this run -- its pin is not among "
              f"the pins this PR changes, or the failure it covers is gone. If that component no "
              f"longer pins this commit, delete the entry so the file does not collect dead waivers.")

    if failures:
        print("::error::pin-ci: a bumped pin points at a commit whose own repo CI is not green "
              "(installer: frontend 1.8.12 was pinned and rolled over a red main):")
        for f in failures:
            print(f"  {f}")
        return 1
    waived_note = (f", {len(USED)} dispatch failure(s) passed on a DECLARED WAIVER (printed above)"
                   if USED else "")
    print(f"pin-ci: OK — {len(pins)} changed pin(s), every resolved source repo green at its tagged commit{waived_note}")
    return 0


def self_test():
    """Offline proof that ci_at() tells its verdicts apart. No network, no credentials.

    ci_at() reaches GitHub only through sh(); the cases below replace sh() with a stub that serves
    synthetic check-runs / workflow-runs JSON, and subprocess.run is made to raise, so an
    unstubbed call fails loudly instead of quietly reaching the network. The point is the
    CONFUSIONS that are dangerous: `norun` (nothing ran -- reads like "nothing was wrong") must
    never be a pass, `red` (the commit's own CI failed) must never be waivable, and only
    `dispatch-red` converts under a waiver."""
    global sh
    bad = 0
    total = 0

    def check(ok, label, why=""):
        nonlocal bad, total
        total += 1
        bad += 0 if ok else 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "  <-- " + why))

    SLUG, SHA = "example-org/example-repo", "a" * 40

    def run(n, c, s="completed", rid="1"):
        return {"n": n, "c": c, "s": s,
                "u": f"https://example.invalid/{SLUG}/actions/runs/{rid}/job/9"}

    def ci(runs, events=None, check_rc=0, check_out=None, chart=None):
        """ci_at() against synthetic API answers. `events` is {run_id: event}."""
        global sh
        def fake_sh(*args, check=False):
            url = args[2] if len(args) > 2 else ""
            if args[:2] != ("gh", "api"):
                raise AssertionError("self-test reached for a non-gh-api command: %r" % (args,))
            if "/check-runs" in url:
                if check_rc != 0:
                    return "", check_rc, "HTTP 403: synthetic refusal"
                return (check_out if check_out is not None else json.dumps(runs)), 0, ""
            if "/actions/runs" in url:
                return json.dumps([{"i": k, "e": v} for k, v in (events or {}).items()]), 0, ""
            raise AssertionError("self-test reached an unstubbed endpoint: %r" % url)
        DISPATCH_FAILS.clear()
        IGNORED_FAILS.clear()
        sh = fake_sh
        return ci_at(SLUG, SHA, chart)

    real_run = subprocess.run

    def _no_subprocess(*a, **k):
        raise AssertionError("self-test attempted a subprocess call: %r" % (a,))
    subprocess.run = _no_subprocess
    real_sh = sh
    try:
        print("verdicts:")
        v, _ = ci([run("test", "success", rid="1")], {"1": "push"})
        check(v == "green", "a successful test-shaped push run is green", "got %r" % v)

        # norun, in all three forms the code produces. None may be a pass.
        v, _ = ci([], check_out="[]")
        check(v == "norun", "no check-run at the sha is `norun`", "got %r" % v)
        check(v not in ("green", "running"), "`norun` is distinguishable from a pass and from pending",
              "got %r" % v)
        v, d = ci([], check_rc=1)
        check(v == "norun" and "403" in d, "an unreadable check-runs API is `norun` and quotes why",
              "got %r / %r" % (v, d))
        v, _ = ci([], check_out="not json")
        check(v == "norun", "unparseable check-runs is `norun`, not a pass", "got %r" % v)

        v, _ = ci([run("test", "failure", rid="1")], {"1": "push"})
        check(v == "red", "a failed push run is `red`", "got %r" % v)
        v, _ = ci([run("test", "failure", rid="1")], {"1": "pull_request"})
        check(v == "red", "a failed pull_request run is `red`", "got %r" % v)
        v, _ = ci([run("test", "failure", rid="1")], {})
        check(v == "red", "failures with an UNREADABLE events map are `red`, never excused", "got %r" % v)

        v, _ = ci([run("lint", "success", rid="1"), run("exercise", "failure", rid="2")],
                  {"1": "push", "2": "workflow_dispatch"})
        check(v == "dispatch-red", "a failed manual dispatch beside green push runs is `dispatch-red`",
              "got %r" % v)
        recorded = list(DISPATCH_FAILS.get((SLUG, SHA), []))
        check(recorded == [{"n": "exercise", "run": "2", "ev": "workflow_dispatch"}],
              "dispatch-red records the structured failure for the waiver matcher", "got %r" % recorded)

        v, _ = ci([run("test", "failure", rid="1"), run("exercise", "failure", rid="2")],
                  {"1": "push", "2": "workflow_dispatch"})
        check(v == "red", "a failed push run beside a failed dispatch is `red`, not `dispatch-red`",
              "got %r" % v)
        check(not DISPATCH_FAILS.get((SLUG, SHA)), "`red` records no dispatch failure to waive")

        v, _ = ci([run("test", "success", rid="1"), run("build", None, s="in_progress", rid="1")],
                  {"1": "push"})
        check(v == "running", "an unfinished check-run is `running`", "got %r" % v)
        v, _ = ci([run("test", None, s="queued", rid="1")], {"1": "push"})
        check(v == "running", "a queued check-run is `running` (the code's pending state)",
              "got %r" % v)

        v, _ = ci([run("test", "skipped", rid="1")], {"1": "push"})
        check(v == "testskipped", "a skipped test job is not a pass", "got %r" % v)

        # The rule the fixtures encode: a waiver converts dispatch-red and NOTHING else.
        print("waivers:")
        w = {"component": "comp", "sha": SHA, "run": "2", "check": "exercise",
             "reason": "r", "confirmed_by": "c"}
        fails = [{"n": "exercise", "run": "2", "ev": "workflow_dispatch"}]
        ok, hit = waiver_decision("dispatch-red", [w], "comp", SHA, fails)
        check(ok and hit == [w], "a matching waiver converts `dispatch-red`", "got %r" % ((ok, hit),))
        for other in ("red", "norun", "running", "green", "notested", "testskipped"):
            ok, hit = waiver_decision(other, [w], "comp", SHA, fails)
            check(not ok and hit == [], "a matching waiver does NOT convert `%s`" % other,
                  "waived %r" % other)
        v, _ = ci([run("exercise", "failure", rid="2")], {"2": "push"})
        ok, _h = waiver_decision(v, [w], "comp", SHA, DISPATCH_FAILS.get((SLUG, SHA)))
        check(v == "red" and not ok, "end to end: a waiver naming the failing check cannot waive a "
              "failed push run", "verdict %r waived %r" % (v, ok))
        v, _ = ci([run("exercise", "failure", rid="2")], {"2": "workflow_dispatch"})
        ok, _h = waiver_decision(v, [w], "comp", SHA, DISPATCH_FAILS.get((SLUG, SHA)))
        check(v == "dispatch-red" and ok, "end to end: the same waiver does waive the failed dispatch",
              "verdict %r waived %r" % (v, ok))
    finally:
        subprocess.run = real_run
        sh = real_sh
        DISPATCH_FAILS.clear()
        IGNORED_FAILS.clear()

    print("self-test: %d case(s), %d failure(s)" % (total, bad))
    return 1 if bad else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-pin-ci.py", allow_abbrev=False,
                                 description='pin CI-provenance gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _args = _parse_args(sys.argv[1:])
    sys.exit(self_test() if _args.self_test else main())
