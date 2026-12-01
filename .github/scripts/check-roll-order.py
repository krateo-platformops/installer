#!/usr/bin/env python3
"""Gate: .github/roll-order.yaml must declare, per constraint, whether anything enforces it.

WHY. installer#1095 collected roll-order constraints that lived in seven message threads. A file
that mixes enforced rules with aspirational ones is worse than prose, because a reader assumes
everything in it is checked. So each entry says `mechanised` or `prose-only`, and THIS gate makes
the claim checkable: a mechanised entry whose check is missing, or exists but no workflow runs,
fails the build. A mechanised claim cannot outlive its check.

WHAT IS ASSERTED, per entry: id, constraint, enforcement present and non-empty; enforcement is
one of the two values; ids are unique; the file has no duplicate YAML keys at any depth (PyYAML's
safe_load silently keeps the last one); mechanised needs `checked_by`, naming a file under
.github/scripts/ that EXISTS and whose basename appears in some .github/workflows/*.yaml;
prose-only needs `why_not_mechanised` and must NOT carry `checked_by`; `known_gap` is allowed on
prose-only entries only. Unknown keys are refused so a typo is not a silent no-op.

NOT ASSERTED: that the named script is sufficient for the constraint. That is the script's own
self-test. This proves the check exists and is run, not that it is right.

Usage: check-roll-order.py [--file PATH] | --self-test
"""
import argparse
import pathlib
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT = ROOT / ".github" / "roll-order.yaml"
ENFORCEMENTS = ("mechanised", "prose-only")
REQUIRED = ("id", "constraint", "enforcement")
ALLOWED = set(REQUIRED) | {"checked_by", "why_not_mechanised", "known_gap"}
SCRIPTS_PREFIX = ".github/scripts/"


class _Loader(yaml.SafeLoader):
    pass


def _no_dupes(loader, node, deep=False):
    seen = set()
    for k, _ in node.value:
        key = loader.construct_object(k, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", k.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dupes)


def nonempty(v):
    return isinstance(v, str) and v.strip() != ""


def validate(text, root):
    """Return (errors, mechanised_count, prose_count). Pure over `text` and the tree at `root`."""
    try:
        doc = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        return [f"unparseable YAML: {e}"], 0, 0
    if not isinstance(doc, dict) or not isinstance(doc.get("constraints"), list) or not doc["constraints"]:
        return ["top level must be a mapping with a non-empty `constraints` list"], 0, 0
    wf_text = "\n".join(p.read_text() for p in sorted((root / ".github" / "workflows").glob("*.y*ml"))) \
        if (root / ".github" / "workflows").is_dir() else ""
    errs, ids, mech, prose = [], set(), 0, 0
    for i, e in enumerate(doc["constraints"]):
        if not isinstance(e, dict):
            errs.append(f"entry #{i}: not a mapping")
            continue
        name = e.get("id") if nonempty(e.get("id")) else f"#{i}"
        for f in REQUIRED:
            if not nonempty(e.get(f)):
                errs.append(f"{name}: missing or empty `{f}`")
        for k in e:
            if k not in ALLOWED:
                errs.append(f"{name}: unknown field `{k}`")
        if nonempty(e.get("id")):
            if e["id"] in ids:
                errs.append(f"{name}: duplicate id")
            ids.add(e["id"])
        enf = e.get("enforcement")
        if nonempty(enf) and enf not in ENFORCEMENTS:
            errs.append(f"{name}: unknown enforcement {enf!r} (want one of {', '.join(ENFORCEMENTS)})")
        if enf == "mechanised":
            mech += 1
            cb = e.get("checked_by")
            if not nonempty(cb):
                errs.append(f"{name}: mechanised but no `checked_by`")
            elif not cb.startswith(SCRIPTS_PREFIX):
                errs.append(f"{name}: checked_by {cb!r} must be under {SCRIPTS_PREFIX}")
            elif not (root / cb).is_file():
                errs.append(f"{name}: mechanised but checked_by {cb!r} does not exist on disk")
            elif pathlib.PurePosixPath(cb).name not in wf_text:
                errs.append(f"{name}: checked_by {cb!r} exists but no .github/workflows file runs it")
            if "why_not_mechanised" in e or "known_gap" in e:
                errs.append(f"{name}: mechanised entry must not carry why_not_mechanised/known_gap")
        elif enf == "prose-only":
            prose += 1
            if not nonempty(e.get("why_not_mechanised")):
                errs.append(f"{name}: prose-only but no `why_not_mechanised`")
            if "checked_by" in e:
                errs.append(f"{name}: prose-only must not carry `checked_by` (it would claim a check)")
            if "known_gap" in e and not nonempty(e["known_gap"]):
                errs.append(f"{name}: empty `known_gap`")
    return errs, mech, prose


GOOD = """constraints:
  - id: a
    constraint: c
    enforcement: mechanised
    checked_by: .github/scripts/real.py
  - id: b
    constraint: c
    enforcement: prose-only
    why_not_mechanised: w
    known_gap: g
"""


def _tree(td, script=True, wired=True):
    r = pathlib.Path(td)
    (r / ".github" / "scripts").mkdir(parents=True)
    (r / ".github" / "workflows").mkdir(parents=True)
    if script:
        (r / ".github/scripts/real.py").write_text("")
    (r / ".github/workflows/w.yaml").write_text("run: python3 .github/scripts/real.py\n" if wired else "run: true\n")
    return r


def self_test():
    cases = [  # (name, text, tree kwargs, expect substring or None)
        ("good file passes", GOOD, {}, None),
        ("unparseable YAML", "constraints: [\n", {}, "unparseable"),
        ("duplicate YAML key", GOOD.replace("    constraint: c\n    enforcement: prose-only",
                                           "    constraint: c\n    constraint: d\n    enforcement: prose-only"), {}, "duplicate key"),
        ("no constraints list", "x: 1\n", {}, "non-empty `constraints`"),
        ("missing field (constraint)", GOOD.replace("  - id: b\n    constraint: c\n", "  - id: b\n"), {}, "missing or empty `constraint`"),
        ("missing enforcement", GOOD.replace("    enforcement: prose-only\n", ""), {}, "missing or empty `enforcement`"),
        ("unknown enforcement value", GOOD.replace("prose-only", "aspirational"), {}, "unknown enforcement"),
        ("duplicate id", GOOD.replace("id: b", "id: a"), {}, "duplicate id"),
        ("unknown field", GOOD.replace("    known_gap: g\n", "    known_gap: g\n    chekced_by: x\n"), {}, "unknown field"),
        ("mechanised without checked_by", GOOD.replace("    checked_by: .github/scripts/real.py\n", ""), {}, "no `checked_by`"),
        ("mechanised, checked_by names a MISSING script", GOOD.replace("real.py", "ghost.py"), {}, "does not exist on disk"),
        ("mechanised, script exists but no workflow runs it", GOOD, {"wired": False}, "no .github/workflows file runs it"),
        ("mechanised, checked_by outside .github/scripts", GOOD.replace(".github/scripts/real.py", "README.md"), {}, "must be under"),
        ("prose-only without why_not_mechanised", GOOD.replace("    why_not_mechanised: w\n", ""), {}, "no `why_not_mechanised`"),
        ("prose-only claiming a checked_by", GOOD.replace("    known_gap: g\n", "    checked_by: .github/scripts/real.py\n"), {}, "must not carry `checked_by`"),
    ]
    fails = 0
    for name, text, kw, want in cases:
        with tempfile.TemporaryDirectory() as td:
            errs, _, _ = validate(text, _tree(td, **kw))
        ok = (not errs) if want is None else any(want in x for x in errs)
        print(f"  {'ok  ' if ok else 'FAIL'} {name}" + ("" if want is None else f"  -> refused: {want!r}"))
        fails += not ok
    with tempfile.TemporaryDirectory() as td:
        _, m, p = validate(GOOD, _tree(td))
    ok = (m, p) == (1, 1)
    print(f"  {'ok  ' if ok else 'FAIL'} counts are 1 mechanised / 1 prose-only (got {m}/{p})")
    fails += not ok
    print(f"{len(cases) + 1} cases, {fails} failed")
    return 1 if fails else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=str(DEFAULT))
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    p = pathlib.Path(a.file)
    if not p.is_file():
        print(f"FAIL: {p} not found")
        return 1
    errs, m, pr = validate(p.read_text(), ROOT)
    for e in errs:
        print(f"FAIL: {e}")
    print(f"{m} mechanised, {pr} prose-only, {len(errs)} error(s)")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
