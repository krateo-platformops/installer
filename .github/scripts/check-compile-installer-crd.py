#!/usr/bin/env python3
"""Compile the installer schema into its CRD in CI, the way core-provider does, and fail if the generator refuses it.

WHY THIS EXISTS. chart/values.schema.json is not only read by helm. core-provider hands it to plumbing's
crdgen, which turns it into the Installer CRD and validates its own output with the apiserver's CRD
validation (CEL compilation and cost estimate included). When that returns an error the WHOLE Installer
definition is refused (Synced=False). A reviewed schema change with a validation rule once passed every
gate in this repo and was refused by the generator: the rule read a field that the empty default object
does not carry. check-cel-cost-shape.py and the other gates read the schema as data; none of them runs
the generator.

WHAT IT DOES.
  1. Reads the pinned core-provider version from chart/Chart.yaml and fetches THAT tag's
     go/core-provider/go.mod. The plumbing version in hack/compile-installer-crd/go.mod must be the one
     core-provider builds with. They differ -> FAIL, naming both and the command that moves ours. No
     number in this file: the version of the generator is read from the pin, so it cannot go stale
     silently. A `replace` of plumbing in core-provider's go.mod also fails (we would be compiling with
     a generator that is not the one running).
  2. Reads core-provider's static status schema at the same tag and compares it byte for byte with the
     copy in hack/compile-installer-crd/status.schema.json (the generator takes it as an input).
  3. Takes chart/values.schema.json AS SHIPPED: a copy through the same vendored strip script that
     release-oci runs (check-schema-size-budget.py owns that logic and is imported, not re-implemented),
     and chart/values.yaml, which core-provider passes as ValuesDefaults.
  4. Builds hack/compile-installer-crd and runs it. Exit 1 from the program = the generator refused.
  5. --self-test also proves the check can fail: it plants, on a copy of the real shipped schema,
       a rule that reads a field the default object lacks (self.<feature> without has()),
       a rule with nonsense syntax,
       a rule whose CEL cost is over the budget,
     and requires the generator to REFUSE each, and to ACCEPT the unmodified schema and a harmless rule.

WHAT IT DOES NOT DO. It does not port core-provider's rewrite of untyped unions (a number|string oneOf/anyOf,
or a `type` array of two or more kinds besides null that is not exactly {integer, string}); it FAILS, with
the path, if one ever appears, rather than judging a schema core-provider would have rewritten first. It does not run
ApplyValuesDefaults (a post-pass that edits defaults and cannot make the generator refuse).

Usage: check-compile-installer-crd.py [--self-test] [--offline-upstream]
  --offline-upstream  skip steps 1 and 2 (no network). A local convenience: CI never passes it.
Exit 0 ok, 1 the generator refused / versions differ, 2 the instrument could not run.
"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
PROGRAM = os.path.join(ROOT, "hack", "compile-installer-crd")
STATUS_VENDORED = os.path.join(PROGRAM, "status.schema.json")
CHART = os.path.join(ROOT, "chart")
RAW = "https://raw.githubusercontent.com/krateo-platformops/core-provider/%s/go/core-provider/%s"
UPSTREAM_GOMOD = "go.mod"
UPSTREAM_STATUS = "internal/tools/crd/generation/statics/status.schema.json"
PLUMBING = "github.com/krateo-platformops/plumbing"


def say(msg):
    print(msg, flush=True)


def err(msg):
    print("::error::" + msg, flush=True)


def fetch(url):
    last = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SystemExit(_instrument("%s returned 404: the pinned core-provider tag does not exist there" % url))
            last = exc
        except (urllib.error.URLError, OSError) as exc:
            last = exc
    raise SystemExit(_instrument("could not fetch %s: %s" % (url, last)))


def _instrument(msg):
    err("check-compile-installer-crd INSTRUMENT: " + msg)
    return 2


def pinned_core_provider():
    doc = yaml.safe_load(open(os.path.join(CHART, "Chart.yaml"), encoding="utf-8"))
    vers = {d["version"] for d in doc.get("dependencies", []) if d.get("name") in ("core-provider", "core-provider-crds")}
    if len(vers) != 1:
        raise SystemExit(_instrument("chart/Chart.yaml pins core-provider and core-provider-crds at %s, expected one version" % sorted(vers)))
    return vers.pop()


def plumbing_version(gomod_text):
    """The plumbing version a go.mod requires (module line), and whether it is replaced."""
    ver = None
    for line in gomod_text.splitlines():
        m = re.match(r"^\s*(?:require\s+)?%s\s+(v\S+)" % re.escape(PLUMBING), line)
        if m and "// indirect" not in line.split(m.group(1), 1)[1][:20]:
            ver = m.group(1)
    replaced = bool(re.search(r"^\s*(?:replace\s+)?%s(\s+v\S+)?\s*=>" % re.escape(PLUMBING), gomod_text, flags=re.M))
    return ver, replaced


def requirements(gomod_text):
    """module -> version for every require line (direct and indirect) of a go.mod."""
    out = {}
    for line in gomod_text.splitlines():
        m = re.match(r"^\s*(?:require\s+)?(\S+)\s+(v\S+)", line)
        if m and not line.lstrip().startswith(("module ", "go ", "toolchain ", "replace ", "//")):
            out[m.group(1)] = m.group(2)
    return out


def module_differences(theirs_text, ours_text):
    """Modules in BOTH go.mod files whose versions differ, except golang.org/x/*.

    WHY ALL OF THEM. plumbing equal is not enough: Go picks the lowest version plumbing asks for, while
    core-provider lifts cel-go, the k8s.io packages and the rest. Validation and the CEL cost estimate come
    from exactly those packages, so a check on other versions could accept or refuse what the platform does
    not. golang.org/x/* is exempt: ours may be HIGHER for a CVE fix (x/net), and it does not decide validation.
    """
    theirs, ours = requirements(theirs_text), requirements(ours_text)
    return sorted((m, ours[m], theirs[m]) for m in set(theirs) & set(ours)
                  if ours[m] != theirs[m] and not m.startswith("golang.org/x/"))


def check_versions():
    pin = pinned_core_provider()
    say("pinned core-provider: %s" % pin)
    up = fetch(RAW % (pin, UPSTREAM_GOMOD)).decode()
    theirs, replaced = plumbing_version(up)
    ours, _ = plumbing_version(open(os.path.join(PROGRAM, "go.mod"), encoding="utf-8").read())
    problems = []
    if theirs is None:
        raise SystemExit(_instrument("core-provider %s go.mod has no %s requirement; the generator may have moved: read its source before trusting this check" % (pin, PLUMBING)))
    if replaced:
        problems.append("core-provider %s REPLACES %s in its go.mod, so its generator is not the published module: this check would compile with a different one. Port the replace into hack/compile-installer-crd/go.mod." % (pin, PLUMBING))
    if ours != theirs:
        problems.append("hack/compile-installer-crd/go.mod requires plumbing %s but core-provider %s is built with %s. "
                        "Move ours: (cd hack/compile-installer-crd && go get %s@%s && go mod tidy)" % (ours, pin, theirs, PLUMBING, theirs))
    diffs = module_differences(up, open(os.path.join(PROGRAM, "go.mod"), encoding="utf-8").read())
    if diffs:
        lines = "\n".join("  %s: ours %s, core-provider %s" % d for d in diffs)
        fix = " && ".join("go get %s@%s" % (m, theirs_v) for m, _, theirs_v in diffs)
        problems.append("%d module(s) in hack/compile-installer-crd/go.mod differ from core-provider %s's go.mod "
                        "(validation and the CEL cost estimate come from them):\n%s\nMove ours: (cd hack/compile-installer-crd && %s && go mod tidy)"
                        % (len(diffs), pin, lines, fix))
    status = fetch(RAW % (pin, UPSTREAM_STATUS))
    if status != open(STATUS_VENDORED, "rb").read():
        problems.append("hack/compile-installer-crd/status.schema.json differs from core-provider %s's %s. "
                        "Copy it: curl -fsSL %s > hack/compile-installer-crd/status.schema.json" % (pin, UPSTREAM_STATUS, RAW % (pin, UPSTREAM_STATUS)))
    for p in problems:
        err(p)
    if not problems:
        say("plumbing %s matches core-provider %s; status schema matches" % (ours, pin))
    return not problems


def load_size_budget():
    spec = importlib.util.spec_from_file_location("size_budget", os.path.join(ROOT, ".github", "scripts", "check-schema-size-budget.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def shipped_copy(tmp):
    """chart/values.schema.json after the release strip, and chart/values.yaml, in tmp."""
    sb = load_size_budget()
    keys = sb.shipped_strip_keys()
    if not keys:
        raise SystemExit(_instrument("the release workflow strips no schema keys any more: the size budget and this check must be re-read together"))
    dst = os.path.join(tmp, "chart")
    shutil.copytree(CHART, dst)
    sb.prepare_schema_copy(dst, keys)
    return os.path.join(dst, "values.schema.json"), os.path.join(dst, "values.yaml")


UNION_KINDS = {"number", "integer", "string", "boolean", "null", "object", "array"}
STRUCTURE_KEYS = ("properties", "items", "additionalProperties", "patternProperties")


def authored_union(node):
    """The kinds of an UNTYPED union core-provider rewrites before the generator, or None.

    Mirrors core-provider's authoredUnionTypes (internal/tools/crd/generation/numberorstring.go and
    generation.go isNumberOrStringUnion at the pinned tag), same words and same exceptions:
      - a oneOf/anyOf of exactly two members, each exactly {type: X}, whose kinds are {number, string};
      - a `type` that is a JSON ARRAY of two or more distinct kinds besides null, unless they are exactly
        {integer, string}, and unless the node has properties, items, additionalProperties or
        patternProperties, and unless a member is not one of the known kind words.
    """
    for key in ("oneOf", "anyOf"):
        members = node.get(key)
        if isinstance(members, list) and len(members) == 2 and all(
                isinstance(m, dict) and len(m) == 1 and isinstance(m.get("type"), str) for m in members):
            if {m["type"] for m in members} >= {"number", "string"}:
                return ["number", "string"]
    arr = node.get("type")
    if not isinstance(arr, list):
        return None
    if any(k in node for k in STRUCTURE_KEYS):
        return None
    if not all(isinstance(e, str) and e in UNION_KINDS for e in arr):
        return None
    have = set(arr)
    non_null = have - {"null"}
    if len(non_null) < 2 or non_null == {"integer", "string"}:
        return None
    return sorted(have)


def unions(schema):
    """JSON pointers of every node core-provider would rewrite."""
    found = []

    def walk(o, p):
        if isinstance(o, dict):
            if authored_union(o) is not None:
                found.append(p or "/")
            for k, v in o.items():
                walk(v, p + "/" + k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s/%d" % (p, i))

    walk(schema, "")
    return found


def build(tmp):
    exe = os.path.join(tmp, "compile-installer-crd")
    env = {**os.environ, "GOFLAGS": "-mod=readonly"}
    r = subprocess.run(["go", "build", "-o", exe, "."], cwd=PROGRAM, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(_instrument("go build failed (a go.mod/go.sum that is out of step, or a generator API that moved):\n" + (r.stdout + r.stderr)[-1500:]))
    return exe


def run(exe, schema, values):
    r = subprocess.run([exe, "-schema", schema, "-values", values, "-status", STATUS_VENDORED], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def self_test(exe, schema_path, values_path):
    base = json.load(open(schema_path, encoding="utf-8"))

    def at(s, ptr):
        o = s
        for p in ptr.strip("/").split("/"):
            o = o[p]
        return o

    # a boolean under features that has NO default and is absent from values.yaml: the empty default object lacks it
    feats = at(base, "/properties/features/properties")
    values = yaml.safe_load(open(values_path, encoding="utf-8")) or {}
    vfeat = (values.get("features") or {})
    missing = sorted(k for k, v in feats.items() if "default" not in v and k not in vfeat)
    unbounded = "/properties/componentValues/properties/access-review/properties/portal/properties/readerGroups"
    try:
        n = at(base, unbounded)
        assert n.get("type") == "array" and "maxItems" not in n
    except (KeyError, AssertionError):
        raise SystemExit(_instrument("self-test anchor %s is not an unbounded array any more; pick another in this script" % unbounded))
    if not missing:
        raise SystemExit(_instrument("self-test needs a features boolean with no default and no values.yaml key; there is none now: use another field the default object lacks"))
    cases = [
        ("refuse", "a rule reads a field the default object lacks (no has())", "/properties/features", "self.%s == false" % missing[0], "no such key"),
        ("refuse", "a rule with nonsense syntax", "/properties/features", "self.%s &&& (((" % missing[0], "compilation failed"),
        ("refuse", "a rule over the CEL cost budget", unbounded, 'self.all(a, self.all(b, self.all(c, a + b + c != "x")))', "estimated rule cost exceeds budget"),
        ("accept", "a harmless rule (has() guards the field)", "/properties/features", "!has(self.%s) || true" % missing[0], ""),
    ]
    ok = True
    ours_text = open(os.path.join(PROGRAM, "go.mod"), encoding="utf-8").read()
    probe = "github.com/google/cel-go"
    cur = requirements(ours_text)[probe]
    drifted = ours_text.replace("%s %s" % (probe, cur), "%s v0.0.1" % probe, 1)
    got = module_differences(ours_text, drifted)
    good = [d[0] for d in got] == [probe]
    say("  %s one module changed (%s) is refused, naming it: %s" % ("ok  " if good else "FAIL", probe, got))
    ok &= good
    xs = [m for m in requirements(ours_text) if m.startswith("golang.org/x/")][0]
    good = module_differences(ours_text, ours_text.replace("%s %s" % (xs, requirements(ours_text)[xs]), "%s v0.0.1" % xs, 1)) == []
    say("  %s a golang.org/x module may differ (CVE floor): %s" % ("ok  " if good else "FAIL", xs))
    ok &= good
    for label, node, want in (
            ('type ["number","string"] on a leaf', {"type": ["number", "string"]}, True),
            ('type ["integer","null"]', {"type": ["integer", "null"]}, False),
            ('type ["integer","string"] (native int-or-string)', {"type": ["integer", "string"]}, False),
            ('oneOf number|string', {"oneOf": [{"type": "number"}, {"type": "string"}]}, True),
            ('type array on a node with properties', {"type": ["object", "string"], "properties": {}}, False)):
        got = bool(unions({"properties": {"x": node}}))
        say("  %s %s -> %s" % ("ok  " if got == want else "FAIL", label, "refused by this check" if got else "accepted"))
        ok &= got == want
    code, out = run(exe, schema_path, values_path)
    verdict = code == 0
    say("  %s the unmodified shipped schema compiles: %s" % ("ok  " if verdict else "FAIL", out.splitlines()[-1][:160] if out else code))
    ok &= verdict
    for want, label, ptr, rule, reason in cases:
        s = json.loads(json.dumps(base))
        at(s, ptr).setdefault("x-kubernetes-validations", []).append({"rule": rule, "message": "self-test"})
        p = os.path.join(os.path.dirname(schema_path), "case.json")
        json.dump(s, open(p, "w"))
        code, out = run(exe, p, values_path)
        good = (code == 1) if want == "refuse" else (code == 0)
        if want == "refuse" and good and (reason not in out or "REFUSES" not in out):
            good = False   # refused, but not for the reason this case plants: the case proves nothing
        say("  %s %s -> exit %d%s" % ("ok  " if good else "FAIL", label, code, "" if want == "accept" else ": " + re.sub(r"\s+", " ", out)[len("::error::"):][:140]))
        ok &= good
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--offline-upstream", action="store_true")
    a = ap.parse_args()
    if shutil.which("go") is None:
        return _instrument("go is not on PATH")
    ok = True
    if a.offline_upstream:
        say("--offline-upstream: the plumbing version and the status schema were NOT compared with core-provider")
    else:
        if not check_versions():
            say("check-compile-installer-crd: FAILED (the generator this check would use is not the one core-provider runs; not compiling)")
            return 1
    tmp = tempfile.mkdtemp(prefix="compile-installer-crd-")
    try:
        schema, values = shipped_copy(tmp)
        rewritten = unions(json.load(open(schema, encoding="utf-8")))
        if rewritten:
            err("the schema has %d untyped union(s) core-provider rewrites before the generator, which this check does not port "
                "(a number|string oneOf/anyOf, or a `type` array of two or more kinds besides null that is not {integer, string}), "
                "at: %s" % (len(rewritten), ", ".join(rewritten[:5])))
            ok = False
        exe = build(tmp)
        if a.self_test:
            ok &= self_test(exe, schema, values)
        else:
            code, out = run(exe, schema, values)
            say(out)
            ok &= code == 0
            if code == 2:
                return 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    say("check-compile-installer-crd: %s" % ("OK" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
