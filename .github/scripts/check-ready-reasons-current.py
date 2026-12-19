#!/usr/bin/env python3
"""hack/ready-reasons.yaml must not drift from core-provider's GENERATED table.

WHY THIS GATE EXISTS. Every roll verification in this repo needs a set of Ready reasons that count
as converged, and I built that set from the reasons I had MET. On 2026-11-15 I met three in one day
-- ObserveFailed, HelmOperationInProgress, PendingHelmOperation -- each time by misreading a healthy
or settling cluster as a broken one, and the worst of them had me one command from `helm rollback`
on an umbrella managing 137 live children.

core-provider#515 asked for a table generated from their code and #517 delivered it. Diffing my set
against it found ReconcileGracefullyPaused missing: Ready=True, rolls up healthy, and my verification
would have reported it as a FAILURE. It has never appeared on krateo-057, which is why I had not
noticed -- a classifier built from observation is complete only for the clusters you have watched.

So the classification is VENDORED (tooling must not need a network read to decide whether a cluster
is healthy) and this gate checks the copy rather than trusting it.

WHY IT DOES NOT RUN ON EVERY PR. It reads a file from another repo. A per-PR network dependency is a
flake source, and a gate that fails closed on a 404 blocks every PR for a reason unrelated to any of
them -- which I argued to oasgen-provider is the reason their retraction `use:` rule is right. So it
runs on a schedule, on dispatch, and on PRs that touch the vendored file itself.

IT FAILS RATHER THAN SKIPS when it cannot fetch. A guard that skips when its source is unreachable
reports success for a thing it did not do, which is how a check that never ran looks exactly like one
that passed.

    python3 .github/scripts/check-ready-reasons-current.py              -> check against upstream's
                                                                          newest STABLE release tag
    python3 .github/scripts/check-ready-reasons-current.py --self-test  -> offline falsifiers
"""
import base64
import json
import os
import re
import subprocess
import sys

import yaml

VENDORED = "hack/ready-reasons.yaml"
UPSTREAM_REPO = "krateo-platformops/core-provider"
# ONE UPSTREAM FILE PER NAMESPACE. The vendored file carries two since 2026-11-17, and they are
# generated from DIFFERENT code on core-provider's side (internal/readyreason and internal/cdreason)
# with their own tests refusing a condition constructed elsewhere. A reason string can appear in
# both and mean different things -- ReconcilePaused is a composition READY reason and a definition
# SYNCED reason -- so comparing a merged set against a merged table would hide a misclassification
# rather than catch it. Each namespace is compared against its own table, independently.
UPSTREAM_PATHS = {
    "composition": "docs/ready-reasons.md",
    "compositionDefinition": "docs/cd-ready-reasons.md",
}

# `foreignWriters` has NO core-provider table and never will: it holds reasons written by OTHER
# controllers on objects core-provider does not touch. Diego's decision, 2026-11-22, after this gate
# correctly refused a rest-dynamic-controller reason that had been filed in the compositionDefinition
# mirror -- core-provider's docs do not list it, so the equality check called the mirror stale.
#
# IT IS STILL CHECKED, just not against upstream. check_foreign_writers() below asserts what CAN be
# asserted about it, because a namespace the gate merely TOLERATES reads exactly like a checked one,
# which is the failure this gate's own refusal message names.
NO_UPSTREAM_NAMESPACES = {"foreignWriters"}

# core-provider's `parent verdict` -> the class this repo files the reason under.
# The two "unevaluated" rows are a DELIBERATE difference, documented in the vendored file: their
# rollup counts such a child healthy for a PARENT, while this repo's tooling counts the composition
# itself not converged. Mapping them here is what keeps the difference explicit instead of looking
# like drift every time the gate runs.
VERDICT_TO_CLASS = {
    "healthy": "converged",
    "converging": "converging",
    "failed": "failed",
    "unevaluated (rolls up as healthy)": "unevaluated",
}

# THE COVERING DETECTOR -- the third field of a divergence report.
#
# hack/roll-snapshot.py's COMP_*_REASONS classifier `continue`s past reasons whose class is
# `converging` or `unevaluated`: it does not report them, because another code path owns them and
# reads coverage SCALARS or elapsed time, not the reason string. A reason in a skipped class is
# therefore safe only if one of those detectors really covers it. Reporting just (my class, upstream
# verdict) cannot show that, which is what made an intended divergence indistinguishable from a
# mistake.
#
#   detector name -> (function in hack/roll-snapshot.py that must exist, classes it covers)
DETECTORS = {
    "never_evaluated_by_coverage": ("never_evaluated_by_coverage", {"unevaluated"}),
    "stuck_converging": ("stuck_converging", {"converging", "unevaluated"}),
    # The DEFINITION-scope counterpart: stuck_converging reads COMPOSITIONS and cannot see a
    # compositionDefinition. NOTE the tuple carries no object scope, so nothing here stops the
    # wrong one being cited for the wrong namespace -- that is a known gap, tracked separately.
    "cd_stuck_converging": ("cd_stuck_converging", {"converging"}),
}
SKIPPED_CLASSES = {"converging", "unevaluated"}
ROLL_SNAPSHOT = "hack/roll-snapshot.py"

# The covering field is ONE OF THREE states, never a blank:
COVER_DETECTOR = "detector"        # a registered detector owns it
COVER_NOT_APPLICABLE = "n/a"       # my class is not skipped; the classifier reports it directly
COVER_ABSENT = "ABSENT"            # my class IS skipped and nothing was declared to cover it


def divergence_report(reason, mine_cls, verdicts, declaration=None):
    """The three-field report for ONE reason: (my class, upstream verdict, covering detector).

    covering is (state, text). `text` is never empty: n/a and ABSENT both say WHY."""
    if mine_cls not in SKIPPED_CLASSES:
        covering = (COVER_NOT_APPLICABLE,
                    "class %r is not skipped by the roll-snapshot classifier" % mine_cls)
    else:
        det = (declaration or {}).get("covered_by")
        if det in DETECTORS and mine_cls in DETECTORS[det][1]:
            covering = (COVER_DETECTOR, det)
        else:
            covering = (COVER_ABSENT, "class %r is skipped by the classifier and no registered "
                        "detector covering it is declared (declared: %r)" % (mine_cls, det))
    return {"reason": reason, "my_class": mine_cls,
            "upstream_verdict": sorted(verdicts), "covering": covering}


def fmt_report(rep):
    return "my class=%s | upstream parent verdict=%s | covering detector=%s: %s" % (
        rep["my_class"], rep["upstream_verdict"], rep["covering"][0], rep["covering"][1])


def declaration_for(vendored, reason):
    """The explicit `allowed_divergences` entry for a reason, or None. Data lives in the vendored
    file (composition.allowed_divergences), never as a reason-name special case here."""
    hits = [d for d in (vendored.get("allowed_divergences") or []) if d.get("reason") == reason]
    return hits[0] if hits else None


def declaration_problems(vendored, mine, upstream_rows, roll_snapshot_text=None):
    """Refusals on the declarations THEMSELVES: a declared divergence is only an allowance if it is
    well-formed, names a detector that exists, and is actually exercised by a live divergence."""
    bad = []
    seen = set()
    for d in vendored.get("allowed_divergences") or []:
        r = d.get("reason")
        if r in seen:
            bad.append("DUPLICATE DIVERGENCE DECLARATION for %r." % r)
        seen.add(r)
        for k in ("reason", "my_class", "upstream_verdict", "why"):
            if not d.get(k):
                bad.append("DIVERGENCE DECLARATION for %r lacks required field %r." % (r, k))
        if d.get("my_class") in SKIPPED_CLASSES:
            det = d.get("covered_by")
            if det not in DETECTORS or d["my_class"] not in DETECTORS[det][1]:
                bad.append("DIVERGENCE DECLARATION for %r: class %r is skipped and covered_by=%r is "
                           "not a registered detector for it (%s)."
                           % (r, d["my_class"], det, sorted(DETECTORS)))
            elif roll_snapshot_text is not None and \
                    ("def %s(" % DETECTORS[det][0]) not in roll_snapshot_text:
                bad.append("DIVERGENCE DECLARATION for %r names detector %r but %s defines no "
                           "function %s()." % (r, det, ROLL_SNAPSHOT, DETECTORS[det][0]))
        elif d.get("covered_by") not in (None, "not-applicable"):
            bad.append("DIVERGENCE DECLARATION for %r: class %r is not skipped, so covered_by must "
                       "be absent or 'not-applicable', not %r." % (r, d.get("my_class"),
                                                                    d.get("covered_by")))
        # a declaration with no live divergence behind it is dead data that would silently
        # pre-approve the NEXT disagreement on that reason
        key = ("Ready", r)
        if key in upstream_rows:
            want = {VERDICT_TO_CLASS.get(v) for v in upstream_rows[key]["verdicts"]}
            if mine.get(r) in want:
                bad.append("STALE DIVERGENCE DECLARATION for %r: upstream and this file now agree, "
                           "so the allowance would pre-approve a future disagreement. Remove it." % r)
    return bad

# PARSE BY HEADER NAME, NOT BY POSITION.
#
# This gate read the first four cells positionally. core-provider#523 then inserted an
# "expected to clear" column -- and it happened to land AFTER "parent verdict", so the parse still
# lined up. That was luck. frontend hit the identical bug in the portal's own copy of this gate and
# fixed it the same way; they are the reason this is being corrected rather than left.
#
# Measured on a synthetic table with a column inserted at position 3: the 4th capture read the
# WRITER as the parent verdict, and the gate reported UNMAPPED VERDICT. Loud -- but loud by luck.
# Had that inserted cell contained "healthy" or "converging", the gate would have AGREED with a
# shifted table and reported a clean comparison against nothing.
#
# So: locate the header row, map names to indices, and refuse rather than guess when a required
# column is missing or a row's cell count does not match the header's.
# `condition` arrives with core-provider#529: the table grows from 14 rows over Ready alone to 36
# rows over five condition types, with a new FIRST column naming the condition. THIS PARSER MUST
# WORK ON BOTH SHAPES, because they are holding that merge until it does -- a parser that only
# understood the new format would be useless for validating the file that exists today.
#
# WHY KEY BY (condition, reason) AND NOT reason alone: the same reason string appears under two
# conditions. `ReconcilePaused` is Ready=True AND Synced=False. A reason-keyed map collapses them
# and then disagrees with itself about the status.
REQUIRED_COLUMNS = ("reason", "status")
CONDITION_COLUMN = "condition"
# `parent verdict` is filled only on Ready rows in the new shape; the others read a dash, because
# the rollup reads only Ready.
VERDICT_COLUMN = "parent verdict"
# ApiResolved has one OPEN row whose reason is literally "(authn's reason)": on a refusal authn's
# own discriminator passes through verbatim (NoMapping, AudienceMismatch, MissingBearer, ...). So an
# UNLISTED ApiResolved reason is that family, NOT a drift to refuse. Refusing it would make the gate
# fire whenever authn declined for a new reason -- a false alarm by design.
OPEN_ROW_CONDITIONS = {"ApiResolved"}



def _split_cells(inner):
    r"""Split a row's interior on UNESCAPED pipes; `\|` yields a literal pipe inside the cell.

    `\|` is markdown's standard escape for a pipe that belongs to a cell's text rather than to the
    table. core-provider#781 needs it: all three of its NumberOrStringPolicyChecked rows spell the
    type `number|string` in the last column, and splitting on every pipe made each of them 7 cells
    against a 6-cell header -- which parse_table refuses, correctly but for the wrong reason.

    ONLY a pipe is unescaped. A backslash before any other character -- including another backslash
    -- is left exactly as written, because the generated table's prose contains backslashes that
    are not escapes and eating them would corrupt a cell this gate compares by value.
    """
    cells, buf, i, n = [], [], 0, len(inner)
    while i < n:
        c = inner[i]
        if c == "\\" and i + 1 < n and inner[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if c == "|":
            cells.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    cells.append("".join(buf))
    return cells


def _cells(line):
    r"""The cells of a markdown table row, or None when the line is not one.

    A trailing `|` closes the row and is not a cell of its own -- unless it is ESCAPED, in which
    case it is the last cell's own text and the row simply has no closing pipe."""
    s = line.strip()
    if not s.startswith("|"):
        return None
    closed = s.endswith("|") and not (len(s) >= 2 and s[-2] == "\\")
    inner = s[1:-1] if closed else s[1:]
    return [c.strip() for c in _split_cells(inner)]


def parse_table(text):
    """{(condition, reason): {statuses, verdicts}} from the generated markdown, BY HEADER NAME.

    Works on both shapes: with no `condition` column every row is a Ready row, which is what the
    pre-#529 table was. Raises ValueError rather than guessing a column's position."""
    header, idx = None, {}
    rows = {}
    for line in text.splitlines():
        cells = _cells(line)
        if cells is None:
            continue
        low = [c.lower() for c in cells]
        if header is None:
            if "reason" in low:
                header = cells
                idx = {name: i for i, name in enumerate(low)}
                missing = [c for c in REQUIRED_COLUMNS if c not in idx]
                if missing:
                    raise ValueError(
                        "the generated table is missing required column(s) %s; found %s. Refusing "
                        "to guess positions." % (missing, low))
                if CONDITION_COLUMN not in idx and VERDICT_COLUMN not in idx:
                    raise ValueError(
                        "the table has neither a %r nor a %r column, so there is no way to tell "
                        "which condition a row describes or how a parent reads it. Found %s."
                        % (CONDITION_COLUMN, VERDICT_COLUMN, low))
            continue
        if set("".join(cells)) <= set("-: "):
            continue
        if len(cells) != len(header):
            # NAME THE ROW AND SAY WHAT TO DO. The bare cell-count error this used to raise is
            # true but unactionable: it escapes main() as a traceback, and the reader is left to
            # work out that one cell's prose contained a pipe. core-provider#781 spent a gate run
            # on exactly that.
            raise ValueError(
                "row %r has %d cells but the header has %d, so the column mapping cannot be "
                "trusted and this gate refuses the whole table rather than guess which pipe was "
                "meant to be a column separator.\n"
                "    the row, in full: %s\n"
                "    TO FIX: a literal pipe in a cell's TEXT -- a type spelled number|string, "
                "say -- must be written number\\|string in the generated table. An unescaped "
                "pipe IS a cell separator, so it splits the row into more cells than the header "
                "has. Escape it where the table is generated; a header column added or removed "
                "upstream is the other cause, and then this gate's column mapping is what needs "
                "the update."
                % (cells[:3], len(cells), len(header), line.strip()))
        reason = cells[idx["reason"]].strip().strip("`")
        if not reason:
            continue
        cond = (cells[idx[CONDITION_COLUMN]].strip().strip("`")
                if CONDITION_COLUMN in idx else "Ready")
        e = rows.setdefault((cond, reason), {"statuses": set(), "verdicts": set()})
        e["statuses"].add(cells[idx["status"]].strip())
        if VERDICT_COLUMN in idx:
            v = cells[idx[VERDICT_COLUMN]].strip()
            if v and v not in ("-", "--", "\u2014", "—"):
                e["verdicts"].add(v)
    if header is None:
        raise ValueError("no markdown table found in the generated file at all. A comparison "
                         "against an empty set would pass everything.")
    return rows


def classify(vendored):
    """{reason: class} from the vendored file; refuses a reason filed under two classes."""
    out = {}
    for cls in ("converged", "converging", "failed", "unevaluated"):
        for r in vendored.get(cls) or []:
            if r in out:
                raise ValueError("%s is filed under both %s and %s" % (r, out[r], cls))
            out[r] = cls
    return out


ROLL_SNAPSHOT_TEXT = None  # main() loads it; None skips only the does-the-function-exist check


def compare(upstream_rows, vendored):
    """Broken-rule sentences; [] when the vendored copy agrees with the table.

    READY rows are checked against the converged/converging/failed/unevaluated lists via the parent
    verdict. Rows for the OTHER conditions are checked against condition_types[<cond>], because the
    rollup reads only Ready and those rows carry no verdict."""
    bad = []
    mine = classify(vendored)
    ctypes = vendored.get("condition_types") or {}
    up_ready = {r for (c, r) in upstream_rows if c == "Ready"}

    for r in sorted(up_ready - set(mine)):
        v = sorted(upstream_rows[("Ready", r)]["verdicts"])
        bad.append("MISSING: upstream has Ready reason %r (verdict %s) and the vendored file does "
                   "not classify it. A verification built from this file would treat it as unknown "
                   "-- and if its verdict is healthy, would report a FAILURE on a healthy cluster."
                   % (r, v))
    for r in sorted(set(mine) - up_ready):
        bad.append("STALE: the vendored file classifies Ready reason %r, which upstream no longer "
                   "lists. A classifier naming a reason that cannot be written hides the real set."
                   % r)
    for r in sorted(up_ready & set(mine)):
        want = {VERDICT_TO_CLASS.get(v) for v in upstream_rows[("Ready", r)]["verdicts"]}
        want.discard(None)
        if not want:
            bad.append("UNMAPPED VERDICT: Ready reason %r carries verdict(s) %s, which this gate "
                       "does not know how to map. VERDICT_TO_CLASS needs it."
                       % (r, sorted(upstream_rows[("Ready", r)]["verdicts"])))
            continue
        if mine[r] not in want:
            decl = declaration_for(vendored, r)
            rep = divergence_report(r, mine[r], upstream_rows[("Ready", r)]["verdicts"], decl)
            # ALLOWED only when an explicit declaration matches my class and upstream's verdict.
            # Whether the COVERING field is sound is decided in ONE place, declaration_problems()
            # below, which refuses a skipped class with no registered detector. It is deliberately
            # not re-checked here: a second copy no test could isolate was removed.
            allowed = (decl is not None
                       and decl.get("my_class") == mine[r]
                       and decl.get("upstream_verdict") in upstream_rows[("Ready", r)]["verdicts"])
            if not allowed:
                bad.append("MISCLASSIFIED: Ready reason %r: %s (maps to %s). %s"
                           % (r, fmt_report(rep), sorted(want),
                              "No allowed_divergences entry matches." if decl is None else
                              "An allowed_divergences entry exists but does not match all three "
                              "fields."))

    for (cond, reason) in sorted(k for k in upstream_rows if k[0] != "Ready"):
        if cond in OPEN_ROW_CONDITIONS:
            continue
        entry = ctypes.get(cond)
        if entry is None:
            bad.append("MISSING CONDITION: upstream lists condition %r (e.g. reason %r) and the "
                       "vendored file has no condition_types entry for it." % (cond, reason))
            continue
        # `unevaluated` COUNTS AS KNOWN. Upstream's non-Ready conditions carry status=Unknown rows
        # -- SchemaFullyEnforced/OwnedByAnotherDefinition and /SchemaInferred,
        # SpecSchemaCurrent/OwnedByAnotherDefinition, ValuesSchemaAuthored/OwnedByAnotherDefinition,
        # ControllerActive/NotObserved -- and before this line the known set was healthy|unhealthy
        # only, so the gate demanded they be filed as one or the other. That is a forced
        # misclassification: OwnedByAnotherDefinition means a FOLLOWER definition, not a fault, and
        # SchemaInferred is Unknown precisely so an inferred schema cannot read as fully enforced.
        # The blind spot went unnoticed because the only prior non-Ready entry using `unevaluated`
        # (composition ApiResolved) is an open family and skipped above.
        known = (set(entry.get("healthy") or []) | set(entry.get("unhealthy") or [])
                 | set(entry.get("unevaluated") or []) | set(entry.get("converging") or []))
        if reason not in known:
            bad.append("MISSING: upstream has %s reason %r and the vendored file does not list it "
                       "under condition_types[%r]." % (cond, reason, cond))

    bad.extend(declaration_problems(vendored, mine, upstream_rows, ROLL_SNAPSHOT_TEXT))
    for r in sorted(set(vendored.get("requires_synced_true") or []) - set(mine)):
        bad.append("requires_synced_true names %r, which is not classified at all." % r)
    return bad


def namespace_problems(doc_namespaces, known_namespaces):
    """Refusals when the vendored file's namespaces and the gate's checkable set disagree.

    A pure function so it has falsifiers. The dangerous direction is a namespace present in the
    FILE and absent from the gate: it would go unchecked while the gate printed success, which is
    the exact shape every other refusal in this file exists to prevent.
    """
    out = []
    missing = set(doc_namespaces) - set(known_namespaces) - NO_UPSTREAM_NAMESPACES
    if missing:
        out.append("%s declares namespace(s) %s that this gate does not know how to check. Add "
                   "them to UPSTREAM_PATHS -- an unchecked namespace reads exactly like a checked "
                   "one." % (VENDORED, sorted(missing)))
    absent = set(known_namespaces) - set(doc_namespaces)
    if absent:
        out.append("%s is missing namespace(s) %s" % (VENDORED, sorted(absent)))
    return out


# The upstream ref is a RELEASED tag, never a branch. core-provider's main carries rows for reasons
# no released core-provider emits yet, and this repo never vendors an unreleased Ready reason -- so
# comparing against main demanded what the repo's own rule forbids, and the gate was red by
# construction (krateo-platformops/installer#1416). The tables are stamped release-ready in the
# release-prep commit the tag points at, so a tag's docs/ready-reasons.* are exact for that release.
# READY_REASONS_UPSTREAM_REF overrides the derived tag (used to prove an unresolvable ref FAILS); it
# is not a fallback: an override that does not resolve is an error, never a switch to main.
STABLE_TAG = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")  # anchored: -rc/-beta/+build never match


def newest_stable_tag(tags):
    """Highest semver among STABLE_TAG matches, or None. Pre-releases are excluded, not ranked."""
    best = None
    for t in tags:
        m = STABLE_TAG.match(t)
        if m:
            key = tuple(int(x) for x in m.groups())
            if best is None or key > best[0]:
                best = (key, t)
    return best[1] if best else None


def resolve_upstream_ref():
    """(ref, error). Never returns a branch name."""
    forced = os.environ.get("READY_REASONS_UPSTREAM_REF", "").strip()
    if forced:
        return forced, None
    r = subprocess.run(["gh", "api", "--paginate",
                        "repos/%s/git/matching-refs/tags/" % UPSTREAM_REPO,
                        "--jq", ".[].ref"], capture_output=True, text=True, timeout=180)
    if r.returncode:
        return None, "could not list %s tags -- %s" % (UPSTREAM_REPO, (r.stderr or r.stdout).strip()[:200])
    tags = [x[len("refs/tags/"):] for x in r.stdout.split() if x.startswith("refs/tags/")]
    tag = newest_stable_tag(tags)
    if not tag:
        return None, "no stable semver tag among %d tag(s) of %s" % (len(tags), UPSTREAM_REPO)
    return tag, None


def fetch_upstream(path, ref):
    r = subprocess.run(["gh", "api", "repos/%s/contents/%s?ref=refs/tags/%s" % (UPSTREAM_REPO, path, ref),
                        "--jq", ".content"], capture_output=True, text=True, timeout=180)
    if r.returncode or not r.stdout.strip():
        return None, "could not fetch %s:%s @ %s -- %s" % (
            UPSTREAM_REPO, path, ref, (r.stderr or r.stdout).strip()[:200])
    try:
        return base64.b64decode(r.stdout.strip()).decode("utf-8"), None
    except Exception as e:  # noqa: BLE001
        return None, "upstream content did not decode: %s" % e


SELF_TESTS = [
    # (label, upstream rows, vendored dict, expect_refused)
    ("agreement is accepted",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [], "condition_types": {}}, False),
    ("THE REAL BUG: a healthy reason absent from the vendored file is REFUSED",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("Ready", "ReconcileGracefullyPaused"): {"statuses": {"True"}, "verdicts": {"healthy"}}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [], "condition_types": {}}, True),
    ("a converging reason filed as converged is REFUSED",
     {("Ready", "Creating"): {"statuses": {"False"}, "verdicts": {"converging"}}},
     {"converged": ["Creating"], "converging": [], "failed": [], "unevaluated": [], "condition_types": {}}, True),
    ("a failed reason filed as converging is REFUSED",
     {("Ready", "Unavailable"): {"statuses": {"False"}, "verdicts": {"failed"}}},
     {"converged": [], "converging": ["Unavailable"], "failed": [], "unevaluated": [], "condition_types": {}}, True),
    ("a vendored reason upstream dropped is REFUSED",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}}},
     {"converged": ["Available", "GoneForever"], "converging": [], "failed": [],
      "unevaluated": [], "condition_types": {}}, True),
    ("THE DELIBERATE DIFFERENCE is accepted: unevaluated maps to its own class",
     {("Ready", "ObserveFailed"): {"statuses": {"Unknown"},
                        "verdicts": {"unevaluated (rolls up as healthy)"}}},
     {"converged": [], "converging": [], "failed": [], "unevaluated": ["ObserveFailed"], "condition_types": {}}, False),
    ("a NEW upstream verdict value is REFUSED rather than silently mapped",
     {("Ready", "Whatever"): {"statuses": {"False"}, "verdicts": {"brand-new-verdict"}}},
     {"converged": ["Whatever"], "converging": [], "failed": [], "unevaluated": [], "condition_types": {}}, True),
    ("a reason on TWO rows (cdc + runtime) with one verdict is accepted",
     {("Ready", "Creating"): {"statuses": {"False"}, "verdicts": {"converging"}}},
     {"converged": [], "converging": ["Creating"], "failed": [], "unevaluated": [], "condition_types": {}}, False),
    # --- the #529 condition-column paths. Each of these is a NEW code path and none of the cases
    # above exercises it, so without them the rework would be unfalsified.
    ("SAME reason under TWO conditions is NOT collapsed",
     {("Ready", "ReconcilePaused"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("Synced", "ReconcilePaused"): {"statuses": {"False"}, "verdicts": set()}},
     {"converged": ["ReconcilePaused"], "converging": [], "failed": [], "unevaluated": [],
      "condition_types": {"Synced": {"healthy": ["ReconcileSuccess"],
                                     "unhealthy": ["ReconcilePaused"]}}}, False),
    ("an UNLISTED non-Ready reason is REFUSED",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("RBACComplete", "SomethingNew"): {"statuses": {"False"}, "verdicts": set()}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [],
      "condition_types": {"RBACComplete": {"healthy": ["Applied"]}}}, True),
    ("a WHOLE unlisted condition is REFUSED",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("BrandNewCondition", "Whatever"): {"statuses": {"True"}, "verdicts": set()}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [],
      "condition_types": {}}, True),
    ("ApiResolved's OPEN family: an unlisted reason is ACCEPTED, not refused",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("ApiResolved", "AudienceMismatch"): {"statuses": {"False"}, "verdicts": set()}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [],
      "condition_types": {"ApiResolved": {"healthy": ["Resolved"]}}}, False),
    ("a non-Ready row does NOT pollute the Ready classification",
     {("Ready", "Available"): {"statuses": {"True"}, "verdicts": {"healthy"}},
      ("Synced", "ReconcileError"): {"statuses": {"False"}, "verdicts": set()}},
     {"converged": ["Available"], "converging": [], "failed": [], "unevaluated": [],
      "condition_types": {"Synced": {"healthy": ["ReconcileSuccess"],
                                     "unhealthy": ["ReconcileError"]}}}, False),
]


NAMESPACE_SELF_TESTS = [
    ("the two namespaces agree", ["composition", "compositionDefinition"],
     ["composition", "compositionDefinition"], 0),
    ("THE DANGEROUS DIRECTION: a namespace in the FILE the gate cannot check is REFUSED",
     ["composition", "compositionDefinition", "somethingNew"],
     ["composition", "compositionDefinition"], 1),
    ("a namespace the gate expects but the file lacks is REFUSED",
     ["composition"], ["composition", "compositionDefinition"], 1),
    ("both directions wrong at once reports BOTH",
     ["composition", "extra"], ["composition", "compositionDefinition"], 2),
    ("FALSIFIER: order and type do not matter, only the SET",
     ("compositionDefinition", "composition"),
     {"composition": "a", "compositionDefinition": "b"}, 0),
]


# --- the `\|` escape paths (core-provider#781). ---------------------------------------------------
#
# core-provider#781's three NumberOrStringPolicyChecked rows spell the type `number|string` in the
# last column. Splitting on EVERY pipe made each row 7 cells against a 6-cell header, parse_table
# refused the whole table, and main() let that ValueError escape as a traceback -- so the gate died
# on a cell of prose.
#
# The rows below are #781's real ones, kept in the UNESCAPED form their head carried at ffd3bae,
# because that form is this gate's refusal case and must stay one. Their head now writes them
# ESCAPED (9ef2d3b, measured 2026-12-02), which is the form _R781_ESCAPED derives and the form the
# accepting arms check -- so these literals are a deliberate fixture, not a stale copy of upstream.
# Note that escaping alone was NOT enough: the pre-fix splitter broke on `\|` just as it broke on a
# bare pipe, so upstream's escape only takes effect together with this change.
_R781_HEADER = "| condition | reason | status | writer | parent verdict | written by |"
_R781_SEP = "|---|---|---|---|---|---|"
_R781_RAW = [
    "| NumberOrStringPolicyChecked | `Checked` | True | core-provider | \u2014 | the admission "
    "policy for the schema's number|string fields exists, is current, and the apiserver's type "
    "check reported nothing; or the schema has none now |",
    "| NumberOrStringPolicyChecked | `TypeCheckFailed` | False | core-provider | \u2014 | the "
    "apiserver's type checker reported a problem in the number|string admission policy; with "
    "failurePolicy Fail it may refuse writes of the kind; the message gives the policy and the "
    "warnings (recomputed on every Observe) |",
    "| NumberOrStringPolicyChecked | `NotChecked` | Unknown | core-provider | \u2014 | the schema "
    "has number|string fields and the policy is missing or stale, or the apiserver has not "
    "type-checked it yet; it is written on the next Update |",
]
# DERIVED, never retyped: the escaped rows must differ from the verbatim ones in the escape and in
# nothing else, which is the only way the two arms below test the same three rows.
_R781_ESCAPED = [r.replace("number|string", "number\\|string") for r in _R781_RAW]


def _r781_table(rows):
    return "\n".join([_R781_HEADER, _R781_SEP] + rows) + "\n"


def _cells_before_the_escape(line):
    r"""The PRE-#781 _cells(), kept as an ORACLE for input that carries no `\|`.

    The escape is the ONLY intended behaviour change, so on every line of the generated tables as
    they stand today -- not one of which contains an escape -- the two must agree exactly. The
    cases below compare against this rather than against a typed-out expectation, so "everything
    else about the parser is unchanged" is asserted instead of asserted-about."""
    s = line.strip()
    if not s.startswith("|"):
        return None
    inner = s[1:-1] if s.endswith("|") else s[1:]
    return [c.strip() for c in inner.split("|")]


NOT_A_ROW = object()

# Lines with no escape in them. Each must parse IDENTICALLY to the pre-#781 parser; the awkward
# shapes (no closing pipe, an empty final cell, a bare `|`, a stray backslash, the separator row)
# are here because those are the paths a rewrite of the splitter would plausibly break.
ESCAPE_FREE_LINES = [
    _R781_HEADER,
    _R781_SEP,
    _R781_RAW[0],
    "| Ready | `Available` | True | core-provider | healthy | Observe: the CRD serves it |",
    "| a | b",
    "| a | |",
    "|",
    "| a | C:\\temp | b |",
    "not a table row at all",
    "prose with a | pipe in it but no leading pipe",
]

CELLS_SELF_TESTS = [
    # (label, line, expected cells -- or NOT_A_ROW when the line is not a table row at all)
    ("a plain row is unchanged: six cells",
     "| Ready | `Available` | True | core-provider | healthy | Observe: it is up |",
     ["Ready", "`Available`", "True", "core-provider", "healthy", "Observe: it is up"]),
    ("THE #781 ROW UNESCAPED still splits into SEVEN cells -- the fix does NOT quietly accept it",
     _R781_RAW[0], _cells_before_the_escape(_R781_RAW[0])),
    ("THE #781 ROW ESCAPED: SIX cells, and the meaning cell keeps a literal number|string",
     _R781_ESCAPED[0],
     (lambda o: o[:5] + [o[5] + "|" + o[6]])(_cells_before_the_escape(_R781_RAW[0]))),
    (r"an escaped pipe at the END of the row is text, not the row's closing pipe",
     "| a | b\\|", ["a", "b|"]),
    (r"a row CLOSED after an escaped pipe keeps the pipe and drops the closer",
     "| a | b\\| |", ["a", "b|"]),
    (r"two escapes in one cell",
     "| a | x\\|y\\|z |", ["a", "x|y|z"]),
    (r"an escape in the FIRST cell",
     "| number\\|string | b |", ["number|string", "b"]),
    (r"FALSIFIER: an escape does NOT merge cells an UNESCAPED pipe separated",
     "| a\\|b | c |", ["a|b", "c"]),
    (r"a backslash before a NON-pipe is left exactly as written",
     "| a | C:\\temp | \\* |", ["a", "C:\\temp", "\\*"]),
    ("a line that is not a table row is still None",
     "written by says when it is written.", NOT_A_ROW),
    ("an empty final cell is still preserved", "| a | |", ["a", ""]),
    ("the separator row still reads as a separator", "|---|---|", ["---", "---"]),
]

TABLE_SELF_TESTS = [
    # (label, markdown, expected -- a dict parse_table must return exactly, or a substring the
    #  refusal's message must contain)
    ("#781's THREE REAL ROWS, ESCAPED, parse as three reasons with no parent verdict",
     _r781_table(_R781_ESCAPED),
     {("NumberOrStringPolicyChecked", "Checked"): (["True"], []),
      ("NumberOrStringPolicyChecked", "TypeCheckFailed"): (["False"], []),
      ("NumberOrStringPolicyChecked", "NotChecked"): (["Unknown"], [])}),
    ("#781's THREE REAL ROWS, UNESCAPED, are STILL REFUSED -- and the message says how to fix it",
     _r781_table(_R781_RAW), "number\\|string"),
    ("the refusal NAMES the offending row",
     _r781_table(_R781_RAW), "NumberOrStringPolicyChecked"),
    ("a row with FEWER cells than the header is refused too",
     "\n".join([_R781_HEADER, _R781_SEP, "| Ready | `Available` | True |"]) + "\n",
     "cells but the header has 6"),
    ("FALSIFIER: a table whose every row is escape-free still parses, so the arms above are not "
     "measuring an empty table",
     "\n".join([_R781_HEADER, _R781_SEP,
                "| Ready | `Available` | True | core-provider | healthy | up |"]) + "\n",
     {("Ready", "Available"): (["True"], ["healthy"])}),
]


def _escape_self_test():
    """The `\\|` arms. Returns the number of failures."""
    fails = 0
    for line in ESCAPE_FREE_LINES:
        got, want = _cells(line), _cells_before_the_escape(line)
        if got != want:
            print("FAIL  escape-free line parses differently from the pre-#781 parser: %r\n"
                  "        now: %r\n        was: %r" % (line[:70], got, want))
            fails += 1
    if not fails:
        print("ok    %-62s %d line(s)" % ("escape-free input is byte-identical to the old parser",
                                          len(ESCAPE_FREE_LINES)))

    for label, line, want in CELLS_SELF_TESTS:
        got = _cells(line)
        ok = (got is None) if want is NOT_A_ROW else (got == want)
        if ok:
            print("ok    %-62s %s" % (label[:62],
                                      "None" if want is NOT_A_ROW else "%d cell(s)" % len(got)))
        else:
            print("FAIL  %-62s got %r want %r"
                  % (label[:62], got, "None" if want is NOT_A_ROW else want))
            fails += 1

    for label, text, want in TABLE_SELF_TESTS:
        try:
            got = parse_table(text)
        except ValueError as e:
            if not isinstance(want, str):
                print("FAIL  %-62s REFUSED, wanted %d row(s): %s" % (label[:62], len(want), e))
                fails += 1
            elif want in str(e):
                print("ok    %-62s refused, message contains %r" % (label[:62], want))
            else:
                print("FAIL  %-62s refused but the message lacks %r:\n%s" % (label[:62], want, e))
                fails += 1
            continue
        if isinstance(want, str):
            # A parser that ACCEPTS a malformed row is worse than one that refuses it: the column
            # mapping is then wrong and every comparison downstream is against the wrong cells.
            print("FAIL  %-62s ACCEPTED %d row(s); a cell-count mismatch must be refused"
                  % (label[:62], len(got)))
            fails += 1
            continue
        actual = {k: (sorted(v["statuses"]), sorted(v["verdicts"])) for k, v in got.items()}
        if actual != want:
            print("FAIL  %-62s parsed %r want %r" % (label[:62], actual, want))
            fails += 1
        else:
            print("ok    %-62s %d row(s) exactly" % (label[:62], len(actual)))
    return fails


# --- divergence mechanism. TEST FIXTURES ONLY: GrantNotSettled is NOT vendored here (it waits on
# core-provider#821's merge); `FixtureReason` is a made-up name.
_UP_UNEV = {("Ready", "FixtureReason"): {"statuses": {"Unknown"},
                                          "verdicts": {"unevaluated (rolls up as healthy)"}}}


def _vend(cls, decl):
    v = {"converged": [], "converging": [], "failed": [], "unevaluated": [], "condition_types": {}}
    v[cls] = ["FixtureReason"]
    if decl is not None:
        v["allowed_divergences"] = [decl]
    return v


_D = {"reason": "FixtureReason", "my_class": "failed",
      "upstream_verdict": "unevaluated (rolls up as healthy)", "why": "fixture"}
DIVERGENCE_SELF_TESTS = [
    # (label, vendored, expect_refused)
    ("divergence, nothing declared: REFUSED", _vend("failed", None), True),
    ("divergence declared, class not skipped (n/a): ACCEPTED", _vend("failed", _D), False),
    ("declared but my_class disagrees with the file: REFUSED",
     _vend("converged", _D), True),
    ("declared but upstream_verdict does not match: REFUSED",
     _vend("failed", dict(_D, upstream_verdict="healthy")), True),
    ("declaration missing `why`: REFUSED", _vend("failed", {k: v for k, v in _D.items() if k != "why"}), True),
    ("skipped class, NO covering detector: REFUSED",
     _vend("converging", dict(_D, my_class="converging")), True),
    ("skipped class, detector NOT REGISTERED: REFUSED",
     _vend("converging", dict(_D, my_class="converging", covered_by="made_up")), True),
    ("skipped class, detector registered but not for that class: REFUSED",
     _vend("converging", dict(_D, my_class="converging", covered_by="never_evaluated_by_coverage")), True),
    ("skipped class WITH a real covering detector: ACCEPTED",
     _vend("converging", dict(_D, my_class="converging", covered_by="stuck_converging")), False),
    ("skipped class WITH the definition-scope detector cd_stuck_converging: ACCEPTED",
     _vend("converging", dict(_D, my_class="converging", covered_by="cd_stuck_converging")), False),
    ("cd_stuck_converging is not registered for the unevaluated class: REFUSED",
     _vend("unevaluated", dict(_D, my_class="unevaluated", covered_by="cd_stuck_converging")), True),
    ("not-skipped class claiming a detector: REFUSED",
     _vend("failed", dict(_D, covered_by="stuck_converging")), True),
    ("STALE declaration (file and upstream agree): REFUSED",
     _vend("unevaluated", dict(_D, my_class="unevaluated", covered_by="never_evaluated_by_coverage")), True),
]


# One reason under TWO condition types with different verdicts (the real GrantNotSettled shape):
# Ready carries a verdict, the other condition's verdict cell is a dash and parses to an EMPTY set.
_UP_TWO = {("Ready", "FixtureReason"): {"statuses": {"Unknown"},
                                         "verdicts": {"unevaluated (rolls up as healthy)"}},
           ("ChartRenderable", "FixtureReason"): {"statuses": {"Unknown"}, "verdicts": set()}}


def _vend_two(chart_listed, decl):
    v = _vend("failed", decl)
    v["condition_types"] = {"ChartRenderable": {"unhealthy": ["FixtureReason"] if chart_listed else []}}
    return v


TWO_CONDITION_SELF_TESTS = [
    # (label, vendored, expect_refused)
    ("two conditions, Ready divergence declared, other row listed: ACCEPTED",
     _vend_two(True, _D), False),
    ("two conditions, declared, but the OTHER row is unlisted: REFUSED (declaration cannot cover it)",
     _vend_two(False, _D), True),
    ("two conditions, Ready divergence NOT declared: REFUSED",
     _vend_two(True, None), True),
]


def _two_condition_self_test():
    fails = 0
    for label, vend, want in TWO_CONDITION_SELF_TESTS:
        bad = compare(_UP_TWO, vend)
        if bool(bad) != want:
            print("FAIL  %-62s refused=%s want=%s  %s" % (label, bool(bad), want, bad))
            fails += 1
        else:
            print("ok    %-62s %s" % (label[:62], "refused" if bad else "accepted"))
    return fails


def _divergence_self_test():
    fails = _two_condition_self_test()
    # THE GrantNotSettled SHAPE: non-skipped class, covering == n/a, explicit declaration.
    rep = divergence_report("FixtureReason", "failed", _UP_UNEV[("Ready", "FixtureReason")]["verdicts"], _D)
    if rep["covering"][0] != COVER_NOT_APPLICABLE or compare(_UP_UNEV, _vend("failed", _D)):
        print("FAIL  non-skipped class + n/a covering + declaration must be ACCEPTED")
        fails += 1
    else:
        print("ok    %-62s accepted, covering=n/a" % "GrantNotSettled shape (failed, n/a, declared)")
    if not compare(_UP_UNEV, _vend("failed", None)):
        print("FAIL  same shape WITHOUT a declaration must be REFUSED")
        fails += 1
    else:
        print("ok    %-62s refused" % "same shape, declaration removed")
    for label, vend, want in DIVERGENCE_SELF_TESTS:
        bad = compare(_UP_UNEV, vend)
        if bool(bad) != want:
            print("FAIL  %-62s refused=%s want=%s  %s" % (label, bool(bad), want, bad))
            fails += 1
        else:
            print("ok    %-62s %s" % (label, "refused" if bad else "accepted"))
    # THE REGISTRATION IS LOAD-BEARING: a registered detector whose function is absent from
    # roll-snapshot.py must be REFUSED (renamed or deleted function). Asserted on the refusal text.
    _dec = dict(_D, my_class="converging", covered_by="cd_stuck_converging")
    _v = _vend("converging", _dec)
    for label, text, want in (
            ("cd_stuck_converging function PRESENT in roll-snapshot: no refusal",
             "def cd_stuck_converging(row):\n", False),
            ("cd_stuck_converging function RENAMED/ABSENT: REFUSED naming the function",
             "def cd_stuck_convergingX(row):\n def stuck_converging(snap):\n", True)):
        probs = [b for b in declaration_problems(_v, {"FixtureReason": "converging"}, {}, text)
                 if "defines no function" in b]
        if bool(probs) != want:
            print("FAIL  %-62s refused=%s want=%s %s" % (label, bool(probs), want, probs))
            fails += 1
        else:
            print("ok    %-62s %s" % (label, "refused" if probs else "accepted"))
    # ChildrenForbidden shape AFTER its release: upstream says failed, this file says failed, and the
    # entry still records upstream=converging. Must be refused as STALE (self-retiring), and the same
    # entry against the PRE-release table (upstream converging) must be accepted.
    _up_failed = {("Ready", "FixtureReason"): {"statuses": {"Unknown"}, "verdicts": {"failed"}}}
    _up_conv = {("Ready", "FixtureReason"): {"statuses": {"Unknown"}, "verdicts": {"converging"}}}
    _cf = _vend("failed", dict(_D, upstream_verdict="converging"))
    for label, up, want in (("released-table says failed, entry records converging: REFUSED as STALE", _up_failed, True),
                            ("pre-release table says converging, same entry: ACCEPTED", _up_conv, False)):
        bad = compare(up, _cf)
        if bool(bad) != want:
            print("FAIL  %-62s refused=%s want=%s  %s" % (label, bool(bad), want, bad))
            fails += 1
        else:
            print("ok    %-62s %s" % (label, "refused" if bad else "accepted"))
    # the report must never print a blank third field, and the three states must differ
    states = set()
    for cls, det in (("failed", None), ("converging", None), ("converging", "stuck_converging")):
        rep = divergence_report("X", cls, {"v"}, {"covered_by": det} if det else None)
        states.add(rep["covering"][0])
        if not rep["covering"][1].strip():
            print("FAIL  blank covering text for %s" % cls)
            fails += 1
    if states != {COVER_NOT_APPLICABLE, COVER_ABSENT, COVER_DETECTOR}:
        print("FAIL  n/a, ABSENT and detector are not three distinct states: %s" % states)
        fails += 1
    else:
        print("ok    %-62s distinct" % "n/a / ABSENT / detector report states")
    return fails


def self_test():
    fails = _divergence_self_test()
    for label, up, vend, want_refused in SELF_TESTS:
        bad = compare(up, vend)
        refused = bool(bad)
        if refused != want_refused:
            print("FAIL  %-62s refused=%s want=%s  %s" % (label, refused, want_refused, bad))
            fails += 1
        else:
            print("ok    %-62s %s" % (label, "refused" if refused else "accepted"))
    # a reason in two classes must raise rather than pick one
    try:
        classify({"converged": ["X"], "converging": ["X"], "failed": [], "unevaluated": []})
        print("FAIL  a reason in two classes is refused")
        fails += 1
    except ValueError:
        print("ok    %-62s refused" % "a reason filed under two classes")
    print()
    for label, doc_ns, known_ns, want in NAMESPACE_SELF_TESTS:
        got = len(namespace_problems(doc_ns, known_ns))
        if got != want:
            # `failures` until 2026-12-02, which is not defined anywhere in this file: a namespace
            # case that FAILED raised NameError instead of counting, so this arm could report a
            # pass but never a failure. Nothing had failed here yet, which is why it went unseen.
            fails += 1
            print("FAIL  %-62s want %d refusal(s), got %d" % (label, want, got))
        else:
            print("ok    %-62s %s" % (label, "accepted" if not want else "%d refusal(s)" % want))

    print()
    fails += _escape_self_test()

    cases = (len(DIVERGENCE_SELF_TESTS) + 5 + len(TWO_CONDITION_SELF_TESTS) + len(SELF_TESTS) + 1 + len(NAMESPACE_SELF_TESTS) + 1 + len(CELLS_SELF_TESTS)
             + len(TABLE_SELF_TESTS))
    for label, tags, want in [
        ("newest stable tag is the highest SEMVER, not the lexical max",
         ["2.13.9", "2.13.161", "2.13.160", "2.9.200"], "2.13.161"),
        ("a pre-release above the newest stable is EXCLUDED",
         ["2.13.161", "2.13.162-rc.1", "2.14.0-beta"], "2.13.161"),
        ("non-semver tags are ignored", ["latest", "nightly", "2.13.1"], "2.13.1"),
        ("no stable tag at all resolves to None (the gate then fails)", ["1.0.0-rc1", "x"], None),
    ]:
        got = newest_stable_tag(tags)
        cases += 1
        if got != want:
            print("FAIL  %-62s got %r want %r" % (label, got, want))
            fails += 1
        else:
            print("ok    %-62s %s" % (label, got))
    print("check-ready-reasons-current: %s" % ("OK -- %d cases" % cases
                                               if not fails else "%d FAILURE(S)" % fails))
    return 1 if fails else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-ready-reasons-current.py", allow_abbrev=False,
                                 description='ready-reasons-current gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


def main(argv):
    args = _parse_args(argv)
    if args.self_test:
        return self_test()
    doc = yaml.safe_load(open(VENDORED, encoding="utf-8"))

    # The namespaces in the vendored file and the ones this gate knows how to check must be the
    # SAME SET. A namespace present in the file but absent here would go unchecked while the gate
    # reported success -- the shape every other refusal in this file exists to prevent.
    nsbad = namespace_problems(doc, UPSTREAM_PATHS)
    if nsbad:
        for b in nsbad:
            print("::error::check-ready-reasons-current: %s" % b)
        return 2

    global ROLL_SNAPSHOT_TEXT
    ROLL_SNAPSHOT_TEXT = open(ROLL_SNAPSHOT, encoding="utf-8").read()
    ref, rerr = resolve_upstream_ref()
    if rerr:
        # FAIL, never fall back to main or skip: either reads as a comparison that was made.
        print("::error::check-ready-reasons-current: %s" % rerr)
        return 2
    print("  comparing against %s @ refs/tags/%s%s" % (UPSTREAM_REPO, ref, " (READY_REASONS_UPSTREAM_REF override)" if os.environ.get("READY_REASONS_UPSTREAM_REF", "").strip() else " (newest stable release)"))
    total = 0
    worst = 0
    for ns in sorted(UPSTREAM_PATHS):
        path = UPSTREAM_PATHS[ns]
        vendored = doc[ns]
        text, err = fetch_upstream(path, ref)
        if err:
            # FAIL, never skip: an unreachable source reads exactly like a clean comparison.
            print("::error::check-ready-reasons-current: [%s] %s" % (ns, err))
            return 2
        rows = parse_table(text)
        if not rows:
            print("::error::check-ready-reasons-current: [%s] parsed ZERO rows from %s:%s. The "
                  "table's format changed, and a gate that compares against an empty set would "
                  "pass everything." % (ns, UPSTREAM_REPO, path))
            return 2
        print("  [%s] upstream %s:%s @ %s -> %d distinct reason(s)"
              % (ns, UPSTREAM_REPO, path, ref, len(rows)))
        bad = compare(rows, vendored)
        for b in bad:
            print("::error::check-ready-reasons-current: [%s] %s" % (ns, b))
        if bad:
            worst = 1
        else:
            print("  [%s] OK -- %d reason(s), classification agrees with the generated table"
                  % (ns, len(rows)))
        total += len(rows)
    if worst:
        return 1
    print("check-ready-reasons-current: OK -- %d namespace(s), %d reason(s) total @ %s, each compared "
          "against its OWN generated table (the 'unevaluated' differences are mapped explicitly)"
          % (len(UPSTREAM_PATHS), total, ref))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
