#!/usr/bin/env python3
"""CI guard: an `image` default's `tag` in the installer schema must EQUAL the component's pinned version.

THE DEFECT. componentValues.cmp-usage-collector declares `image` with a DEFAULT that carries a literal
tag. The chart makes `image` root-required with `tag` required inside it (minLength 1), crdgen keeps
`required` in the composition CRD, and the CR is built from componentValues -- never from the chart's
own values.yaml -- so the tag cannot be dropped from the default and cannot be blank. It is therefore a
HAND-KEPT COPY of the chart version. Nothing compared it to the pin. A pin bump that left it behind
(0.5.0 under a 0.6.0 pin) would have rendered the OLD image under the NEW chart, with every other gate
green: the CR validates, the chart renders, the pod runs.

WHAT THIS ASSERTS. For every `componentValues.<name>` node, at ANY depth, a property called `image`
whose `default` is an object carrying a `tag`: that tag must equal the version of the pin named
<name> in chart/files/component-pins.yaml.

THE COMPONENT LIST IS DERIVED, never written out. A literal list goes stale on every release and
nothing notices; walking the schema covers a future component that acquires such a default.

REFUSED, each named: a stale tag; a tag with NO matching pin (a rename or removal must not leave a
default that silently compares to nothing); a pin name that appears twice with different versions.
SKIPPED, not failed: a node with no `image` default, or a default with no `tag`.

FAIL-CLOSED. Fewer than MIN_NODES componentValues nodes scanned, or fewer than MIN_PINS pins parsed,
means the parse went stale, not that the fleet shrank. Finding ZERO matching defaults is legitimate
(the last one may be removed) and is reported, not failed: the floor is on what was SCANNED.

NOT ASSERTED: that the tag is pullable (check-pin-ci), or that a chart without a tag default is
right. Presence of a `default` on a root-required key is hack/chart-root-schema-gate.py's subject and
says nothing about whether it is correct.

USAGE  check-image-default-tag-equals-pin.py [--schema FILE] [--pins FILE] | --self-test
"""
import argparse
import json
import pathlib
import sys

import yaml

SCHEMA = pathlib.Path("chart/values.schema.json")
PINS = pathlib.Path("chart/files/component-pins.yaml")
MIN_NODES = 50   # componentValues nodes scanned; ~110 on 2026-12. Raise as it grows, never lower to pass.
MIN_PINS = 80


def find_image_defaults(node, path, out):
    """Collect (path, tag) for every `image` property whose default is an object with a `tag`."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            img = props.get("image")
            if isinstance(img, dict):
                d = img.get("default")
                if isinstance(d, dict) and "tag" in d:
                    out.append((path + ["image"], d["tag"]))
        for k, v in node.items():
            find_image_defaults(v, path + [k], out)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            find_image_defaults(v, path + [str(i)], out)


def pin_versions(items):
    d = {}
    for c in items:
        if isinstance(c, dict) and c.get("name") and c.get("version") is not None:
            d.setdefault(c["name"], []).append(str(c["version"]))
    return d


def load_pins(text):
    d = yaml.safe_load(text)
    items = d if isinstance(d, list) else (d.get("components") or d.get("pins") or [])
    return items


def evaluate(schema, items):
    """Return (problems, scanned_nodes, instances). Pure; the self-test drives it directly."""
    cv = (((schema.get("properties") or {}).get("componentValues") or {}).get("properties") or {})
    pins = pin_versions(items)
    problems, instances = [], 0
    for name, node in cv.items():
        found = []
        find_image_defaults(node, [], found)
        for path, tag in found:
            instances += 1
            where = "componentValues.%s (%s)" % (name, "/".join(path))
            vs = pins.get(name)
            if not vs:
                problems.append("%s carries image default tag %r but there is NO pin named %r" % (where, tag, name))
            elif len(set(vs)) > 1:
                problems.append("%s: pin %r appears with different versions %s, so the tag %r has no single version to equal" % (where, name, sorted(set(vs)), tag))
            elif str(tag) != vs[0]:
                problems.append("%s carries image default tag %r but %r is pinned at %s" % (where, tag, name, vs[0]))
    return problems, len(cv), instances


def run(schema_path, pins_path):
    if not schema_path.is_file() or not pins_path.is_file():
        print("::error::%s or %s not found -- run from the repo root" % (schema_path, pins_path))
        return 1
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    items = load_pins(pins_path.read_text(encoding="utf-8"))
    problems, nodes, inst = evaluate(schema, items)
    print("  componentValues nodes scanned: %d; pins parsed: %d; image defaults with a tag: %d" % (nodes, len(items), inst))
    if nodes < MIN_NODES or len(items) < MIN_PINS:
        print("::error::scanned %d node(s) / %d pin(s), floors are %d / %d. The parse went stale or a file was "
              "truncated; a gate that inspects nothing must FAIL." % (nodes, len(items), MIN_NODES, MIN_PINS))
        return 1
    if problems:
        print("::error::%d image default tag(s) disagree with the pins:" % len(problems))
        for p in problems:
            print("::error::  " + p)
        print("::error::The tag is a hand-kept copy of the chart version (it cannot be dropped or blanked: the "
              "chart requires it). Move it in the same PR as the pin.")
        return 1
    print("check-image-default-tag-equals-pin: OK -- %d image default(s) with a tag, all equal to their pin" % inst)
    return 0


def self_test():
    def schema(n_filler, **comps):
        cv = {"f%d" % i: {"type": "object"} for i in range(n_filler)}
        cv.update(comps)
        return {"properties": {"componentValues": {"properties": cv}}}

    def node(tag=None, nested=False, has_default=True):
        img = {"type": "object"}
        if has_default:
            img["default"] = {"repository": "r"} if tag is None else {"repository": "r", "tag": tag}
        n = {"type": "object", "properties": {"image": img}}
        return {"type": "object", "properties": {"deep": n}} if nested else n

    pin = lambda n, v: {"name": n, "version": v}
    bad = 0

    def case(label, want_problems, got, must_name=None):
        nonlocal bad
        ok = (len(got) == want_problems) and (must_name is None or any(must_name in g for g in got))
        bad += 0 if ok else 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "   <-- got %r" % (got,)))

    case("a matching tag passes", 0, evaluate(schema(0, a=node("1.2.3")), [pin("a", "1.2.3")])[0])
    case("a stale tag fails and NAMES the component", 1, evaluate(schema(0, a=node("1.2.2")), [pin("a", "1.2.3")])[0], "componentValues.a")
    case("the stale tag and the pin are both printed", 1, evaluate(schema(0, a=node("0.5.0")), [pin("a", "0.6.0")])[0], "'0.5.0' but 'a' is pinned at 0.6.0")
    case("a component with NO image default is skipped, not failed", 0, evaluate(schema(0, a=node(has_default=False)), [pin("a", "1.2.3")])[0])
    case("an image default with NO tag is skipped", 0, evaluate(schema(0, a=node(None)), [pin("a", "1.2.3")])[0])
    case("a tag with NO matching pin fails, not passes silently", 1, evaluate(schema(0, a=node("1.2.3")), [pin("b", "1.2.3")])[0], "NO pin named 'a'")
    case("a DEEPLY nested image default is found (derived, not path-hardcoded)", 1, evaluate(schema(0, a=node("1.0.0", nested=True)), [pin("a", "2.0.0")])[0], "deep/image")
    case("a blank tag fails against any pin", 1, evaluate(schema(0, a=node("")), [pin("a", "1.2.3")])[0])
    case("a pin listed twice with different versions fails", 1, evaluate(schema(0, a=node("1.2.3")), [pin("a", "1.2.3"), pin("a", "1.2.4")])[0], "different versions")
    case("TWO components, one stale: exactly the stale one is named", 1,
         evaluate(schema(0, a=node("1.0.0"), b=node("2.0.0")), [pin("a", "1.0.0"), pin("b", "2.0.1")])[0], "componentValues.b")
    case("a future component that acquires a default is covered with no list edit", 1,
         evaluate(schema(0, brand_new=node("9.9.9")), [pin("brand_new", "9.9.8")])[0], "brand_new")

    # fail-closed floors, through run() on temp files
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "s.json").write_text(json.dumps(schema(2, a=node("1.0.0"))))
        (d / "p.yaml").write_text(yaml.safe_dump([pin("a", "1.0.0")]))
        rc = run(d / "s.json", d / "p.yaml")
        ok = rc == 1
        bad += 0 if ok else 1
        print("  %-4s a tiny schema/pins pair trips the fail-closed floor" % ("ok" if ok else "FAIL"))
        (d / "s.json").write_text(json.dumps(schema(MIN_NODES, a=node("1.0.0"))))
        (d / "p.yaml").write_text(yaml.safe_dump([pin("a", "1.0.0")] + [pin("x%d" % i, "1.0.0") for i in range(MIN_PINS)]))
        ok = run(d / "s.json", d / "p.yaml") == 0
        bad += 0 if ok else 1
        print("  %-4s a floor-clearing matching pair passes through run()" % ("ok" if ok else "FAIL"))
        (d / "s.json").write_text(json.dumps(schema(MIN_NODES, a=node("0.9.0"))))
        ok = run(d / "s.json", d / "p.yaml") == 1
        bad += 0 if ok else 1
        print("  %-4s a floor-clearing STALE pair fails through run()" % ("ok" if ok else "FAIL"))

    if SCHEMA.is_file() and PINS.is_file():
        rc = run(SCHEMA, PINS)
        ok = rc == 0
        bad += 0 if ok else 1
        print("  %-4s the REAL tree passes" % ("ok" if ok else "FAIL"))
    print("self-test: %d failure(s)" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", type=pathlib.Path, default=SCHEMA)
    ap.add_argument("--pins", type=pathlib.Path, default=PINS)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    sys.exit(self_test() if a.self_test else run(a.schema, a.pins))
