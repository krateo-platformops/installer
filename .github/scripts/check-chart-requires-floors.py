#!/usr/bin/env python3
"""Enforce each pinned chart's `krateo.io/requires-<component>` version floors.

WHY THIS EXISTS, AND IT IS A MEASURED FAILURE RATHER THAN A HYPOTHETICAL.

krateo-keycloak-realm 0.5.3 raises `krateo.io/requires-keycloak-config-kog` to `>= 0.9.2`, because
0.9.2 is the release whose KeycloakRealm CRD declares `ssoSessionIdleTimeoutRememberMe` and
`ssoSessionMaxLifespanRememberMe`. keycloak-provider-kog MEASURED what happens when the pair is
split -- realm 0.5.3 against 0.9.1's CRD, on a disposable GKE cluster:

    the stored CR KEEPS `rememberMe: true` and LOSES both timeouts, and stays Ready

That is a silent prune. The CRD does not declare the fields, so the apiserver drops them and reports
success; `kubectl` prints the object as accepted. Nothing in the composition's conditions says a
value went missing, because from the apiserver's point of view nothing did.

SO THE ANNOTATION WAS THE ONLY CONTROL, AND NOTHING READ IT. `check-same-version-line` keeps the
members of ONE line in step; this is a floor BETWEEN TWO DIFFERENT LINES, and no gate read it. "Pin
the pair or neither" was a sentence in a chat message -- which is exactly the thing
retracted-versions.yaml's own header warns about: prose is not a control, because nothing evaluates
it and the only thing between a cluster and a bad combination is a human remembering at pin time.

BUT A FLOOR IS NOT ALWAYS A PRUNE, AND UNTIL 2026-12-01 THIS GATE SAID IT WAS. Every violated
floor printed "THIS IS THE SILENT-PRUNE SHAPE" and the keycloak measurement above as if it were
what the floor MEANT. That is true of a CRD-SCHEMA floor and false of the others. Three floors read
off the published charts on 2026-12-01, none of which prunes anything:

    core-provider  2.13.155  requires-portal               >= 1.8.251
        a UX/feature dependency -- nothing is dropped, a page renders differently.
    portal         1.8.258   requires-snowplow             >= 1.12.87
        jq's `sha256` builtin lands in 1.12.87. BELOW it the RESTAction fails LOUDLY with
        "unable to compile jq query" -- the exact opposite of a silent prune.
    dashboard-page 1.8.247   requires-krateo-observability >= 0.1.57

So the refusal sent whoever read it hunting for a silently dropped CR field when the real failure
was a jq compile error, or a changed page. A CORRECT REFUSAL THAT NAMES THE WRONG FAILURE MODE
COSTS MORE THAN ONE WITH NO EXPLANATION, because an explanation is acted on and a blank is asked
about. The refusal logic was never wrong; only its story was.

THE PUBLISHER MAY NOW SAY WHICH. Beside any floor, a chart may declare the consequence:

    krateo.io/requires-portal: ">= 1.8.251"
    krateo.io/requires-portal-reason: "renders CreateOutcomeUnanswerable's action text"

and the `-reason` text is printed VERBATIM in place of the generic explanation. It is OPTIONAL and
NO PUBLISHED CHART CARRIES ONE YET -- core-provider ships the first -- so absence is the normal
case, and the fallback text names the three observed kinds above without asserting any of them.
Where this gate does not know, it now says it does not know.

A `-reason` KEY IS NOT A FLOOR, and classifying it is not cosmetic. ANNOT_RE matches
`krateo.io/requires-portal-reason` as a floor on a component named `portal-reason`, so the first
chart to publish one would have reddened this gate with "`portal-reason` IS NOT PINNED" -- a
refusal of a correct chart, from the gate that asked for the annotation. See split_requires() for
the three-way classification and why an orphan `-reason` is still a refusal.

DISTINCT FROM check-hard-dep-requires-gate.py. That one is about `requiresApiGroups` -- whether a
chart that CREATES objects in an API group declares the group it needs served. Its unit is an API
group precisely because a component-keyed requirement suppressed working compositions on
krateo-demo. This gate's unit is a COMPONENT VERSION, which is a different question: not "can the
kind be rendered" but "does the pinned peer declare the fields this chart writes".

FAILS CLOSED ON ANYTHING IT CANNOT EVALUATE. An unparseable constraint, an annotation naming a
component that is not pinned, or a chart whose annotations cannot be read are all REFUSALS, not
passes. A floor gate that cannot read a floor has not checked it, and reporting that as green is
how the measured prune above reaches a cluster with CI green.

SCOPED TO THE DELTA by default, because reading annotations means pulling charts. `--all` sweeps
every pin, which is what to run when adding a component or auditing. The delta follows the
dependency edges in BOTH directions, because bumping (or LOWERING) component A can violate a floor
declared by an UNCHANGED chart B that requires A:

  forward : floors declared BY each changed chart, against the pins as the PR leaves them;
  reverse : floors declared ABOUT a changed component by any OTHER pinned chart, evaluated against
            the changed component's new version. Printed with a "[reverse]" tag.

The reverse half exists because a PR that lowers a dependency while changing no dependent used to
print "nothing to check" -- core-provider was lowered 2.13.136 -> 2.13.130 exactly that way to cut a
tag. It is a DELTA, not a standing sweep, on purpose: it only evaluates edges that touch a component
this PR changed, so it cannot go red on a violation nobody in the PR touched.

AND THE REVERSE HALF HAD NEVER EXECUTED IN CI, WHILE THIS FILE PRINTED A SENTENCE SAYING IT DID.
Measured on 2026-12-01 over four consecutive pull_request runs. Two independent causes, either of
which was enough on its own:

  1. THE BASE REF NEVER ARRIVED. The workflow passed the PR's base sha as `GITHUB_BASE_REF`, which
     is a name the ACTIONS RUNNER OWNS. The step's own `env:` group in the log shows a 40-char sha;
     twelve lines later the same step printed `could not read ... at main`. The runner's automatic
     value -- the base BRANCH NAME -- won, and `git show main:<path>` cannot resolve in a PR
     checkout, where actions/checkout creates the merge ref and no local `main`. So every PR run
     took the "base unreadable" fallback. The variable is now BASE_REF, which the runner does not
     own, and which four sibling gates already use for exactly this.
  2. THE FALLBACK EMPTIED THE ARM. On that path scope became every pin while sweep_all stayed
     False, so evaluate_delta() ran with changed == the whole universe and `others` -- the set it
     reads reverse floors from -- was pins minus pins, i.e. EMPTY. It then printed the delta
     sentence promising a [reverse] half that had nothing to iterate.

NOTHING ESCAPED, AND THAT IS WHY IT SURVIVED. A full forward sweep SUBSUMES the reverse direction:
a floor B declares about A is B's own forward edge, so reading every chart evaluates every edge in
both directions and the fallback refused everything the arm would have. The damage was not a missed
violation; it was a gate that asserted its own coverage in prose, a 96-chart serial pull on every
pull request, and an arm whose only exercise was its self-tests. THE FIX FOR THAT CLASS OF BUG IS
NOT A COMMENT: every path now PRINTS A CENSUS of what it read and how many edges it evaluated, so
"the reverse half ran" is a number in the log instead of a sentence in this docstring. On every CI
run between this arm being added and 2026-12-01 that census would have read

    reverse: 0 of 0 other chart(s) read, 0 floor edge(s) on <96 components> evaluated

which no one had to interpret. Measured on the real 96-component universe, the fixed delta path
prints `reverse: 95 of 95 other chart(s) read, 7 floor edge(s) on krateo-observability evaluated`
for a one-pin PR, and runs in 17s against the fallback's 115s.
"""
import io
import json
import os
import re
import subprocess
import sys

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "hack"))
import versions  # noqa: E402  -- the repo's one version comparator

PINS = "chart/files/component-pins.yaml"
CHART = "chart/Chart.yaml"
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
ANNOT_RE = re.compile(r"^krateo\.io/requires-(?P<comp>[a-z0-9][a-z0-9-]*)$")
# A term is an operator and a version, or a bare version (treated as ==). Anything else is a refusal.
TERM_RE = re.compile(r"^(?P<op>>=|<=|==|!=|>|<)?\s*(?P<ver>\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$")
# `krateo.io/requires-<comp>-reason` carries the publisher's reason for the floor on <comp>. It is
# matched by ANNOT_RE as well, so it has to be told apart from a floor -- split_requires() does it.
REASON_SUFFIX = "-reason"


def sh(*argv, timeout=300):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.stdout, p.returncode, p.stderr
    except subprocess.TimeoutExpired:
        return "", 124, "timeout"


def cmp_version(a, b):
    """-1 | 0 | 1. ONE comparator for the repo: hack/versions.py (semver 11 precedence).

    Raises ValueError (versions.BadVersion is one) on a version it cannot order. The local
    parse_version/cmp_version this replaces compared the pre-release as one opaque string, so
    `1.0.0-rc.9` read as NEWER than `1.0.0-rc.10`."""
    return versions.compare(a, b)


def satisfies(version, constraint):
    """True/False, or raise ValueError if the constraint cannot be evaluated.

    Raising rather than returning False is deliberate: an unevaluable constraint must become a
    REFUSAL with its text quoted, never a silent failure that reads as a violated floor."""
    terms = [t.strip() for t in constraint.split(",") if t.strip()]
    if not terms:
        raise ValueError("empty constraint")
    for t in terms:
        m = TERM_RE.match(t)
        if not m:
            raise ValueError("unparseable constraint term %r" % t)
        op = m.group("op") or "=="
        want = m.group("ver")
        c = cmp_version(version, want)
        ok = {">=": c >= 0, ">": c > 0, "<=": c <= 0, "<": c < 0,
              "==": c == 0, "!=": c != 0}[op]
        if not ok:
            return False
    return True


def split_requires(annots, known=()):
    """Classify a chart's `krateo.io/requires-*` annotations.

    -> (floors, reasons, ambiguous, n_keys)
        floors    {component: constraint}  what this gate EVALUATES -- the behaviour is unchanged
        reasons   {component: text}        the publisher's consequence; EMPTY TEXT COUNTS AS ABSENT
        ambiguous [(base, comp)]           keys this refuses to classify at all
        n_keys    int                      every requires-* key seen, for the "no annotation" line

    THE RULE, AND ITS TWO FAIL-CLOSED EDGES. A `-reason` key is a reason ONLY when its base floor is
    declared on the SAME chart.

      - an ORPHAN `-reason` (no `krateo.io/requires-portal` beside it) stays a FLOOR and keeps the
        refusal it already got. Reading it as a reason would make a publisher's typo vanish: the
        chart would then declare nothing, and a chart that declares nothing is exactly the inert
        declaration this gate exists to catch. The refusal gains a sentence saying which key is
        missing; it does not become a pass.
      - a `-reason` whose own name is ALSO a component in `known` is a REFUSAL rather than a
        choice. `krateo.io/requires-portal-reason: ">= 2.0.0"` on a chart that also declares
        `krateo.io/requires-portal` is readable both ways, and the two readings differ in the worst
        possible direction: as a reason it SILENTLY DROPS a real floor. No component is named
        `*-reason` today, so this edge has never fired -- it is here so that the day one is, the
        gate stops instead of guessing.

    `known` is the component universe. Passing nothing makes every `-reason` beside its floor a
    reason, which is the right default for a caller that has no universe to consult."""
    keyed = {}
    for key, raw in annots.items():
        m = ANNOT_RE.match(key)
        if m:
            keyed[m.group("comp")] = str(raw)
    floors, reasons, ambiguous = {}, {}, []
    for comp in sorted(keyed):
        base = comp[:-len(REASON_SUFFIX)] if comp.endswith(REASON_SUFFIX) else ""
        if base and base in keyed:
            if comp in known:
                ambiguous.append((base, comp))
                continue
            text = keyed[comp].strip()
            if text:
                reasons[base] = text
            continue
        floors[comp] = keyed[comp].strip()
    return floors, reasons, ambiguous, len(keyed)


# WHAT A VIOLATED FLOOR MEANS WHEN THE PUBLISHER DID NOT SAY. This text deliberately ASSERTS NO
# MECHANISM. It used to assert one -- the keycloak prune -- for every floor of every kind, which was
# right for one floor and wrong for the three measured in the module docstring. The measurement is
# kept because it is real and useful; it is attributed as ONE OF THREE OBSERVED KINDS, not as the
# meaning of the word "requires".
UNKNOWN_CONSEQUENCE = (
    "The publisher declared no reason for this floor (krateo.io/requires-%s-reason), so WHAT A "
    "VIOLATION DOES IS NOT KNOWN TO THIS GATE. Floors of this kind have been measured to mean "
    "three different things, which need three different fixes: a SILENTLY PRUNED CR field "
    "(krateo-keycloak-realm 0.5.3 against keycloak-config-kog 0.9.1 -- the stored CR kept "
    "`rememberMe: true`, lost both timeouts and stayed Ready); a LOUD runtime failure (portal "
    "1.8.258 requires snowplow >= 1.12.87 because jq's `sha256` builtin lands there, and below it "
    "the RESTAction fails with \"unable to compile jq query\"); or a feature that merely RENDERS "
    "DIFFERENTLY (core-provider 2.13.155 requires portal >= 1.8.251). Do not go looking for a "
    "dropped field until you know which of the three this is. Pin the pair or neither."
)


def consequence(dep, reason):
    """The explanation half of a violated-floor refusal: the publisher's words, or an honest gap."""
    if reason:
        return ("The publisher declares what this floor protects: %s. Pin the pair or neither."
                % reason)
    return UNKNOWN_CONSEQUENCE % dep


def orphan_reason_hint(comp):
    """The extra sentence an orphan `-reason` refusal carries. "" for any other component name."""
    if not comp.endswith(REASON_SUFFIX):
        return ""
    return (" If this was meant as the reason text for krateo.io/requires-%s, THAT FLOOR "
            "ANNOTATION IS MISSING from this chart: a -reason key is read as a reason only when "
            "the floor it explains is declared beside it, and on its own it is a floor like any "
            "other." % comp[:-len(REASON_SUFFIX)])


def ambiguous_text(chart, chart_ver, base, comp):
    """A `-reason` key whose name is also a real component: refuse, do not choose."""
    return ("%s %s declares both krateo.io/requires-%s and krateo.io/requires-%s, and %r is ITSELF "
            "a component in this chart's universe. This gate will not guess which the second key "
            "is: read as a floor on %r it asserts a version range, read as the reason for the "
            "first it SILENTLY DROPS that floor, and a dropped floor is the inert declaration this "
            "gate exists to prevent. Rename the component or the annotation."
            % (chart, chart_ver, base, comp, comp, comp))


# ---------------------------------------------------------------------------------------------
# BOUNDED FLOOR CORRECTIONS. A published chart can DECLARE the wrong floor, and a published chart
# cannot be edited. This table corrects a declared floor for an exact, closed range of chart
# versions, and nothing outside it.
#
# github-provider-kog 0.17.0 .. 0.21.0 declare `krateo.io/requires-oasgen-provider: '>= 0.76.0,
# != 0.77.0'` but REALLY require oasgen-provider >= 1.5.0. Measured by the chart's owner with strict
# server-side admission of the chart's 32 RestDefinitions:
#
#     oasgen-provider 0.98.0 -> 30/32      1.4.0 -> 30/32      1.5.0 -> 32/32
#
# kog-collaborator and kog-userrepository are refused on `unknown field
# verbsDescription[2].identifierComparison`, a field that arrived in chart 0.17.0. BELOW THE REAL
# FLOOR THE CEL RULE IS SILENTLY DROPPED AND `caseFold` IS LOST: a non-strict install does not error.
#
#   - 0.21.1 declares `>= 1.5.0` correctly, so the range deliberately EXCLUDES it.
#   - 0.16.2 predates the field and is correct as declared, so the range starts at 0.17.0.
#   - THE UPPER BOUND IS LOAD-BEARING. An open-ended `>= 0.17.0` would MASK a future version whose
#     real floor is higher than 1.5.0 -- the same mistake in the opposite direction. Bounded, the
#     entry retires itself by construction when those five versions stop being pullable.
#   - The owner chose a known-issue note on the old tags rather than a retraction. THIS IS A FLOOR
#     CORRECTION AND MUST NOT BE ADDED TO ANY RETRACTED-VERSIONS LIST: a retraction refuses the pin
#     outright, while the real constraint is conditional on the oasgen-provider version.
#
# The correction is ADDED to the chart's own annotation (comma-joined, so a stricter declared floor
# still binds), never substituted for it, and an unparseable annotation still fails closed.
# (chart, dependency) -> (lowest corrected version, highest corrected version, added term, reason)
FLOOR_CORRECTIONS = {
    ("github-provider-kog", "oasgen-provider"): (
        "0.17.0", "0.21.0", ">= 1.5.0",
        "the chart's RestDefinitions use verbsDescription[].identifierComparison, which oasgen-"
        "provider < 1.5.0 does not declare; strict admission refuses 2 of 32 and a non-strict "
        "install silently drops the CEL rule and caseFold. The chart's own annotation understates "
        "the floor (corrected by this gate, range 0.17.0-0.21.0 only)"),
    # alert-provider closes recovered incidents (config.recoveredAfter, 0.2.107 and later) and the incident
    # history is written by incident-provider, which needs 0.22.0 or later for it. The chart carries no
    # annotation for it; remove this entry once it carries krateo.io/requires-incident-provider ">= 0.22.0".
    ("alert-provider", "incident-provider"): (
        "0.2.107", "0.2.999", ">= 0.22.0",
        "alert-provider 0.2.107 and later closes recovered incidents and reads the closing back; "
        "incident-provider below 0.22.0 has no closedReason.writers, so the history of an incident "
        "alert-provider closes is wrong; alert-provider then switches closing off for every alert"),
}


def correct_floors(name, version, floors, reasons):
    """(floors, reasons) with any FLOOR_CORRECTIONS entry for chart `name` at `version` applied.

    Inputs are not mutated. Both range ends are inclusive. A version that cannot be parsed is left
    uncorrected here; satisfies() is where an unparseable constraint is refused."""
    floors, reasons = dict(floors), dict(reasons)
    for (chart, dep), (lo, hi, term, why) in FLOOR_CORRECTIONS.items():
        if chart != name:
            continue
        try:
            inside = cmp_version(version, lo) >= 0 and cmp_version(version, hi) <= 0
        except ValueError:
            continue
        if not inside:
            continue
        floors[dep] = "%s, %s" % (floors[dep], term) if floors.get(dep) else term
        reasons.setdefault(dep, why)
    return floors, reasons


def chart_ref(pin):
    repo = (pin.get("repo") or DEFAULT_REPO).rstrip("/")
    return "%s/%s" % (repo, pin.get("chart") or pin["name"])


def chart_annotations(pin):
    """{annotation: value} from the pinned chart, or None if it could not be read."""
    out, rc, err = sh("helm", "show", "chart", chart_ref(pin), "--version", pin["version"])
    if rc != 0:
        return None, (err or "").strip().replace("\n", " ")[:200]
    try:
        meta = yaml.safe_load(out) or {}
    except yaml.YAMLError as e:
        return None, "unparseable Chart.yaml: %s" % e
    return (meta.get("annotations") or {}), None


def load_pins(path=PINS):
    d = yaml.safe_load(io.open(path, encoding="utf-8"))
    return {c["name"]: c for c in d["components"]}


def load_chart_deps(path=CHART):
    """Umbrella Chart.yaml dependencies, shaped like pins so the rest of this gate cannot tell.

    WHY THIS IS HERE. core-provider and core-provider-crds are BOOTSTRAP SUBCHARTS: they live in
    chart/Chart.yaml's `dependencies`, not in component-pins.yaml, because the umbrella must install
    them before any composition exists. Until 2026-11-21 this gate loaded only the pins, so:

      - a floor DECLARED BY core-provider's chart was never read -- the chart was never pulled;
      - a floor declared ABOUT `core-provider` by any pinned chart was a REFUSAL, because the
        component "is not pinned";
      - and a core-provider version change triggered no scan at all.

    So `krateo.io/requires-portal: ">= 1.8.133"` on core-provider's chart would have been EXACTLY
    the failure this gate exists to prevent: a declaration that looks machine-checked and is inert.
    core-provider asked whether it would be read before adding it, which is the only reason this was
    found rather than shipped.

    check-same-version-line had the identical blindness and fixed it on 2026-11-14; its comment says
    so in as many words. Two gates, one cause -- the pins file is not the whole universe.
    """
    doc = yaml.safe_load(io.open(path, encoding="utf-8")) or {}
    out = {}
    for d in (doc.get("dependencies") or []):
        name = d.get("name")
        if not name or not d.get("version"):
            continue
        out[name] = {"name": name, "version": str(d["version"]),
                     "chart": d.get("chart") or name,
                     "repo": d.get("repository") or DEFAULT_REPO,
                     "_from": CHART}
    return out


def load_universe(pins_path=PINS, chart_path=CHART):
    """Every component this gate can read or name: pins PLUS Chart.yaml dependencies.

    A name in both is a REFUSAL rather than a silent precedence choice: the two files would disagree
    about which version is installed, and picking one would make this gate assert a floor against a
    version that is not deployed."""
    pins = load_pins(pins_path)
    deps = load_chart_deps(chart_path)
    clash = sorted(set(pins) & set(deps))
    if clash:
        raise ValueError(
            "%s and %s both declare %s. This gate will not choose between them: the two files would "
            "disagree about the installed version, and a floor asserted against the wrong one is "
            "worse than no floor." % (PINS, CHART, ", ".join(clash)))
    univ = dict(pins)
    univ.update(deps)
    return univ


def changed_pins(pins, base):
    """Names whose version differs from `base`'s, across BOTH files, or None if either is unreadable.

    Reads component-pins.yaml AND chart/Chart.yaml, because a core-provider bump lives only in the
    second one and must trigger a scan exactly as a pin bump does."""
    out, rc, _ = sh("git", "show", "%s:%s" % (base, PINS))
    if rc != 0:
        return None
    try:
        old = {c["name"]: c["version"] for c in (yaml.safe_load(out) or {}).get("components", [])}
    except yaml.YAMLError:
        return None

    cout, crc, _ = sh("git", "show", "%s:%s" % (base, CHART))
    if crc != 0:
        return None
    try:
        cdoc = yaml.safe_load(cout) or {}
    except yaml.YAMLError:
        return None
    for d in (cdoc.get("dependencies") or []):
        if d.get("name") and d.get("version"):
            old[d["name"]] = str(d["version"])

    return {n for n, c in pins.items() if old.get(n) != str(c["version"])}


def evaluate(pins, scope, fetch=chart_annotations):
    """(lines, failures). `scope` is the set of component names whose charts to read.

    Checks BOTH directions for a changed component: floors it declares, and floors declared about
    it by any other pinned chart. The second direction is the one a naive changed-only scan misses
    -- bumping A can violate a floor that unchanged B declares about A."""
    lines, failures = [], []
    n_read, n_edges = 0, 0
    # which charts must be READ: the ones in scope, plus any chart that might declare a floor about
    # a component in scope. We cannot know who declares what without reading, so for the reverse
    # direction the caller passes the full set via --all. Document the limit rather than hide it.
    for name in sorted(scope):
        pin = pins.get(name)
        if pin is None:
            failures.append("%s: in scope but not pinned -- the scan is built from the pins file, "
                            "so this is a bug in the gate, not in the chart" % name)
            continue
        annots, err = fetch(pin)
        if annots is None:
            failures.append(
                "%s %s: COULD NOT READ the chart's annotations (%s). Not a pass: a floor gate that "
                "cannot read a floor has not checked it." % (name, pin["version"], err))
            continue
        n_read += 1
        floors, reasons, ambiguous, found = split_requires(annots, known=set(pins))
        floors, reasons = correct_floors(name, pin["version"], floors, reasons)
        for base, comp in ambiguous:
            failures.append(ambiguous_text(name, pin["version"], base, comp))
        for dep in sorted(floors):
            constraint = floors[dep]
            key = "krateo.io/requires-%s" % dep
            dep_pin = pins.get(dep)
            if dep_pin is None:
                failures.append(
                    "%s %s declares %s %r, and %r IS NOT PINNED in this chart. Either the "
                    "annotation names a component by a name this chart does not use, or a required "
                    "peer is missing. Both are refusals: an unpinned peer cannot satisfy a floor.%s"
                    % (name, pin["version"], key, constraint, dep, orphan_reason_hint(dep)))
                continue
            try:
                ok = satisfies(dep_pin["version"], constraint)
            except ValueError as e:
                failures.append(
                    "%s %s declares %s %r which this gate CANNOT EVALUATE (%s). Refusing rather "
                    "than guessing -- quote the constraint to whoever owns the chart."
                    % (name, pin["version"], key, constraint, e))
                continue
            n_edges += 1
            lines.append("  %-26s %-8s requires %-26s %-18s pinned %-8s %s"
                         % (name, pin["version"], dep, constraint, dep_pin["version"],
                            "ok" if ok else "VIOLATED"))
            if not ok:
                # The reason belongs to the FAILURE only. A satisfied floor prints nothing extra:
                # the publisher's sentence explains a refusal, and on a pass there is nothing to
                # explain -- printing it anyway would put consequence text next to the word "ok".
                failures.append(
                    "%s %s requires %s %s but %s is pinned at %s. %s"
                    % (name, pin["version"], dep, constraint, dep, dep_pin["version"],
                       consequence(dep, reasons.get(dep))))
        if not found:
            lines.append("  %-26s %-8s %s(no krateo.io/requires-* annotation)"
                         % (name, pin["version"], "[Chart.yaml dep] " if pin.get("_from") else ""))
    # THE CENSUS, and it is the control this gate was missing. Its reverse twin in evaluate_delta()
    # would have printed `0 of 0 other chart(s) read` on every CI run since the reverse arm was
    # added, which is the measurement no prose claim can fake. A gate that describes its own
    # coverage in a sentence cannot be checked; one that counts it can.
    lines.append("  forward: %d of %d chart(s) read, %d floor edge(s) evaluated"
                 % (n_read, len(scope), n_edges))
    return lines, failures


def evaluate_delta(pins, changed, fetch=chart_annotations):
    """(lines, failures) for the delta: forward floors of changed charts + reverse floors on them.

    `pins` is the universe AS THE PR LEAVES IT, so a PR that both adds a floor and changes a pin is
    evaluated against its own final state. The reverse set is built by reading every other pinned
    chart's annotations through the same `fetch` the forward direction uses. Fail closed: an
    unreadable chart, or an unparseable constraint that names a changed component, is a refusal.
    An unchanged chart's annotation naming some UNPINNED component is not an edge to anything this
    PR changed, so it is not evaluated here (--all covers it; refusing would redden on state the PR
    did not touch)."""
    lines, failures = evaluate(pins, changed, fetch=fetch)
    others = sorted(set(pins) - set(changed))
    n_read, n_edges = 0, 0
    # one `helm show chart` per other pin is network-bound and was ~2 minutes serial: read in parallel
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        fetched = dict(zip(others, ex.map(lambda n: fetch(pins[n]), others)))
    for name in others:
        pin = pins[name]
        annots, err = fetched[name]
        if annots is None:
            failures.append(
                "%s %s: COULD NOT READ the chart's annotations (%s) while looking for floors on the "
                "changed component(s) %s. Not a skip: an unreadable chart might declare the very "
                "floor this PR violates." % (name, pin["version"], err, ", ".join(sorted(changed))))
            continue
        n_read += 1
        floors, reasons, ambiguous, _n = split_requires(annots, known=set(pins))
        floors, reasons = correct_floors(name, pin["version"], floors, reasons)
        for base, comp in ambiguous:
            # Only when it touches a changed component. The delta must not redden on an ambiguity in
            # a chart this PR did not move -- that is --all's job, as with the unpinned-peer case.
            if base in changed or comp in changed:
                failures.append("[reverse] " + ambiguous_text(name, pin["version"], base, comp))
        for dep in sorted(floors):
            if dep not in changed:
                continue
            constraint = floors[dep]
            key = "krateo.io/requires-%s" % dep
            dep_pin = pins[dep]
            try:
                ok = satisfies(dep_pin["version"], constraint)
            except ValueError as e:
                failures.append(
                    "[reverse] %s %s declares %s %r which this gate CANNOT EVALUATE (%s). Refusing "
                    "rather than guessing." % (name, pin["version"], key, constraint, e))
                continue
            n_edges += 1
            lines.append("  [reverse] %-26s %-8s requires %-26s %-18s pinned %-8s %s"
                         % (name, pin["version"], dep, constraint, dep_pin["version"],
                            "ok" if ok else "VIOLATED"))
            if not ok:
                failures.append(
                    "[reverse] %s %s requires %s %s but this PR leaves %s at %s, and %s's own pin "
                    "did NOT change. A dependent's floor is re-evaluated whenever its dependency "
                    "moves, in either direction. %s"
                    % (name, pin["version"], dep, constraint, dep, dep_pin["version"], name,
                       consequence(dep, reasons.get(dep))))
    # THE MISSING INSTRUMENT. `0 other chart(s)` means this half did not look at anything -- which
    # is what every CI run of this gate did, unseen, because the only statement about the reverse
    # half was a sentence that printed whether or not it ran. An empty `others` is REPORTED, not
    # inferred from the absence of [reverse] lines: absence is also what a clean run looks like.
    lines.append("  reverse: %d of %d other chart(s) read, %d floor edge(s) on %s evaluated%s"
                 % (n_read, len(others), n_edges, ", ".join(sorted(changed)) or "(nothing)",
                    "" if others else
                    " -- NOTHING TO READ: every component is in the changed set, so this is a full"
                    " sweep wearing a delta's name and the caller should have said --all"))
    return lines, failures


# ---------------------------------------------------------------------------------------------
# Self-tests. No registry, no git: `fetch` is injected. Every rule asserted in BOTH directions,
# because a gate that refuses a legitimate pin is worse than no gate -- that lesson is written into
# check-hard-dep-requires-gate.py's header after two drafts did exactly that.
SELF_TESTS = [
    ("a satisfied floor is accepted",
     {"a": {"name": "a", "version": "1.0.0"}, "b": {"name": "b", "version": "2.0.0"}},
     {"a": {"krateo.io/requires-b": ">= 2.0.0"}}, {"a"}, False),
    ("THE MEASURED BUG: a violated floor is REFUSED",
     {"realm": {"name": "realm", "version": "0.5.3"}, "kog": {"name": "kog", "version": "0.9.1"}},
     {"realm": {"krateo.io/requires-kog": ">= 0.9.2"}}, {"realm"}, True),
    ("equal-to-the-floor satisfies >=",
     {"realm": {"name": "realm", "version": "0.5.3"}, "kog": {"name": "kog", "version": "0.9.2"}},
     {"realm": {"krateo.io/requires-kog": ">= 0.9.2"}}, {"realm"}, False),
    ("a multi-term constraint: both terms must hold",
     {"a": {"name": "a", "version": "1.0.0"}, "b": {"name": "b", "version": "0.66.0"}},
     {"a": {"krateo.io/requires-b": ">= 0.62.0, != 0.66.0"}}, {"a"}, True),
    ("the same multi-term constraint PASSES on a version it allows",
     {"a": {"name": "a", "version": "1.0.0"}, "b": {"name": "b", "version": "0.67.0"}},
     {"a": {"krateo.io/requires-b": ">= 0.62.0, != 0.66.0"}}, {"a"}, False),
    ("an UNPARSEABLE constraint is REFUSED, not assumed satisfied",
     {"a": {"name": "a", "version": "1.0.0"}, "b": {"name": "b", "version": "2.0.0"}},
     {"a": {"krateo.io/requires-b": "latest-ish"}}, {"a"}, True),
    ("an annotation naming an UNPINNED component is REFUSED",
     {"a": {"name": "a", "version": "1.0.0"}},
     {"a": {"krateo.io/requires-nosuch": ">= 1.0.0"}}, {"a"}, True),
    ("a chart whose annotations CANNOT BE READ is REFUSED, not skipped",
     {"a": {"name": "a", "version": "1.0.0"}},
     {"a": None}, {"a"}, True),
    ("a chart with NO requires annotation is accepted",
     {"a": {"name": "a", "version": "1.0.0"}},
     {"a": {}}, {"a"}, False),
    ("an unrelated krateo.io annotation is NOT read as a floor",
     {"a": {"name": "a", "version": "1.0.0"}},
     {"a": {"krateo.io/connectors": "github", "krateo.io/verify": "true"}}, {"a"}, False),
    ("a PRE-RELEASE peer does NOT satisfy a floor at its release version",
     {"a": {"name": "a", "version": "1.0.0"}, "b": {"name": "b", "version": "2.0.0-rc1"}},
     {"a": {"krateo.io/requires-b": ">= 2.0.0"}}, {"a"}, True),
]


UNIVERSE_CASES = 6


def self_test_universe():
    """Prove the Chart.yaml half is real: a dep is readable, nameable, and a clash is refused."""
    import tempfile, os as _os
    failures = 0
    pins_doc = "components:\n- name: portal\n  version: 1.8.141\n"
    good_chart = ("apiVersion: v2\nname: installer\nversion: 0.0.0\ndependencies:\n"
                  "- name: core-provider\n  version: 2.13.117\n"
                  "  repository: oci://ghcr.io/krateo-platformops/charts\n")
    clash_chart = ("apiVersion: v2\nname: installer\nversion: 0.0.0\ndependencies:\n"
                   "- name: portal\n  version: 9.9.9\n")
    with tempfile.TemporaryDirectory() as d:
        p = _os.path.join(d, "pins.yaml"); io.open(p, "w", encoding="utf-8").write(pins_doc)
        g = _os.path.join(d, "Chart.yaml"); io.open(g, "w", encoding="utf-8").write(good_chart)
        c = _os.path.join(d, "clash.yaml"); io.open(c, "w", encoding="utf-8").write(clash_chart)

        univ = load_universe(p, g)
        ok = "core-provider" in univ and univ["core-provider"]["version"] == "2.13.117"
        print("  %-36s %s" % ("a Chart.yaml dep enters the universe", "OK" if ok else "FAIL"))
        failures += 0 if ok else 1

        ok = univ.get("core-provider", {}).get("_from") is not None
        print("  %-36s %s" % ("and is labelled as Chart.yaml-sourced", "OK" if ok else "FAIL"))
        failures += 0 if ok else 1

        ok = chart_ref(univ["core-provider"]).endswith("/core-provider")
        print("  %-36s %s" % ("its chart ref resolves for a pull", "OK" if ok else "FAIL"))
        failures += 0 if ok else 1

        # a floor ABOUT a Chart.yaml dep must now evaluate instead of refusing as "not pinned"
        lines, fails = evaluate(univ, {"portal"},
                                fetch=lambda pin: ({"krateo.io/requires-core-provider": ">= 2.13.100"}, None)
                                if pin["name"] == "portal" else ({}, None))
        ok = not fails
        print("  %-36s %s" % ("a floor ABOUT a dep is EVALUATED", "OK" if ok else "FAIL: %s" % fails))
        failures += 0 if ok else 1

        lines, fails = evaluate(univ, {"portal"},
                                fetch=lambda pin: ({"krateo.io/requires-core-provider": ">= 2.14.0"}, None)
                                if pin["name"] == "portal" else ({}, None))
        ok = bool(fails)
        print("  %-36s %s" % ("and a VIOLATED one is refused", "OK" if ok else "FAIL"))
        failures += 0 if ok else 1

        try:
            load_universe(p, c)
            ok = False
        except ValueError:
            ok = True
        print("  %-36s %s" % ("a name in BOTH files is refused", "OK" if ok else "FAIL"))
        failures += 0 if ok else 1
    return failures


def P(**kw):
    return {n: {"name": n, "version": v} for n, v in kw.items()}


def PH(**kw):
    """Like P(), with `_` in a kwarg standing for `-` so real hyphenated names can be written."""
    return {n.replace("_", "-"): {"name": n.replace("_", "-"), "version": v}
            for n, v in kw.items()}


# (label, pins AS THE PR LEAVES THEM, annotations, changed set, want_fail, substrings in failures)
DELTA_TESTS = [
    ("THE GAP: dependency lowered below a dependent's floor, dependent unchanged -> REFUSED",
     P(page="1.0.0", crd="1.8.50"), {"page": {"krateo.io/requires-crd": ">= 1.8.71"}, "crd": {}},
     {"crd"}, True, ["[reverse]", "page", "crd", ">= 1.8.71", "1.8.50"]),
    ("dependency moved but still satisfies the dependent's floor -> accepted, no failure",
     P(page="1.0.0", crd="1.8.80"), {"page": {"krateo.io/requires-crd": ">= 1.8.71"}, "crd": {}},
     {"crd"}, False, []),
    ("multi-term floor (>= 0.76.0, != 0.77.0): lowered below -> REFUSED",
     P(kog="1.0.0", oas="0.70.0"), {"kog": {"krateo.io/requires-oas": ">= 0.76.0, != 0.77.0"}, "oas": {}},
     {"oas"}, True, ["[reverse]", "kog", "oas", "!= 0.77.0"]),
    ("multi-term floor: moved onto the excluded version -> REFUSED",
     P(kog="1.0.0", oas="0.77.0"), {"kog": {"krateo.io/requires-oas": ">= 0.76.0, != 0.77.0"}, "oas": {}},
     {"oas"}, True, ["[reverse]"]),
    ("multi-term floor: moved to an allowed version -> accepted",
     P(kog="1.0.0", oas="0.98.0"), {"kog": {"krateo.io/requires-oas": ">= 0.76.0, != 0.77.0"}, "oas": {}},
     {"oas"}, False, []),
    ("dependency lowered to EXACTLY the floor -> accepted",
     P(page="1.0.0", crd="1.8.71"), {"page": {"krateo.io/requires-crd": ">= 1.8.71"}, "crd": {}},
     {"crd"}, False, []),
    ("forward still works in the delta: changed chart naming an UNPINNED component -> REFUSED",
     P(a="1.0.0"), {"a": {"krateo.io/requires-nosuch": ">= 1.0.0"}},
     {"a"}, True, ["IS NOT PINNED"]),
    ("a reverse-dependency chart whose annotations CANNOT BE READ -> REFUSED, not skipped",
     P(page="1.0.0", crd="1.8.80"), {"page": None, "crd": {}},
     {"crd"}, True, ["COULD NOT READ", "page"]),
    ("an unparseable constraint on an unchanged dependent naming the changed component -> REFUSED",
     P(page="1.0.0", crd="1.8.80"), {"page": {"krateo.io/requires-crd": "latest-ish"}, "crd": {}},
     {"crd"}, True, ["[reverse]", "CANNOT EVALUATE"]),
    ("a dependent that requires something ELSE is not evaluated against the changed component",
     P(page="1.0.0", crd="1.0.0", other="1.0.0"),
     {"page": {"krateo.io/requires-other": ">= 9.0.0"}, "crd": {}, "other": {}},
     {"crd"}, False, []),
    ("a PR that adds a floor AND changes the pin is judged on the final pin set",
     P(page="1.0.0", crd="1.8.90"), {"page": {"krateo.io/requires-crd": ">= 1.8.85"}, "crd": {}},
     {"crd", "page"}, False, []),
    ("both changed: the floor is evaluated once, forward, and a violation is still REFUSED",
     P(page="1.0.0", crd="1.8.50"), {"page": {"krateo.io/requires-crd": ">= 1.8.71"}, "crd": {}},
     {"crd", "page"}, True, ["page", "crd"]),
]


def self_test_delta():
    failures = 0
    for label, pins, annot_map, changed, want_fail, needles in DELTA_TESTS:
        def fetch(pin, _m=annot_map):
            a = _m.get(pin["name"], {})
            return (None, "injected read failure") if a is None else (a, None)
        _lines, fails = evaluate_delta(pins, changed, fetch=fetch)
        got = bool(fails)
        blob = "\n".join(fails)
        missing = [n for n in needles if n not in blob]
        ok = got == want_fail and not missing
        print("  %s %-62s %s%s" % ("ok  " if ok else "FAIL", label[:62], "refused" if got else "accepted",
                                   "" if not missing else "  MISSING %s" % missing))
        failures += 0 if ok else 1
    return failures


# FLOOR_CORRECTIONS: (label, ghkog version, oasgen version, want_fail). The annotation is the wrong
# one the five charts really carry. Fired at BOTH ends of the bound and just outside each.
KOG_WRONG = {"krateo.io/requires-oasgen-provider": ">= 0.76.0, != 0.77.0"}
KOG_RIGHT = {"krateo.io/requires-oasgen-provider": ">= 1.5.0"}
CORRECTION_TESTS = [
    ("0.18.0 on oasgen 0.98.0 (in range, wrong annotation) -> REFUSED", "0.18.0", "0.98.0", KOG_WRONG, True),
    ("0.17.0 on oasgen 1.4.0 (lower bound, inclusive) -> REFUSED", "0.17.0", "1.4.0", KOG_WRONG, True),
    ("0.21.0 on oasgen 1.4.0 (upper bound, inclusive) -> REFUSED", "0.21.0", "1.4.0", KOG_WRONG, True),
    ("0.21.0 on oasgen 1.5.0 (exactly the real floor) -> accepted", "0.21.0", "1.5.0", KOG_WRONG, False),
    ("0.16.2 on oasgen 0.98.0 (below range, correct as declared) -> accepted", "0.16.2", "0.98.0", KOG_WRONG, False),
    ("0.21.1 on oasgen 0.98.0 (just above range, stale annotation) -> accepted", "0.21.1", "0.98.0", KOG_WRONG, False),
    ("0.21.1 on oasgen 0.98.0 (its real annotation >= 1.5.0) -> REFUSED by its OWN floor", "0.21.1", "0.98.0", KOG_RIGHT, True),
    ("a hypothetical 0.21.2 with the OLD annotation is NOT corrected -> accepted", "0.21.2", "0.98.0", KOG_WRONG, False),
]


def self_test_corrections():
    failures = 0
    for label, kv, ov, annots, want_fail in CORRECTION_TESTS:
        pins = PH(github_provider_kog=kv, oasgen_provider=ov)
        amap = {"github-provider-kog": annots, "oasgen-provider": {}}
        fetch = lambda pin, _m=amap: (_m[pin["name"]], None)
        _l, fails = evaluate(pins, {"github-provider-kog"}, fetch=fetch)
        _l2, dfails = evaluate_delta(pins, {"oasgen-provider"}, fetch=fetch)
        ok = bool(fails) == want_fail and bool(dfails) == want_fail
        if want_fail and annots is KOG_WRONG:
            ok = ok and ">= 1.5.0" in "\n".join(fails)
        print("  %s %-72s %s" % ("ok  " if ok else "FAIL", label[:72], "refused" if fails else "accepted"))
        failures += 0 if ok else 1
    # alert-provider and incident-provider: the same table, a pair with no annotation on the chart.
    for label, av, iv, want_fail in [
            ("alert-provider 0.2.109 on incident-provider 0.21.0 (no annotation, corrected) -> REFUSED", "0.2.109", "0.21.0", True),
            ("alert-provider 0.2.109 on incident-provider 0.22.0 (exactly the floor) -> accepted", "0.2.109", "0.22.0", False),
            ("alert-provider 0.2.105 on incident-provider 0.21.0 (below range) -> accepted", "0.2.105", "0.21.0", False)]:
        pins = PH(alert_provider=av, incident_provider=iv)
        fetch = lambda pin: ({}, None)
        _l, fails = evaluate(pins, {"alert-provider"}, fetch=fetch)
        ok = bool(fails) == want_fail
        print("  %s %-72s %s" % ("ok  " if ok else "FAIL", label[:72], "refused" if fails else "accepted"))
        failures += 0 if ok else 1
    return failures


# ---------------------------------------------------------------------------------------------
# THE REASON ANNOTATION. Fixtures, not charts: `krateo.io/requires-<x>-reason` is on NO published
# chart (core-provider ships the first), so there is nothing live to test against and its ABSENCE
# is the case every real run takes. Every case here asserts the TEXT, because the text is the whole
# change -- the verdicts are the ones the suites above already pin down, and must not move.
FLOOR_K = "krateo.io/requires-portal"
REASON_K = "krateo.io/requires-portal-reason"
PUBLISHED = "renders CreateOutcomeUnanswerable's action text"
# Markers, so a case asserts WHICH text was chosen rather than matching a whole paragraph.
PUB_MARK = "The publisher declares what this floor protects"
GEN_MARK = "WHAT A VIOLATION DOES IS NOT KNOWN TO THIS GATE"
# THE FALSIFIER. The claim this change removes. It must appear in NO output, ever again.
DEAD_CLAIM = "THIS IS THE SILENT-PRUNE SHAPE"

# (label, direction, pins, annotations, scope-or-changed, want_fail, must_appear, must_NOT_appear)
REASON_TESTS = [
    ("a publisher-declared reason is printed VERBATIM", "fwd",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: PUBLISHED}},
     {"core-provider"}, True, [PUBLISHED, PUB_MARK], [GEN_MARK, DEAD_CLAIM]),

    ("the SAME floor with NO reason falls back to generic text", "fwd",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251"}},
     {"core-provider"}, True, [GEN_MARK, REASON_K, "core-provider 2.13.155 requires portal",
                               "pinned at 1.8.247"], [PUB_MARK, DEAD_CLAIM]),

    ("an EMPTY reason is treated as ABSENT -- generic text, no empty explanation", "fwd",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: "   "}},
     {"core-provider"}, True, [GEN_MARK], [PUB_MARK, DEAD_CLAIM, "protects: ."]),

    ("a reason on a SATISFIED floor is NEVER printed -- a pass explains nothing", "fwd",
     PH(core_provider="2.13.155", portal="1.8.251"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: PUBLISHED}},
     {"core-provider"}, False, [], [PUBLISHED, PUB_MARK, GEN_MARK, DEAD_CLAIM]),

    ("A -REASON KEY IS NOT A FLOOR: no `portal-reason IS NOT PINNED` refusal", "fwd",
     PH(core_provider="2.13.155", portal="1.8.251"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: PUBLISHED}},
     {"core-provider"}, False, [], ["IS NOT PINNED", "portal-reason"]),

    ("an ORPHAN -reason with no floor beside it is STILL REFUSED, and names the gap", "fwd",
     PH(core_provider="2.13.155", portal="1.8.251"),
     {"core-provider": {REASON_K: PUBLISHED}},
     {"core-provider"}, True, ["IS NOT PINNED", "THAT FLOOR ANNOTATION IS MISSING",
                               "krateo.io/requires-portal,"], []),

    ("a -reason whose NAME is itself a component is REFUSED, not guessed", "fwd",
     PH(core_provider="2.13.155", portal="1.8.251", portal_reason="3.0.0"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: ">= 9.0.0"}},
     {"core-provider"}, True, ["will not guess", "SILENTLY DROPS"], []),

    ("a reason containing a % is printed, not swallowed by formatting", "fwd",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: "100% of the layout keys move"}},
     {"core-provider"}, True, ["100% of the layout keys move"], [GEN_MARK, DEAD_CLAIM]),

    ("[reverse] a violation carries the publisher's reason too", "rev",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: PUBLISHED}, "portal": {}},
     {"portal"}, True, ["[reverse]", PUBLISHED, PUB_MARK], [GEN_MARK, DEAD_CLAIM]),

    ("[reverse] with no reason gets the generic text and the prune claim is GONE", "rev",
     PH(core_provider="2.13.155", portal="1.8.247"),
     {"core-provider": {FLOOR_K: ">= 1.8.251"}, "portal": {}},
     {"portal"}, True, ["[reverse]", GEN_MARK], [PUB_MARK, DEAD_CLAIM]),

    ("[reverse] a satisfied floor with a reason stays silent", "rev",
     PH(core_provider="2.13.155", portal="1.8.251"),
     {"core-provider": {FLOOR_K: ">= 1.8.251", REASON_K: PUBLISHED}, "portal": {}},
     {"portal"}, False, [], [PUBLISHED, PUB_MARK, GEN_MARK, DEAD_CLAIM]),
]


def _reason_fetch(annot_map):
    def fetch(pin, _m=annot_map):
        a = _m.get(pin["name"], {})
        return (None, "injected read failure") if a is None else (a, None)
    return fetch


def self_test_reasons():
    failures = 0
    every_blob = []
    for label, mode, pins, annots, scope, want_fail, needles, forbidden in REASON_TESTS:
        fn = evaluate_delta if mode == "rev" else evaluate
        ls, fails = fn(pins, scope, fetch=_reason_fetch(annots))
        got = bool(fails)
        # The WHOLE output, lines included. "never printed on a pass" is a claim about everything
        # the gate emits, and a check that read only `failures` could not see a leak into the table.
        blob = "\n".join(ls + fails)
        every_blob.append(blob)
        missing = [n for n in needles if n not in blob]
        leaked = [n for n in forbidden if n in blob]
        ok = got == want_fail and not missing and not leaked
        print("  %s %-66s %s%s%s"
              % ("ok  " if ok else "FAIL", label[:66], "refused" if got else "accepted",
                 "" if not missing else "  MISSING %s" % missing,
                 "" if not leaked else "  LEAKED %s" % leaked))
        failures += 0 if ok else 1

    # THE FALSIFIER, over every suite in this file and not only the cases above: the removed claim
    # must not survive anywhere. If this passes while the text is unchanged, the suite is useless.
    for _l, p, a, s, _w in SELF_TESTS:
        ls, fs = evaluate(p, s, fetch=_reason_fetch(a))
        every_blob.append("\n".join(ls + fs))
    for _l, p, a, c, _w, _n in DELTA_TESTS:
        ls, fs = evaluate_delta(p, c, fetch=_reason_fetch(a))
        every_blob.append("\n".join(ls + fs))
    all_out = "\n".join(every_blob)
    gone = DEAD_CLAIM not in all_out
    print("  %s [falsifier] %-54s %s"
          % ("ok  " if gone else "FAIL", "%r appears in NO output" % DEAD_CLAIM,
             "absent from %d case(s)" % len(every_blob) if gone else "STILL PRESENT"))
    failures += 0 if gone else 1

    # And the falsifier's own control: the marker IS findable when it is there, so the search above
    # is not matching nothing. A falsifier that cannot fire proves nothing about what it did not find.
    control = DEAD_CLAIM in ("x " + DEAD_CLAIM + " y")
    print("  %s [control]   %-54s %s"
          % ("ok  " if control else "FAIL", "the same search DOES find the claim when present",
             "found" if control else "BROKEN SEARCH"))
    failures += 0 if control else 1
    return failures


# ---------------------------------------------------------------------------------------------
# WHICH PATH DID main() TAKE. The suites above test the RULES; every one of them calls evaluate()
# or evaluate_delta() directly, with a scope handed to it. That is exactly how a reverse arm could
# pass eleven delta cases and never execute in CI: nothing tested the CALLER. These cases run
# main() itself, in a throwaway git repo, and assert the path, the printed sentence and the census.
#
# git is real here (a temp repo, no network); only the `helm show chart` boundary is stubbed. The
# base ref resolution IS the thing under test, so faking git would test nothing.
PATH_PINS_OK = [("page", "1.0.0"), ("crd", "1.8.80"), ("other", "2.0.0")]
PATH_PINS_BAD = [("page", "1.0.0"), ("crd", "1.8.50"), ("other", "2.0.0")]
PATH_ANNOTS = {"page": {"krateo.io/requires-crd": ">= 1.8.71"}, "crd": {}, "other": {}}


def _pins_doc(rows):
    return "components:\n" + "".join("- name: %s\n  version: %s\n" % r for r in rows)


def _chart_doc():
    return "apiVersion: v2\nname: installer\nversion: 0.0.0\n"


def _helm_stub(annot_map):
    """Stand in for sh(): serve `helm show chart` from a map, run git for real."""
    real = sh

    def stub(*argv, timeout=300):
        if argv[0] != "helm":
            return real(*argv, timeout=timeout)
        name = argv[3].rsplit("/", 1)[-1]
        ver = argv[argv.index("--version") + 1]
        annots = annot_map.get(name)
        if annots is None:
            return "", 1, "stub: no such chart %s" % name
        doc = {"apiVersion": "v2", "name": name, "version": ver}
        if annots:
            doc["annotations"] = annots
        return yaml.safe_dump(doc), 0, ""
    return stub


def _run_main(argv, env):
    """main(argv) with `env` applied to os.environ -> (rc, printed). Restores the environment."""
    import contextlib
    saved = {k: os.environ.get(k) for k in env}
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = main(argv)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return rc, buf.getvalue()


SWEEP_MARK = "FULL SWEEP"
DELTA_MARK = "delta: forward floors declared by the changed chart(s)"
REV_VIOLATION = "[reverse] page 1.0.0 requires crd >= 1.8.71"
FWD_VIOLATION = "page 1.0.0 requires crd >= 1.8.71"


def self_test_paths():
    import tempfile
    cases, failures = 0, 0

    def check(label, cond, detail=""):
        nonlocal cases, failures
        cases += 1
        print("  %s %-64s %s" % ("ok  " if cond else "FAIL", label[:64], detail))
        if not cond:
            failures += 1

    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as d:
        repo = os.path.join(d, "repo")
        os.makedirs(os.path.join(repo, "chart", "files"))
        pins_path = os.path.join(repo, PINS)
        io.open(os.path.join(repo, CHART), "w", encoding="utf-8").write(_chart_doc())
        io.open(pins_path, "w", encoding="utf-8").write(_pins_doc(PATH_PINS_OK))
        g = ["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t"]
        for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
            _o, rc, err = sh(*(g + cmd))
            if rc != 0:
                print("  SKIP path cases: git unavailable (%s)" % (err or "").strip()[:80])
                return 0, 0
        base_sha, rc, _e = sh("git", "-C", repo, "rev-parse", "HEAD")
        base_sha = base_sha.strip()

        real_sh = sh
        globals()["sh"] = _helm_stub(PATH_ANNOTS)
        try:
            os.chdir(repo)

            # (1) A NORMAL PR: base resolves, one pin moved, nothing violated.
            io.open(pins_path, "w", encoding="utf-8").write(
                _pins_doc([("page", "1.0.0"), ("crd", "1.8.90"), ("other", "2.0.0")]))
            rc, out = _run_main([], {"BASE_REF": base_sha, "GITHUB_BASE_REF": None})
            check("a resolvable base takes the DELTA path", DELTA_MARK in out and SWEEP_MARK not in out)
            check("and says which pin moved against which base",
                  "1 changed pin(s) against %s" % base_sha in out)
            check("THE ARM EXECUTES: the reverse census is non-zero",
                  "reverse: 2 of 2 other chart(s) read, 1 floor edge(s) on crd evaluated" in out)
            check("a satisfied floor on the moved pin is accepted", rc == 0, "rc=%d" % rc)

            # (2) THE GAP, on the path that is supposed to cover it: dependency lowered below an
            # UNCHANGED dependent's floor. This is the case that had never run in CI.
            io.open(pins_path, "w", encoding="utf-8").write(_pins_doc(PATH_PINS_BAD))
            rc, out = _run_main([], {"BASE_REF": base_sha, "GITHUB_BASE_REF": None})
            check("a lowered dependency is REFUSED by the reverse arm", rc == 1 and REV_VIOLATION in out,
                  "rc=%d" % rc)
            check("and the refusal is tagged [reverse]", "[reverse]" in out)

            # (3) THE FALLBACK. An unreadable base must sweep EVERYTHING, say so, and not print the
            # delta sentence it cannot honour.
            rc, out = _run_main([], {"BASE_REF": "no/such/ref", "GITHUB_BASE_REF": None})
            check("an unreadable base takes the FULL SWEEP path", SWEEP_MARK in out)
            check("and does NOT print the delta sentence", DELTA_MARK not in out)
            check("and names the ref it could not read", "'no/such/ref'" in out)
            check("THE SUBSUMPTION: the sweep refuses the same violation, forward",
                  rc == 1 and FWD_VIOLATION in out, "rc=%d" % rc)
            check("with no [reverse] tag, because no reverse pass ran", "[reverse]" not in out)
            check("and the forward census counts every chart", "forward: 3 of 3 chart(s) read" in out)

            # (4) --all. Same sweep, reached deliberately rather than by failure.
            rc, out = _run_main(["--all"], {"BASE_REF": None, "GITHUB_BASE_REF": None})
            check("--all sweeps and refuses the same violation", rc == 1 and FWD_VIOLATION in out,
                  "rc=%d" % rc)
            check("--all prints the sweep sentence, not the delta one",
                  "sweep: every chart's own floors" in out and DELTA_MARK not in out)

            # (5) THE RESERVED NAME NO LONGER STEERS THIS GATE. Two controls that must DISAGREE: if
            # both answered the same way, the assertion would prove nothing about which var is read.
            rc, out = _run_main([], {"BASE_REF": base_sha, "GITHUB_BASE_REF": "no/such/ref"})
            check("GITHUB_BASE_REF is IGNORED when BASE_REF resolves", DELTA_MARK in out)
            rc, out = _run_main([], {"BASE_REF": None, "GITHUB_BASE_REF": base_sha})
            check("and a base supplied ONLY as GITHUB_BASE_REF does NOT steer it",
                  SWEEP_MARK in out and DELTA_MARK not in out)

            # (6) Nothing changed: a real pass, naming the base it compared against.
            io.open(pins_path, "w", encoding="utf-8").write(_pins_doc(PATH_PINS_OK))
            rc, out = _run_main([], {"BASE_REF": base_sha, "GITHUB_BASE_REF": None})
            check("an unchanged pin set reports no work, against a named base",
                  rc == 0 and "nothing to check" in out and base_sha in out, "rc=%d" % rc)
        finally:
            globals()["sh"] = real_sh
            os.chdir(cwd)

    # (7) THE OLD BUG'S SHAPE, asserted directly: a "delta" whose changed set is everything reads
    # no other chart, and must SAY it read none instead of printing an unqualified promise.
    lines, _f = evaluate_delta(P(page="1.0.0", crd="1.8.50"), {"page", "crd"},
                               fetch=_reason_fetch(PATH_ANNOTS))
    blob = "\n".join(lines)
    check("changed == the whole universe reports NOTHING TO READ", "NOTHING TO READ" in blob)
    check("and the reverse census reads 0 of 0", "reverse: 0 of 0 other chart(s) read" in blob)
    return cases, failures


# Version ORDERING, not constraint shape. Each row: (version, constraint, want). The `rc` rows are
# the ones the pre-hack/versions.py comparator answered WRONGLY: it compared the pre-release as one
# opaque string, and "rc.9" > "rc.10" as text. The plain-triple rows were always right and stay as a
# guard that the migration did not move them.
VERSION_ORDER_TESTS = [
    ("1.0.0-rc.9",  "< 1.0.0-rc.10",  True),    # OLD: False -- text order, rc.9 > rc.10
    ("1.0.0-rc.10", ">= 1.0.0-rc.9",  True),    # OLD: False
    ("1.0.0-rc.10", "< 1.0.0-rc.9",   False),   # OLD: True
    ("1.8.192-rc.1", "< 1.8.192",     True),    # a pre-release sorts below its release
    ("1.8.192+b.5", "== 1.8.192",     True),    # build metadata is not precedence
    ("1.8.195",     ">= 1.8.9",       True),    # numeric, not text (guard)
    ("0.7.11",      "> 0.7.4",        True),    # real pin pair (guard)
    ("0.1.9",       "< 0.1.11",       True),    # real pin pair (guard)
]


def self_test_versions():
    failures = 0
    for v, c, want in VERSION_ORDER_TESTS:
        got = satisfies(v, c)
        ok = got == want
        failures += not ok
        print("  %s version order: satisfies(%s, %r) = %s" % ("ok  " if ok else "FAIL", v, c, got))
    return failures


def self_test():
    bad = []
    for label, pins, annot_map, scope, want_fail in SELF_TESTS:
        def fetch(pin, _m=annot_map):
            a = _m.get(pin["name"], {})
            return (None, "injected read failure") if a is None else (a, None)
        _lines, fails = evaluate(pins, scope, fetch=fetch)
        got = bool(fails)
        ok = got == want_fail
        print("  %s %-62s %s" % ("ok  " if ok else "FAIL", label,
                                 "refused" if got else "accepted"))
        if not ok:
            bad.append(label)
    print()
    if bad:
        print("::error::check-chart-requires-floors SELF-TEST FAILED: %s" % bad)
        return 1
    uf = self_test_universe()
    if uf:
        print("::error::check-chart-requires-floors --self-test: %d universe case(s) failed" % uf)
        return 1

    df = self_test_delta()
    if df:
        print("::error::check-chart-requires-floors --self-test: %d delta case(s) failed" % df)
        return 1

    cf = self_test_corrections()
    if cf:
        print("::error::check-chart-requires-floors --self-test: %d correction case(s) failed" % cf)
        return 1

    rf = self_test_reasons()
    if rf:
        print("::error::check-chart-requires-floors --self-test: %d reason case(s) failed" % rf)
        return 1

    vf = self_test_versions()
    if vf:
        print("::error::check-chart-requires-floors --self-test: %d version-order case(s) failed" % vf)
        return 1

    pc, pf = self_test_paths()
    if pf:
        print("::error::check-chart-requires-floors --self-test: %d path case(s) failed" % pf)
        return 1

    print("check-chart-requires-floors: OK -- %d constraint case(s) + %d universe case(s) + "
          "%d delta case(s) + %d correction case(s) + %d reason case(s) + %d path case(s) + 1 falsifier "
          "+ 1 control"
          % (len(SELF_TESTS), UNIVERSE_CASES, len(DELTA_TESTS), len(CORRECTION_TESTS),
             len(REASON_TESTS), pc))
    return 0


def print_registry_breakdown(pins):
    """DERIVED, NOT STATED IN A COMMENT, and printed on EVERY run including the no-change one.

    A prose count drifts as pins move and nothing re-derives it. This gate's own header said "SEVEN
    registries" long after the real figure was six; I quoted that comment to another session as a
    measurement and they put it in their repo's documentation, attributed, before I had counted it.

    A COUNT IN A COMMENT IS WORSE THAN A CLAIM IN A COMMENT, because a number is quotable: it travels
    into other people's files, arrives looking measured, and nothing it passes through can tell that
    it was not. A stale claim stays where it was written and is arguable when read; a stale count
    LEAVES.

    It prints before the early return on purpose. The breakdown is a fact about the PINS FILE, not
    about this PR's diff -- so a run that checks no floors must still report it, or the figure is
    only available on the runs that happen to change a pin.
    """
    reg = {}
    for c in (pins.values() if isinstance(pins, dict) else pins):
        r = (c.get("repo") if isinstance(c, dict) else None) or DEFAULT_REPO
        reg[r] = reg.get(r, 0) + 1
    orgs = {r.split("/")[3] for r in reg if r.count("/") >= 3}
    print("  registries in use: %d distinct path(s) across %d org(s) -- DERIVED on this run; "
          "do not quote a figure from a comment" % (len(reg), len(orgs)))
    for r, n in sorted(reg.items(), key=lambda kv: (-kv[1], kv[0])):
        print("    %-54s %d pin(s)" % (r, n))


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-chart-requires-floors.py", allow_abbrev=False,
                                 description='chart-requires-floors gate. With no arguments, checks the components a PR moved.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--all", action="store_true", help="sweep ALL components instead of only the ones the PR moved")
    return ap.parse_args(argv)


def main(argv):
    args = _parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        pins = load_universe()
    except ValueError as e:
        print("::error::chart-requires-floors: %s" % e)
        return 2
    n_deps = sum(1 for c in pins.values() if c.get("_from"))
    print("  universe: %d pinned component(s) + %d %s dependency(ies) = %d"
          % (len(pins) - n_deps, n_deps, CHART, len(pins)))
    print_registry_breakdown(pins)
    sweep_all = args.all
    if sweep_all:
        scope = set(pins)
        note = "ALL %d component(s), pins + %s dependencies" % (len(scope), CHART)
    else:
        # BASE_REF, NOT GITHUB_BASE_REF, AND THE NAME IS THE WHOLE BUG. `GITHUB_BASE_REF` belongs to
        # the Actions runner, which sets it to the base BRANCH NAME and ignores a step-level `env:`
        # assignment of it -- measured on four consecutive pull_request runs, where the step's own
        # env group listed a 40-char sha and the same step then printed `at main`. A bare branch name
        # cannot be read in a PR checkout either: actions/checkout fetches the merge ref and creates
        # no local `main`, so `git show main:<path>` fails and this fell through to the fallback
        # EVERY TIME. check-pin-ci, check-no-silent-downgrade and check-retired-components all pass
        # the base as BASE_REF for the same reason; this gate was the outlier.
        #
        # The automatic value is deliberately NOT consulted as a second chance. It is a branch name,
        # so it would need an `origin/` prefix and a fetch to resolve, and a fallback that silently
        # changes which commit the delta is measured against is how this gate came to report a
        # coverage it did not have.
        base = os.environ.get("BASE_REF") or "origin/main"
        ch = changed_pins(pins, base)
        if ch is None:
            # FAIL SAFE, AND SAY WHICH PATH THAT TOOK. This is a FULL SWEEP, so sweep_all goes True
            # and evaluate() runs. It used to leave sweep_all False and call evaluate_delta() with
            # changed == every component, which made `others` empty, the reverse half a no-op, and
            # the printed delta sentence false. A sweep needs no reverse half: a floor B declares
            # about A is B's own forward edge, so reading every chart covers every edge in both
            # directions. self_test_paths() pins that equivalence down rather than asserting it.
            print("  could not read %s at %s -- sweeping EVERYTHING instead, so this cannot pass "
                  "vacuously" % (PINS, base))
            sweep_all = True
            scope = set(pins)
            note = ("ALL %d component(s) -- FULL SWEEP, because the base ref %r could not be read"
                    % (len(pins), base))
        elif not ch:
            print("chart-requires-floors: no pin version changed against %s -- nothing to check"
                  % base)
            return 0
        else:
            scope = ch
            note = "%d changed pin(s) against %s: %s" % (len(ch), base, ", ".join(sorted(ch)))
    print("  scope: %s" % note)
    # ONE SENTENCE PER PATH, DESCRIBING THE PATH ACTUALLY TAKEN. The delta sentence used to print on
    # the fallback too, promising a [reverse] half that had nothing to iterate over.
    if sweep_all:
        print("  sweep: every chart's own floors, evaluated against the pins as this ref leaves "
              "them. This covers reverse edges as well, forward: a floor one chart declares about "
              "another IS that chart's own edge, and every chart is read.")
        lines, failures = evaluate(pins, scope)
    else:
        print("  delta: forward floors declared by the changed chart(s), plus [reverse] floors that "
              "any other pinned chart declares about them. Both halves report a count below.")
        lines, failures = evaluate_delta(pins, scope)
    for ln in lines:
        print(ln)
    print()
    if failures:
        for f in failures:
            print("::error::chart-requires-floors: %s" % f)
        return 1
    print("chart-requires-floors: OK -- %d chart(s) checked" % len(scope))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
