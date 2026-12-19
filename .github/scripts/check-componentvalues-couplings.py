#!/usr/bin/env python3
"""Refuse a values file where two componentValues leaves that must hold the same string disagree.

WHY IT EXISTS. portal and dashboard-page each build the same per-user layout ConfigMap path from
their OWN `layout.namespace`. Both templates also collapse HTTP 403 and 404 into one "disabled"
state, so a mismatch is observationally identical to the legitimate "nothing provisions layouts
yet" state, and a person's layout save PATCHes a ConfigMap they hold no Role on and fails with no
signal. Nothing observable distinguishes the broken configuration from a supported one, so the
constraint has to be enforced here. See .github/componentvalues-couplings.yaml for the claim, the
rule and the evidence. Today the two leaves agree only because neither is settable; the schema
widening that makes portal.layout.namespace settable is what makes a mismatch expressible.

WHAT IT DOES. For every file matched by the declaration's `sources` that carries componentValues,
for every declared coupling, it resolves each leaf (the file's value, else the schema `default`,
else UNSET) and classifies the (file, coupling) pair as exactly one of:
    unset-agree  every leaf unset
    set-agree    every leaf set to the same string
    VIOLATED     values differ, or some set and some unset
The classes must sum to the pairs checked; the output prints every count.

FAILS CLOSED. A missing or unparseable declaration, schema or source file, a source pattern that
matches nothing, a coupling with fewer than two leaves, a leaf whose component is not in the
schema, or zero pairs checked is a refusal, never "0 violations".

    python3 .github/scripts/check-componentvalues-couplings.py              check this repo
    python3 .github/scripts/check-componentvalues-couplings.py --root DIR   check another tree
    python3 .github/scripts/check-componentvalues-couplings.py --self-test  fixtures; it must detect
"""
import glob
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr

import yaml

DECL = ".github/componentvalues-couplings.yaml"
SCHEMA = "chart/values.schema.json"
FIXTURE_VALUES = "chart/values.yaml"
UNSET = object()


class Refusal(Exception):
    pass


def load_yaml_docs(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return [d for d in yaml.safe_load_all(fh) if d is not None]
    except (OSError, yaml.YAMLError) as e:
        raise Refusal(f"cannot read {path}: {e}")


def load_declaration(root):
    docs = load_yaml_docs(os.path.join(root, DECL))
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise Refusal(f"{DECL} must be one YAML mapping")
    decl = docs[0]
    couplings = decl.get("couplings")
    sources = decl.get("sources")
    if not isinstance(couplings, list) or not couplings:
        raise Refusal(f"{DECL} declares no couplings -- nothing to check, which is a mistake")
    if not isinstance(sources, list) or not sources:
        raise Refusal(f"{DECL} declares no sources")
    for c in couplings:
        leaves = c.get("leaves") if isinstance(c, dict) else None
        if not c.get("name") or not isinstance(leaves, list) or len(leaves) < 2:
            raise Refusal(f"coupling {c!r}: needs a name and at least 2 leaves")
        for leaf in leaves:
            if not isinstance(leaf, str) or leaf.count(".") < 1:
                raise Refusal(f"coupling {c['name']!r}: leaf {leaf!r} is not <component>.<path>")
    return couplings, sources


def load_schema(root):
    try:
        with open(os.path.join(root, SCHEMA), encoding="utf-8") as fh:
            s = json.load(fh)
        return s["properties"]["componentValues"]["properties"]
    except (OSError, ValueError, KeyError) as e:
        raise Refusal(f"cannot read componentValues schema from {SCHEMA}: {e}")


def walk(tree, parts):
    cur = tree
    for p in parts:
        if not isinstance(cur, dict) or p not in cur:
            return UNSET
        cur = cur[p]
    return cur


def schema_default(cv_schema, leaf):
    """The schema `default` for a leaf, or UNSET. Looks at the leaf itself and at the nearest
    ancestor object default that contains it; an undeclared leaf has no default."""
    comp, *path = leaf.split(".")
    if comp not in cv_schema:
        raise Refusal(f"leaf {leaf!r}: component {comp!r} is not in {SCHEMA} componentValues "
                      f"(a typo'd component would make the coupling vacuous)")
    node = cv_schema[comp]
    for i, p in enumerate(path):
        if "default" in node:
            d = walk(node["default"], path[i:])
            if d is not UNSET:
                return d
        node = (node.get("properties") or {}).get(p)
        if node is None:
            return UNSET
    return node.get("default", UNSET)


def declared(cv_schema, leaf):
    comp, *path = leaf.split(".")
    node = cv_schema.get(comp)
    for p in path:
        node = ((node or {}).get("properties") or {}).get(p)
    return node is not None


def classify(cv, coupling, cv_schema):
    """-> (class, detail). cv is a file's componentValues mapping."""
    resolved = []
    for leaf in coupling["leaves"]:
        comp, *path = leaf.split(".")
        v = walk((cv or {}).get(comp), path)
        origin = "file"
        if v is UNSET:
            v = schema_default(cv_schema, leaf)
            origin = "schema default"
        resolved.append((leaf, v, origin))
    unset = [r for r in resolved if r[1] is UNSET]
    if len(unset) == len(resolved):
        return "unset-agree", ""
    show = ", ".join(f"{l}={'<unset: chart default>' if v is UNSET else repr(v)}"
                     for l, v, _ in resolved)
    if unset:
        return "VIOLATED", f"some set and some unset: {show}"
    if len({json.dumps(v, sort_keys=True) for _, v, _ in resolved}) > 1:
        return "VIOLATED", f"values differ: {show}"
    return "set-agree", ""


def run(root):
    couplings, patterns = load_declaration(root)
    cv_schema = load_schema(root)
    for c in couplings:
        for leaf in c["leaves"]:
            schema_default(cv_schema, leaf)  # raises on an unknown component
    files = []
    for pat in patterns:
        hits = sorted(glob.glob(os.path.join(root, pat)))
        if not hits:
            raise Refusal(f"source pattern {pat!r} matches no file under {root}")
        files += [h for h in hits if h not in files]
    counts = {"unset-agree": 0, "set-agree": 0, "VIOLATED": 0}
    carrying, findings = 0, []
    for f in files:
        rel = os.path.relpath(f, root)
        cvs = [d["componentValues"] for d in load_yaml_docs(f)
               if isinstance(d, dict) and isinstance(d.get("componentValues"), dict)]
        if not cvs:
            continue
        carrying += 1
        for cv in cvs:
            for c in couplings:
                cls, detail = classify(cv, c, cv_schema)
                counts[cls] += 1
                if cls == "VIOLATED":
                    findings.append((rel, c, detail))
    pairs = sum(counts.values())
    if carrying == 0 or pairs == 0:
        raise Refusal(f"{len(files)} file(s) matched but none carries componentValues: "
                      f"0 pairs checked would read as a pass")
    undeclared = [l for c in couplings for l in c["leaves"] if not declared(cv_schema, l)]
    print(f"{len(couplings)} coupling(s), {len(files)} file(s) matched, {carrying} carry "
          f"componentValues, {pairs} (file, coupling) pair(s) checked = "
          f"{counts['unset-agree']} unset-agree + {counts['set-agree']} set-agree + "
          f"{counts['VIOLATED']} VIOLATED")
    if undeclared:
        print(f"note: {len(undeclared)} leaf(s) not yet declared in {SCHEMA}: {undeclared}")
    if not findings:
        print("ok: no coupling violated")
        return 0
    for rel, c, detail in findings:
        print(f"::error file={rel}::coupling {c['name']!r} violated: {detail}")
        print(f"\n  {rel}: {c['name']}\n    {detail}\n    why: {' '.join(str(c.get('reason', '')).split())}\n"
              f"    fix: set every one of {c['leaves']} to the same string, or unset all of them.")
    print(f"\nREFUSED: {len(findings)} violation(s). See {DECL}.")
    return 1


def run_captured(root):
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        try:
            rc = run(root)
        except Refusal as e:
            print(f"::error::check-componentvalues-couplings: {e}")
            rc = 2
    return rc, buf.getvalue()


def main_run(root):
    try:
        return run(root)
    except Refusal as e:
        print(f"::error::check-componentvalues-couplings: REFUSED (fail closed): {e}",
              file=sys.stderr)
        return 2


def self_test():
    real = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    couplings, _ = load_declaration(real)
    cv_schema = load_schema(real)
    ok = True

    def check(label, cond):
        nonlocal ok
        print(f"{'ok  ' if cond else 'FAIL'}  {label}")
        ok &= bool(cond)

    # Cases are built from the REAL declaration's first coupling, so the control sits at the
    # comparison this gate guards rather than at a synthetic pair.
    c = couplings[0]
    a, b = c["leaves"][0], c["leaves"][1]

    def cvof(**leaves):
        out = {}
        for leaf, val in leaves.items():
            leaf = leaf.replace("__", ".")
            comp, *path = leaf.split(".")
            node = out.setdefault(comp, {})
            for p in path[:-1]:
                node = node.setdefault(p, {})
            node[path[-1]] = val
        return out

    def cls(cv):
        return classify(cv, c, cv_schema)[0]

    check(f"both unset ({a}, {b}) -> unset-agree", cls({}) == "unset-agree")
    check("both set equal -> set-agree", cls(cvof(**{a.replace('.', '__'): "ns1", b.replace('.', '__'): "ns1"})) == "set-agree")
    check("both set, differ -> VIOLATED", cls(cvof(**{a.replace('.', '__'): "ns1", b.replace('.', '__'): "ns2"})) == "VIOLATED")
    check("case differs -> VIOLATED", cls(cvof(**{a.replace('.', '__'): "ns", b.replace('.', '__'): "NS"})) == "VIOLATED")
    check("only first set -> VIOLATED", cls(cvof(**{a.replace('.', '__'): "ns1"})) == "VIOLATED")
    check("only second set -> VIOLATED", cls(cvof(**{b.replace('.', '__'): "ns1"})) == "VIOLATED")
    # a schema default fills an unset leaf: set one side to X, give the other a schema default Y
    fake = {k: v for k, v in cv_schema.items()}
    comp_b, *path_b = b.split(".")
    node = {"type": "string", "default": "dflt"}
    for p in reversed(path_b):
        node = {"type": "object", "properties": {p: node}}
    fake[comp_b] = node
    check("schema default counts as the unset side's value",
          classify(cvof(**{a.replace('.', '__'): "ns1"}), c, fake)[0] == "VIOLATED"
          and classify(cvof(**{a.replace('.', '__'): "dflt"}), c, fake)[0] == "set-agree")
    check("typo'd component refused", _raises(lambda: schema_default(cv_schema, "nosuch.layout.namespace")))

    # End to end through run(): a tree copied from the real declaration and schema, one fixture
    # values file per case, exit code taken from run() and not from a pipe.
    def tree(values_text, sources=None):
        d = tempfile.mkdtemp(prefix="cvcouple-")
        for rel in (DECL, SCHEMA):
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            with open(os.path.join(real, rel), encoding="utf-8") as src, \
                    open(os.path.join(d, rel), "w", encoding="utf-8") as dst:
                dst.write(src.read())
        if sources is not None:
            p = os.path.join(d, DECL)
            decl = yaml.safe_load(open(p, encoding="utf-8"))
            decl["sources"] = sources
            yaml.safe_dump(decl, open(p, "w", encoding="utf-8"))
        target = os.path.join(d, FIXTURE_VALUES)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if values_text is not None:
            open(target, "w", encoding="utf-8").write(values_text)
        return d

    ca, cb = a.split(".", 1), b.split(".", 1)
    def vals(pairs):
        lines = ["componentValues:"]
        for leaf, val in pairs:
            comp, *path = leaf.split(".")
            lines.append(f"  {comp}:")
            for i, p in enumerate(path[:-1]):
                lines.append("  " * (i + 2) + f"{p}:")
            lines.append("  " * (len(path) + 1) + f"{path[-1]}: {val}")
        return "\n".join(lines) + "\n"

    S = ["chart/values.yaml"]
    rc, out = run_captured(tree(vals([(a, "ns1"), (b, "ns2")]), S))
    check(f"fixture mismatch -> exit {rc} (want 1), names the coupling",
          rc == 1 and c["name"] in out and "1 VIOLATED" in out)
    rc, out = run_captured(tree(vals([(a, "ns1")]), S))
    check(f"fixture one-side-only -> exit {rc} (want 1)", rc == 1 and "some set and some unset" in out)
    rc, out = run_captured(tree(vals([(a, "ns1"), (b, "ns1")]), S))
    check(f"fixture agreement -> exit {rc} (want 0), 1 set-agree", rc == 0 and "1 set-agree" in out)
    rc, out = run_captured(tree("componentValues:\n  authn:\n    replicaCount: 1\n", S))
    check(f"fixture both unset -> exit {rc} (want 0), 1 unset-agree", rc == 0 and "1 unset-agree" in out)
    rc, _ = run_captured(tree(None, S))
    check(f"missing source file fails closed -> exit {rc} (want 2)", rc == 2)
    rc, _ = run_captured(tree("replicaCount: 1\n", S))
    check(f"no file carries componentValues -> exit {rc} (want 2, not a pass)", rc == 2)
    rc, _ = run_captured(tree("componentValues: {}\n", ["nosuchdir/*.yaml"]))
    check(f"source pattern matching nothing -> exit {rc} (want 2)", rc == 2)

    rc, out = run_captured(real)
    check(f"real tree -> exit {rc} (want 0)", rc == 0)
    print(out.strip().splitlines()[0] if out.strip() else "(no output)")
    return 0 if ok else 1


def _raises(fn):
    try:
        fn()
    except Refusal:
        return True
    return False


def main():
    args = _parse_args(sys.argv[1:])
    if args.self_test:
        return self_test()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if args.root is not None:
        root = os.path.abspath(args.root)
    return main_run(root)


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-componentvalues-couplings.py", allow_abbrev=False,
                                 description='componentvalues-couplings gate. With no arguments, runs the gate against this checkout.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--root", metavar="DIR", help="run the gate against the tree rooted at DIR instead of this checkout")
    return ap.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
