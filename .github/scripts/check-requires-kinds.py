#!/usr/bin/env python3
"""CI guard: `requiresKinds`, the per-CRD emission gate (sibling of `requiresApiGroups`).

WHY A PROBE CHART AND NOT helm-unittest. A component's gates come from the pins file, which
helm-unittest cannot replace, and no pin declares `requiresKinds` (adding one is a pin change, not
this change's business). So this renders the REAL _helpers.tpl in a throwaway chart and calls
inst.emitDecision and inst.withheldReason with synthetic components and synthetic CRD lists, the
same technique as check-withheld-reason.py. lookup is disabled under `helm template`, which is fine:
every input is passed in. The schema refusals are asserted separately, in
chart/tests/requires_kinds_schema_test.yaml.

CASES (each asserts the emission decision AND the reported reason):
  a. every listed CRD served                                   -> emitted
  b. one CRD absent while ANOTHER CRD of the SAME group serves  -> withheld, unmet name reported
  c. a CRD present with no served version                      -> withheld, reported
  d. empty list / field absent                                  -> emitted, unchanged
  e. requiresApiGroups AND requiresKinds: both must hold        -> each failing half withholds
  g-i. values merge on a PINNED component is tighten-only: a value is unioned with the pin's list;
       [] / null / absent never loosen; a repeated entry adds no duplicate.
  j. a replace-instead-of-union mutant of the merge is CAUGHT (by g and i; h cannot, since an empty value is skipped before the merge).
  f. SELF-CHECK: a mutant of the helpers with the kinds gate removed from inst.emitDecision must
     be CAUGHT, otherwise the cases above would pass against a gate that does nothing.
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

HELPERS = Path("chart/templates/_helpers.tpl")
G = "example.krateo.io"


def crd(name, group, served=True, kind="X"):
    return {"metadata": {"name": name},
            "spec": {"group": group, "names": {"kind": kind},
                     "versions": [{"name": "v1", "served": served}]}}


def own(kind="Probe"):
    return {"metadata": {"name": kind.lower() + "s.composition.krateo.io"},
            "spec": {"group": "composition.krateo.io", "names": {"kind": kind},
                     "versions": [{"name": "v0-1-0", "served": True}]}}


def comp(**kw):
    c = {"name": "probe", "kind": "Probe", "version": "0.1.0", "deps": []}
    c.update(kw)
    return c


WIDGETS = f"widgets.{G}"
GADGETS = f"gadgets.{G}"
# (label, component, extra CRDs, expect_emitted, substrings the reason must contain)
CASES = [
    ("a. all listed CRDs served", comp(requiresKinds=[WIDGETS, GADGETS]),
     [crd(WIDGETS, G), crd(GADGETS, G)], True, []),
    ("b. one CRD absent, a sibling of the SAME group served",
     comp(requiresKinds=[WIDGETS, GADGETS], requiresApiGroups=[G]),
     [crd(WIDGETS, G)], False, ["CRD(s) " + GADGETS, "does not serve"]),
    ("c. CRD present but no served version", comp(requiresKinds=[WIDGETS]),
     [crd(WIDGETS, G, served=False)], False, ["CRD(s) " + WIDGETS]),
    ("d1. empty list", comp(requiresKinds=[]), [], True, []),
    ("d2. field absent", comp(), [], True, []),
    ("e1. groups unmet, kinds met", comp(requiresApiGroups=["nope.example.io"], requiresKinds=[WIDGETS]),
     [crd(WIDGETS, G)], False, ["API group(s) nope.example.io"]),
    ("e2. groups met, kinds unmet", comp(requiresApiGroups=[G], requiresKinds=[GADGETS]),
     [crd(WIDGETS, G)], False, ["CRD(s) " + GADGETS]),
    ("e3. both unmet, both named", comp(requiresApiGroups=["nope.example.io"], requiresKinds=[GADGETS]),
     [], False, ["API group(s) nope.example.io and CRD(s) " + GADGETS]),
    ("e4. both met", comp(requiresApiGroups=[G], requiresKinds=[WIDGETS]),
     [crd(WIDGETS, G)], True, []),
    ("k. group-only reason text is unchanged", comp(requiresApiGroups=["nope.example.io"]),
     [], False, ["withheld: this component requires API group(s) nope.example.io, which the cluster does not serve"]),
]

PROBE = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
    "{{- range $i, $case := .Values.cases }}\n"
    '  emit{{ $i }}: {{ (include "inst.emitDecision" (list $ $case.c (list $case.c) $case.crds)) | quote }}\n'
    '  why{{ $i }}: {{ (include "inst.withheldReason" (list $ $case.c (list $case.c) $case.crds)) | quote }}\n'
    "{{- end }}\n"
)


def render(helpers_text):
    work = Path(tempfile.mkdtemp(prefix="reqkinds-"))
    try:
        chart = work / "probe"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: probe\nversion: 0.0.0\n")
        (chart / "templates" / "_helpers.tpl").write_text(helpers_text)
        (chart / "templates" / "probe.yaml").write_text(PROBE)
        (chart / "values.yaml").write_text("cases: []\nfeatures: {}\nnamespaces:\n  krateo: krateo-system\n")
        vals = work / "cases.yaml"
        vals.write_text(yaml.safe_dump({"cases": [
            {"c": c, "crds": [own()] + extra} for _l, c, extra, _e, _s in CASES]}))
        p = subprocess.run(["helm", "template", "probe", str(chart), "-f", str(vals)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return {"__error__": p.stderr.strip()[:1500]}
        doc = next(d for d in yaml.safe_load_all(p.stdout)
                   if isinstance(d, dict) and d.get("kind") == "ConfigMap")
        return doc.get("data") or {}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def judge(data):
    bad = []
    for i, (label, _c, _x, want_emit, subs) in enumerate(CASES):
        emitted = bool(data.get(f"emit{i}", "").strip())
        why = data.get(f"why{i}", "")
        probs = []
        if emitted != want_emit:
            probs.append(f"emitted={emitted}, expected {want_emit}")
        if not want_emit:
            for s in subs:
                if s not in why:
                    probs.append(f"reason lacks {s!r}: {why[:160]!r}")
        print(f"  {'FAIL' if probs else 'PASS'}  {label}")
        bad += [f"{label}: {p}" for p in probs]
    return bad


# ---- values merge: tighten-only (g, h, i, j) -------------------------------------------------
PIN = {"components": [{"name": "pinned", "kind": "Probe", "version": "0.1.0", "deps": [],
                       "requiresApiGroups": ["pin.example.io"],
                       "requiresKinds": [f"pinned.{G}"]}]}
MERGE_PROBE = (
    "{{- $c := (index (include \"inst.componentsYaml\" . | fromYaml).components 0) -}}\n"
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
    "  groups: {{ $c.requiresApiGroups | default list | toJson | quote }}\n"
    "  kinds: {{ $c.requiresKinds | default list | toJson | quote }}\n"
    "  emit: {{ include \"inst.emitDecision\" (list . $c (list $c) .Values.crds) | quote }}\n"
    "  why: {{ include \"inst.withheldReason\" (list . $c (list $c) .Values.crds) | quote }}\n"
)
PIN_CRDS = [own(), crd(f"pinned.{G}", G), crd("a.pin.example.io", "pin.example.io")]
# (label, values entry, crds, expect groups, expect kinds, expect emitted, reason substring)
MERGE_CASES = [
    ("g. values ADD a kind: pin U values, withheld while the added CRD is absent",
     {"name": "pinned", "requiresKinds": [f"added.{G}"]}, PIN_CRDS,
     ["pin.example.io"], sorted([f"added.{G}", f"pinned.{G}"]), False, f"CRD(s) added.{G}"),
    ("g2. the added CRD served -> emitted",
     {"name": "pinned", "requiresKinds": [f"added.{G}"]}, PIN_CRDS + [crd(f"added.{G}", G)],
     ["pin.example.io"], sorted([f"added.{G}", f"pinned.{G}"]), True, ""),
    ("h. values [] / [] keep the pin's lists (not loosened)",
     {"name": "pinned", "requiresApiGroups": [], "requiresKinds": []}, [own()],
     ["pin.example.io"], [f"pinned.{G}"], False, "API group(s) pin.example.io and CRD(s) pinned." + G),
    ("h2. values null / absent keep the pin's lists",
     {"name": "pinned", "requiresApiGroups": None}, [own()],
     ["pin.example.io"], [f"pinned.{G}"], False, ""),
    ("i. values repeating a pin entry add no duplicate",
     {"name": "pinned", "requiresKinds": [f"pinned.{G}"], "requiresApiGroups": ["pin.example.io"]},
     PIN_CRDS, ["pin.example.io"], [f"pinned.{G}"], True, ""),
]


def render_merge(helpers_text, entry, crds):
    work = Path(tempfile.mkdtemp(prefix="reqkinds-m-"))
    try:
        chart = work / "probe"
        (chart / "templates").mkdir(parents=True)
        (chart / "files").mkdir()
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: probe\nversion: 0.0.0\n")
        (chart / "templates" / "_helpers.tpl").write_text(helpers_text)
        (chart / "templates" / "probe.yaml").write_text(MERGE_PROBE)
        (chart / "files" / "component-pins.min.yaml").write_text(yaml.safe_dump(PIN))
        (chart / "values.yaml").write_text("features: {}\nnamespaces:\n  krateo: krateo-system\n")
        vals = work / "v.yaml"
        vals.write_text(yaml.safe_dump({"components": [entry], "crds": crds}))
        p = subprocess.run(["helm", "template", "probe", str(chart), "-f", str(vals)],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return {"__error__": p.stderr.strip()[:1500]}
        doc = next(d for d in yaml.safe_load_all(p.stdout)
                   if isinstance(d, dict) and d.get("kind") == "ConfigMap")
        return doc.get("data") or {}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def judge_merge(helpers_text, quiet=False):
    import json
    bad = []
    for label, entry, crds, eg, ek, want_emit, sub in MERGE_CASES:
        d = render_merge(helpers_text, entry, crds)
        if "__error__" in d:
            bad.append(f"{label}: render failed: {d['__error__']}")
            continue
        probs = []
        if json.loads(d["groups"]) != eg:
            probs.append(f"groups {d['groups']} != {eg}")
        if json.loads(d["kinds"]) != ek:
            probs.append(f"kinds {d['kinds']} != {ek}")
        if bool(d["emit"].strip()) != want_emit:
            probs.append(f"emitted={bool(d['emit'].strip())}, expected {want_emit}")
        if sub and not want_emit and sub not in d["why"]:
            probs.append(f"reason lacks {sub!r}: {d['why'][:160]!r}")
        if not quiet:
            print(f"  {'FAIL' if probs else 'PASS'}  {label}")
        bad += [f"{label}: {p}" for p in probs]
    return bad


def main() -> int:
    if not HELPERS.is_file():
        print(f"::error::{HELPERS} not found -- run from the repo root")
        return 1
    helpers = HELPERS.read_text()
    for name in ("inst.requiresKinds", "inst.unmetKinds"):
        if f'define "{name}"' not in helpers:
            print(f"::error::_helpers.tpl no longer defines {name}")
            return 1
    data = render(helpers)
    if "__error__" in data:
        print("::error::probe render failed -- the gate cannot vouch for a helper it could not run")
        print(data["__error__"])
        return 1
    if sum(1 for k in data if k.startswith("emit")) != len(CASES):
        print(f"::error::expected {len(CASES)} cases, got {len(data) // 2}")
        return 1
    failures = judge(data)

    mutant = helpers.replace(
        '(eq (include "inst.requiresKinds" (list $c.requiresKinds $allCRDs)) "true")', '"true"', 1)
    if mutant == helpers:
        failures.append("could not construct the mutant: the kinds gate no longer appears in "
                        "inst.emitDecision in the expected shape. Update this gate.")
    else:
        m = render(mutant)
        if "__error__" in m:
            failures.append("the mutant did not render, so the self-check is inconclusive")
        else:
            import io, contextlib
            with contextlib.redirect_stdout(io.StringIO()):
                caught = judge(m)
            if not caught:
                failures.append("MUTANT NOT CAUGHT: with the kinds gate removed from inst.emitDecision "
                                "every case still passed. This gate cannot detect the regression.")
            else:
                print("  PASS  self-check: a mutant without the kinds gate IS caught")

    failures += judge_merge(helpers)
    # (j) a replace-instead-of-union mutant must be caught by (h)
    umut = helpers.replace(
        '{{- $_ := set $c $tk (concat (index $c $tk | default list) $tv | uniq | sortAlpha) -}}',
        '{{- $_ := set $c $tk $tv -}}', 1)
    if umut == helpers:
        failures.append("could not construct the union mutant: the union line moved. Update this gate.")
    elif not judge_merge(umut, quiet=True):
        failures.append("UNION MUTANT NOT CAUGHT: replacing instead of unioning passed every merge case.")
    else:
        print("  PASS  self-check: a replace-instead-of-union mutant IS caught")

    if failures:
        print("::error::requiresKinds gate failed:")
        for f in failures:
            print("  " + f)
        return 1
    print(f"\nrequires-kinds gate: OK -- {len(CASES)} + {len(MERGE_CASES)} cases and both mutants are caught.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
