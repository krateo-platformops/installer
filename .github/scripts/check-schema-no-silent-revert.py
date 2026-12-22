#!/usr/bin/env python3
"""Refuse a branch that silently REVERTS additions to chart/values.schema.json.

WHY. A pin branch cut from a stale `main` carries the OLD copy of chart/values.schema.json. Merged,
it deletes every line added since. Measured 2026-12-02: one branch's diff against main carried the
schema with 401 lines removed and 0 added -- it would have reverted all of #1337 -- and every
existing gate passed:
  - check-no-silent-downgrade.py watches component PINS only.
  - check-schema-size-budget.py is an UPPER bound; a shrinking schema passes trivially.
  - check-componentvalues-coverage.py compares against the PINNED component's key set, so keys
    added by a widening the pin has not caught up to are invisible to it.

HOW. Compare the schema in the working tree (or --head <ref>) against the schema at the MERGE
TARGET ref (default origin/main, --base to override), read with `git show <base>:<file>`. NOT
`git diff base...HEAD`: the three-dot form shows what the branch added since the merge base and
says nothing about what the base moved on to, which is exactly the blind spot.

ONE exception, and only this one: a removed `title` leaf is not a loss when it restates the name of the property it
sits on (same definition as hack/drop-restated-titles.py, which this gate loads) AND that property still exists on the
branch. A title that says something else, a restated title whose property is gone, and a property NAMED title are removals
as before.

Every JSON Schema leaf PATH is enumerated in each document (dict keys, list items by index; list
members that are plain scalars -- `enum`, `required` -- by VALUE, so a reorder is not a removal but
a dropped enum member or dropped required name is). REMOVED = base_paths - head_paths. Every
removed path is printed. Scalar leaf VALUES are not compared: a reworded description is not a
removal. Paths that are only ADDED never fail.

DELIBERATE removals: .github/schema-removals.yaml (see the header there). A malformed file FAILS
the gate. An entry matching nothing removed is reported stale (a ::warning::, not a failure: once
the removal merges, the base no longer has the path and the entry is dead by construction).

Exit: 0 clean, 1 undeclared removals or malformed allow-list, 2 could not read an input (refused,
never "nothing changed").
Usage: python3 -I .github/scripts/check-schema-no-silent-revert.py [--base origin/main]
         [--head REF] [--file chart/values.schema.json] [--allow .github/schema-removals.yaml]
       python3 -I .github/scripts/check-schema-no-silent-revert.py --self-test
"""
import argparse
import json
import os
import pathlib
import re
import importlib.util
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:  # the gate needs it; refuse rather than skip the allow-list
    print("::error::check-schema-no-silent-revert: PyYAML is required (pip install pyyaml)")
    sys.exit(2)

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMA = "chart/values.schema.json"
ALLOW = ".github/schema-removals.yaml"
ALLOW_FIELDS = ("path", "pr", "reason")
_RT = pathlib.Path(__file__).resolve().parents[2] / "hack" / "drop-restated-titles.py"


def _restated():
    """hack/drop-restated-titles.py, loaded by path: the ONE definition of 'a title that restates its key'."""
    spec = importlib.util.spec_from_file_location("drop_restated_titles", _RT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
CAP = 200


def _key(k):
    return f'["{k}"]' if re.search(r"[.\[\]\"]", k) or k == "" else k


def leaf_paths(node, prefix=""):
    """Set of stable leaf paths. Containers recurse; scalars and EMPTY containers are leaves."""
    out = set()
    if isinstance(node, dict) and node:
        for k, v in node.items():
            k = _key(str(k))
            out |= leaf_paths(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(node, list) and node:
        if all(not isinstance(x, (dict, list)) for x in node):
            for x in node:
                out.add(f"{prefix}[={json.dumps(x)}]")
        else:
            for i, v in enumerate(node):
                out |= leaf_paths(v, f"{prefix}[{i}]")
    else:
        out.add(prefix or "<root>")
    return out


def covers(entry_path, removed):
    return removed == entry_path or removed.startswith(entry_path + ".") or removed.startswith(entry_path + "[")


def validate_allow(doc):
    """(entries, errors)."""
    if doc is None:
        return [], []
    if not isinstance(doc, dict) or set(doc) - {"removals"}:
        return [], ["top level must be a mapping with the single key `removals`"]
    items = doc.get("removals")
    if items is None:
        return [], []
    if not isinstance(items, list):
        return [], ["`removals` must be a list"]
    out, errors = [], []
    for i, e in enumerate(items):
        where = f"removals[{i}]"
        if not isinstance(e, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        bad = False
        for k in ALLOW_FIELDS:
            v = e.get(k)
            if v is None or not str(v).strip():
                errors.append(f"{where}: missing mandatory field `{k}`")
                bad = True
        for k in sorted(set(e) - set(ALLOW_FIELDS)):
            errors.append(f"{where}: unknown field `{k}` (a typo here would silently allow nothing)")
            bad = True
        if bad:
            continue
        if not re.fullmatch(r"\d+", str(e["pr"]).strip()):
            errors.append(f"{where}: `pr` must be a numeric PR number, got {str(e['pr'])!r}")
            continue
        out.append({k: str(e[k]).strip() for k in ALLOW_FIELDS})
    return out, errors


def load_allow(path):
    if not os.path.exists(path):
        return [], []
    try:
        with open(path) as f:
            doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        return [], [f"{path}: unreadable or unparseable: {e}"]
    return validate_allow(doc)


def _at(doc, path_keys):
    for k in path_keys:
        if isinstance(doc, dict) and k in doc:
            doc = doc[k]
        elif isinstance(doc, list) and isinstance(k, int) and 0 <= k < len(doc):
            doc = doc[k]
        else:
            return None
    return doc


def allowed_title_removals(base_doc, head_doc):
    """Leaf paths of base titles that restate their property and whose property is still in head."""
    rt = _restated()
    return {p for p, keys in _title_paths_with_keys(base_doc, rt) if isinstance(_at(head_doc, keys), dict)}


def _title_paths_with_keys(node, rt, keys=(), prefix="", is_props=False, acc=None):
    acc = [] if acc is None else acc
    if isinstance(node, list):
        for i, v in enumerate(node):
            _title_paths_with_keys(v, rt, keys + (i,), f"{prefix}[{i}]", False, acc)
    elif isinstance(node, dict):
        for k, v in node.items():
            kk = _key(str(k))
            p = f"{prefix}.{kk}" if prefix else kk
            if is_props:
                if isinstance(v, dict) and "title" in v and rt.restates(k, v["title"]):
                    acc.append((f"{p}.title", keys + (k,)))
                _title_paths_with_keys(v, rt, keys + (k,), p, False, acc)
            elif k in rt.DATA:
                continue
            else:
                _title_paths_with_keys(v, rt, keys + (k,), p, k == "properties", acc)
    return acc


def evaluate(base_doc, head_doc, entries):
    """(undeclared_removed, declared_removed, stale_entries) -- pure."""
    head_paths = leaf_paths(head_doc)
    restated_ok = allowed_title_removals(base_doc, head_doc)
    # An EMPTY container leaf in base (`properties: {}`) that head has POPULATED is not removed.
    removed = sorted(r for r in leaf_paths(base_doc) - head_paths
                     if r not in restated_ok and not any(covers(r, h) for h in head_paths))
    undeclared = [r for r in removed if not any(covers(e["path"], r) for e in entries)]
    declared = [r for r in removed if r not in undeclared]
    stale = [e for e in entries if not any(covers(e["path"], r) for r in removed)]
    return undeclared, declared, stale


def git_show(ref, path, cwd):
    p = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git show {ref}:{path} failed: {p.stderr.strip()}")
    return p.stdout


def run(base, head, schema, allow, cwd):
    try:
        base_doc = json.loads(git_show(base, schema, cwd))
        if head:
            head_doc = json.loads(git_show(head, schema, cwd))
        else:
            with open(os.path.join(cwd, schema)) as f:
                head_doc = json.load(f)
    except (RuntimeError, OSError, ValueError) as e:
        print(f"::error::check-schema-no-silent-revert: REFUSING, cannot read a schema ({e}). "
              f"An unreadable input is not 'nothing removed'.")
        return 2, ""
    entries, errors = load_allow(os.path.join(cwd, allow))
    if errors:
        for e in errors:
            print(f"::error::check-schema-no-silent-revert: malformed {allow}: {e}")
        return 1, ""
    undeclared, declared, stale = evaluate(base_doc, head_doc, entries)
    nb, nh = len(leaf_paths(base_doc)), len(leaf_paths(head_doc))
    print(f"check-schema-no-silent-revert: base {base} has {nb} leaf paths, head has {nh}; "
          f"removed {len(undeclared) + len(declared)} ({len(declared)} declared in {allow}).")
    for r in declared:
        print(f"  declared removal: {r}")
    # Per-entry coverage, unconditional (pass path too): a too-broad entry must be visible.
    for e in entries:
        n = sum(1 for r in declared if covers(e["path"], r))
        print(f"  allow-list entry {e['path']} (PR {e['pr']}) covered {n} removed path(s)")
    for e in stale:
        print(f"::warning::{allow}: stale entry, matches no removed path: path={e['path']} pr={e['pr']}. "
              f"Delete it.")
    if not undeclared:
        return 0, ""
    print(f"::error::check-schema-no-silent-revert: {len(undeclared)} schema path(s) present at {base} "
          f"are ABSENT from this branch. This is the signature of a branch cut from a stale main that "
          f"would REVERT schema additions on merge. Merge {base} into the branch. If a removal is "
          f"deliberate, add an entry (path, pr, reason) to {allow}.")
    for r in undeclared[:CAP]:
        print(f"  REMOVED: {r}")
    if len(undeclared) > CAP:
        print(f"  ... showing {CAP} of {len(undeclared)} undeclared removed path(s); "
              f"{len(undeclared) - CAP} suppressed. Re-run locally to see them all.")
    return 1, "\n".join(undeclared)


# ----------------------------------------------------------------------------- self-test
def _git(cwd, *a):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


def _schema(extra_portal=True, extra_agp=True, enum=("a", "b"), allof=2, desc="d"):
    portal = {"type": "object", "properties": {"x": {"type": "string", "description": desc}}}
    if extra_portal:
        portal["properties"]["adminGroupReadAccess"] = {"type": "string"}
    agp = {"type": "object", "properties": {"gateway": {"type": "object", "properties": {}}}}
    if extra_agp:
        agp["properties"]["gateway"]["properties"]["platformAddresses"] = {"type": "array", "items": {"type": "string"}}
    return {"type": "object", "properties": {"componentValues": {"type": "object", "properties": {
        "portal": portal, "agentgateway-policies": agp,
        "mode": {"type": "string", "enum": list(enum)},
        "multi": {"allOf": [{"required": ["a"]} for _ in range(allof)]}}}}}


def _big(n):
    return {"type": "object", "properties": {f"k{i}": {"type": "string"} for i in range(n)}}


def self_test():
    cases = falsifiers = bad = 0

    def check(name, cond, falsifier=False):
        nonlocal cases, falsifiers, bad
        cases += 1
        falsifiers += bool(falsifier)
        if not cond:
            bad += 1
        print(f"  {'ok  ' if cond else 'FAIL'} {'[falsifier] ' if falsifier else ''}{name}")

    full = _schema()
    # pure-function cases
    u, d, s = evaluate(full, full, [])
    check("identical -> no removals", not u and not d and not s)
    u, d, s = evaluate(_schema(extra_portal=False, extra_agp=False), full, [])
    check("head strictly larger (additions only) -> pass", not u)
    u, d, s = evaluate(full, _schema(extra_portal=False, extra_agp=False), [])
    want = {"properties.componentValues.properties.portal.properties.adminGroupReadAccess.type",
            "properties.componentValues.properties.agentgateway-policies.properties.gateway.properties.platformAddresses.type"}
    check("FALSIFIER real defect: both reverted keys named", want <= set(u), True)
    u, _, _ = evaluate(full, _schema(desc="reworded"), [])
    check("description reworded -> not a removal", not u)
    u, _, _ = evaluate(full, _schema(enum=("a",)), [])
    check("FALSIFIER dropped enum member detected", any('enum[="b"]' in r for r in u), True)
    u, _, _ = evaluate(full, _schema(enum=("b", "a")), [])
    check("enum reordered -> not a removal", not u)
    u, _, _ = evaluate(full, _schema(allof=1), [])
    check("FALSIFIER dropped allOf item detected", any("allOf[1]" in r for r in u), True)
    u, _, _ = evaluate(full, {}, [])
    check("FALSIFIER emptied schema detected", len(u) > 5, True)
    ent = [{"path": "properties.componentValues.properties.portal.properties.adminGroupReadAccess", "pr": "1", "reason": "x"}]
    u, d, s = evaluate(full, _schema(extra_portal=False), ent)
    check("subtree allow-list entry covers the removal", not u and len(d) == 1 and not s)
    u, d, s = evaluate(full, _schema(extra_portal=False, extra_agp=False), ent)
    check("FALSIFIER allow-list covers only what it names", any("platformAddresses" in r for r in u), True)
    u, d, s = evaluate(full, full, ent)
    check("FALSIFIER entry matching nothing is reported stale", len(s) == 1, True)
    u, d, s = evaluate(full, _schema(extra_portal=False),
                       [{"path": "properties.componentValues.properties.portal.properties.adminGroupReadAcc", "pr": "1", "reason": "x"}])
    check("FALSIFIER prefix that is not a path boundary does not cover", len(u) == 1, True)
    for label, doc in (("not a mapping", ["x"]), ("unknown top key", {"waivers": []}),
                       ("missing reason", {"removals": [{"path": "a", "pr": 1}]}),
                       ("unknown field", {"removals": [{"path": "a", "pr": 1, "reason": "r", "why": "z"}]}),
                       ("non-numeric pr", {"removals": [{"path": "a", "pr": "x", "reason": "r"}]}),
                       ("removals not a list", {"removals": {}})):
        _, errs = validate_allow(doc)
        check(f"FALSIFIER malformed allow-list rejected: {label}", bool(errs), True)
    _, errs = validate_allow({"removals": [{"path": "a", "pr": 5, "reason": "r"}]})
    check("well-formed allow-list accepted", not errs)

    # restated titles: the one allowed removal, and the four ways it must not widen
    def tdoc(title, name="logLevel", keep=True, extra=None):
        props = {"other": {"type": "string"}}
        if keep:
            props[name] = {"type": "string"}
            if title is not None:
                props[name]["title"] = title
        if extra:
            props.update(extra)
        return {"type": "object", "properties": {"componentValues": {"type": "object", "properties": props}}}

    base_t = tdoc("Log level")
    u, _, _ = evaluate(base_t, tdoc(None), [])
    check("restated title removed, property kept -> allowed", not u)
    u, _, _ = evaluate(base_t, tdoc(None, keep=False), [])
    check("FALSIFIER restated title removed, property gone -> removal (the title and the type)",
          any(r.endswith("logLevel.title") for r in u) and any(r.endswith("logLevel.type") for r in u), True)
    u, _, _ = evaluate(tdoc("How loud the controller is"), tdoc(None), [])
    check("FALSIFIER a title that says something else, removed -> removal", any(r.endswith("logLevel.title") for r in u), True)
    u, _, _ = evaluate(tdoc("Title", name="title"), tdoc(None, name="title"), [])
    check("FALSIFIER a property NAMED title, its title removed -> removal", any(r.endswith("title.title") for r in u), True)
    u, _, _ = evaluate(tdoc("Log level"), tdoc("Log level"), [])
    check("restated title kept -> nothing removed", not u)
    nested = {"type": "object", "properties": {"a": {"type": "object", "default": {"title": "x"}, "properties": {}}}}
    nested2 = {"type": "object", "properties": {"a": {"type": "object", "properties": {}}}}
    u, _, _ = evaluate(nested, nested2, [])
    check("FALSIFIER a `default` that is gone is still a removal (title inside it is data)", any(r.startswith("properties.a.default") for r in u), True)
    root_t = {"title": "root", "type": "object"}
    u, _, _ = evaluate(root_t, {"type": "object"}, [])
    check("FALSIFIER a title that is not a property value (root) removed -> removal", u == ["title"], True)

    # end-to-end through the real CLI against a throwaway git repo
    me = os.path.abspath(__file__)
    with tempfile.TemporaryDirectory() as td:
        _git(td, "init", "-q", "-b", "main")
        _git(td, "config", "user.email", "t@example.invalid")
        _git(td, "config", "user.name", "t")
        os.makedirs(os.path.join(td, "chart"))
        os.makedirs(os.path.join(td, ".github"))

        def write(doc):
            with open(os.path.join(td, SCHEMA), "w") as f:
                json.dump(doc, f, indent=2)

        write(full)
        _git(td, "add", "-A")
        _git(td, "commit", "-q", "-m", "base")
        _git(td, "update-ref", "refs/remotes/origin/main", "HEAD")

        def cli(*extra):
            p = subprocess.run([sys.executable, "-I", me, "--base", "origin/main", *extra],
                               cwd=td, capture_output=True, text=True)
            return p.returncode, p.stdout + p.stderr

        rc, _ = cli()
        check("CLI: head == base exits 0", rc == 0)
        write(_schema(extra_portal=False, extra_agp=False))
        rc, out = cli()
        check("FALSIFIER CLI: stale schema exits non-zero and names adminGroupReadAccess and platformAddresses",
              rc == 1 and "adminGroupReadAccess" in out and "platformAddresses" in out, True)
        with open(os.path.join(td, ALLOW), "w") as f:
            f.write("removals:\n- path: properties.componentValues.properties.portal.properties.adminGroupReadAccess\n"
                    "  pr: 1\n  reason: r\n")
        rc, out = cli()
        check("FALSIFIER CLI: partial allow-list still fails on the uncovered path",
              rc == 1 and "platformAddresses" in out and "REMOVED: properties.componentValues.properties.portal" not in out, True)
        with open(os.path.join(td, ALLOW), "w") as f:
            f.write("removals:\n- path: properties.componentValues\n  pr: 1\n")
        rc, _ = cli()
        check("FALSIFIER CLI: malformed allow-list fails even when nothing is removed-uncovered", rc == 1, True)
        with open(os.path.join(td, ALLOW), "w") as f:
            f.write("removals:\n- path: properties.componentValues.properties.portal.properties.adminGroupReadAccess\n"
                    "  pr: 1\n  reason: r\n- path: properties.componentValues.properties.agentgateway-policies\n"
                    "  pr: 2\n  reason: r\n")
        rc, out = cli()
        check("CLI: PASS path prints per-entry covered counts (1 and 2)",
              rc == 0 and "adminGroupReadAccess (PR 1) covered 1 removed" in out
              and "agentgateway-policies (PR 2) covered 2 removed" in out)
        os.remove(os.path.join(td, ALLOW))
        write(_big(250))
        _git(td, "add", "-A")
        _git(td, "commit", "-q", "-m", "big")
        _git(td, "update-ref", "refs/remotes/origin/main", "HEAD")
        write({"type": "object"})
        rc, out = cli()
        check("FALSIFIER CLI: truncation states 'showing 200 of N'",
              rc == 1 and re.search(r"showing 200 of \d+ undeclared", out) is not None, True)
        rc, _ = subprocess.run([sys.executable, "-I", me, "--base", "origin/nonexistent"], cwd=td,
                               capture_output=True, text=True).returncode, None
        check("FALSIFIER CLI: unreadable base ref is refused (2), not passed", rc == 2, True)

    print(f"self-test: {cases} case(s), {falsifiers} falsifier(s), {bad} failure(s)")
    if falsifiers == 0:
        print("self-test: a suite with no falsifier proves nothing")
        return 1
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("BASE_REF") or "origin/main")
    ap.add_argument("--head", default=None, help="ref to read instead of the working tree")
    ap.add_argument("--file", default=SCHEMA)
    ap.add_argument("--allow", default=ALLOW)
    ap.add_argument("--self-test", action="store_true", dest="self_test")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    rc, _ = run(a.base, a.head, a.file, a.allow, os.getcwd())
    return rc


if __name__ == "__main__":
    sys.exit(main())
