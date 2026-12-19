#!/usr/bin/env python3
"""Refuse a values file that turns on the schema-catalog gateway mode with its three cross-component
invariants broken (installer#1431).

WHY IT EXISTS. With componentValues.core-provider-agent.schemaCatalog.gateway.enabled: true, the
core-provider-agent (cpa) RemoteMCPServer dials an ExternalName "front" Service that the
agentgateway-policies (agp) release renders. Three values on the two sides must agree, and nothing
validates any of them. EVERY mismatch has the same failure mode: SILENT MISDELIVERY TO THE WRONG
ROUTE -- not an error and not an event, but a route that exists, resolves, and serves the wrong thing.

    ARM 1  name       cpa schemaCatalog.mcpServer == the `name` of agp's external extraMcpServers entry
                      (one string, four consumers: the backend/route name, the ExternalName Service
                      name, the x-kagent-host match, and the host of cpa's URL)
    ARM 2  namespace  the two EFFECTIVE namespaces are equal:
                        cpa  componentValues.core-provider-agent.namespace
                             || the cpa release namespace          (schema-catalog.yaml:
                                `.Values.namespace | default .Release.Namespace`)
                        agp  componentValues.agentgateway-policies.kagent.agentNamespace
                             || the agp release namespace          (_helpers.tpl agentNamespace:
                                `.Values.kagent.agentNamespace | default .Release.Namespace`, which
                                mcp-backends.yaml uses for the front Service's metadata.namespace
                                AND for the route's host match)
    ARM 3  port       cpa schemaCatalog.gateway.port == agp gateway.port. An ExternalName Service has
                      NO PORT MAPPING, so the client's port IS the listener port: there is no
                      indirection that could absorb a mismatch.

ARM 2 COMPARES EFFECTIVE VALUES, NOT KEYS. Both keys are unset today, so comparing the keys alone is
vacuously green even when the two releases land in different namespaces -- which is exactly the bug
the arm exists to catch. It therefore takes four inputs: the two explicit keys and the two release
namespaces.

HOW A RELEASE NAMESPACE IS RESOLVED (read from chart/templates/compositions.yaml:1156, which is
"the ONLY place a composition instance's namespace is set"; helm releases the component into that
namespace):
    pinned component    pin.namespace in chart/files/component-pins.min.yaml (the file the chart
                        reads; check-pins-min-in-sync keeps it equal to the annotated one)
                        || namespaces.krateo
    The pin's `namespace` is PIN-OWNED: a `components:` override of it on a pinned component is
    IGNORED by the chart (_helpers.tpl inst.ignoredPinOwnedOverrides), so it is not read here.
    unpinned component  an appended `components:` entry's own `namespace` || namespaces.krateo
A component that is neither pinned nor appended is a REFUSAL (its namespace cannot be read), never a
guess.

ONLY WHEN GATEWAY MODE IS ON. gateway.enabled is read with helm truthiness (the chart tests it with
`if`, so the string "false" is TRUE). When it is false or absent the gate asserts nothing and passes.

LAYERING. A values file is an overlay on chart/values.yaml at install time, so every source is
deep-merged over chart/values.yaml with helm's rules (maps merge, lists replace, null deletes) and
the MERGED result is judged. A leaf that no layer sets resolves to the owning chart's own default,
recorded in CHART_DEFAULTS below with where it was read; those live outside this repo, so a chart
that changes one must change it here.

GUARDING THE DEFAULTS. CHART_DEFAULTS is a vendored copy of two other charts' values, and a stale
default is worse than none: the gate would compare against a number nobody uses and report agreement
or disagreement that means nothing. So `--chart-defaults` pulls each pinned chart (`helm pull
--untar`, the way check-componentvalues-coverage.py does) and asserts its own values.yaml still carries
the recorded value at the recorded path; a mismatch fails with the path, the recorded value and the
chart's actual value. A recorded key the pinned chart does NOT carry is unverifiable: that is printed
as a warning, and is a failure only when some file turns gateway mode on (then the chart ignores a
setting the gate relies on). A pin bump that brings a recorded key in with another value fails the
guard.
It needs registry access (a private org), so it is its own invocation: the invariants check itself
stays offline.

LIVENESS. None of these keys is set in chart/values.yaml, so on the real tree this gate asserts
nothing and says so ("N with gateway mode on"). Its real work is proven by --self-test, which runs
fixtures through run() end to end: each arm violated alone must FAIL naming that arm, the all-satisfied
case must PASS, and gateway off or absent with everything wrong must PASS. The self-test also removes
each arm in turn and requires its fixture to stop failing, so a deleted arm cannot pass unnoticed.

FAILS CLOSED. An unreadable or unparseable values/pins file, a source pattern matching nothing, no
source carrying componentValues, or an unresolvable release namespace is exit 2, never "0 violations".

    python3 .github/scripts/check-gateway-mode-invariants.py              check this repo
    python3 .github/scripts/check-gateway-mode-invariants.py --root DIR   check another tree
    python3 .github/scripts/check-gateway-mode-invariants.py --chart-defaults   guard CHART_DEFAULTS
                                                                  against the pinned charts (needs helm
                                                                  and read access to the registries)
    python3 .github/scripts/check-gateway-mode-invariants.py --self-test  fixtures; it must detect
"""
import copy
import glob
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr

import yaml

BASE_VALUES = "chart/values.yaml"
PINS = "chart/files/component-pins.min.yaml"
SOURCES = [
    "chart/values.yaml",
    "chart/values-agent-only.yaml",
    "clusters/*/*.yaml",
    "examples/**/*.yaml",
]
CPA = "core-provider-agent"
AGP = "agentgateway-policies"

# Chart defaults for a leaf no layer sets. Read from the charts, not from this repo, and GUARDED by
# `--chart-defaults`, which re-reads each pinned chart's values.yaml at `path`:
#   cpa helm/core-provider-agent/values.yaml   schemaCatalog.mcpServer, schemaCatalog.gateway.port
#   agp helm/agentgateway-policies/values.yaml gateway.port
CHART_DEFAULTS = [
    ("cpa.mcpServer", CPA, ("schemaCatalog", "mcpServer"), "flux-schema-mcp-server"),
    ("cpa.port", CPA, ("schemaCatalog", "gateway", "port"), 8080),
    ("agp.port", AGP, ("gateway", "port"), 8080),
]


def default_of(key, table=None):
    return next(v for k, _, _, v in (CHART_DEFAULTS if table is None else table) if k == key)


class Refusal(Exception):
    pass


def load_docs(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return [d for d in yaml.safe_load_all(fh) if isinstance(d, dict)]
    except (OSError, yaml.YAMLError) as e:
        raise Refusal(f"cannot read {path}: {e}")


def deep_merge(base, over):
    """Helm's value merge: maps merge recursively, anything else (lists included) is replaced, and
    an explicit null deletes the key."""
    out = copy.deepcopy(base)
    for k, v in over.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def get(tree, *path):
    cur = tree
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def truthy(v):
    """Helm/Go-template truthiness: nil, false, 0, "" and empty collections are false; the string
    "false" is TRUE."""
    return bool(v) if v is not None else False


def release_namespace(comp, merged, pins):
    krateo = get(merged, "namespaces", "krateo")
    pin = pins.get(comp)
    if pin is not None:
        ns = pin.get("namespace") or krateo
        how = f"pin namespace {pin['namespace']!r}" if pin.get("namespace") else "namespaces.krateo"
    else:
        entry = next((c for c in (merged.get("components") or [])
                      if isinstance(c, dict) and c.get("name") == comp), None)
        if entry is None:
            raise Refusal(f"{comp!r} is neither pinned in {PINS} nor appended in components: -- its "
                          f"release namespace cannot be read, and guessing it would make arm 2 vacuous")
        ns = entry.get("namespace") or krateo
        how = "appended components entry" if entry.get("namespace") else "namespaces.krateo"
    if not ns:
        raise Refusal(f"{comp!r}: release namespace resolves to empty (namespaces.krateo unset?)")
    return str(ns), how


# ---- the three arms. Each takes the resolved view and returns None (ok) or a violation message. ----

def arm_name(v):
    names = [e.get("name") for e in v["external"]]
    if v["cpa_name"] in names:
        return None
    return (f"core-provider-agent schemaCatalog.mcpServer is {v['cpa_name']!r}, but "
            f"{AGP}.extraMcpServers has "
            + (f"external entries named {names}" if names else "no entry with an `external` key")
            + ". The RemoteMCPServer URL host, the ExternalName Service and the route's "
              "x-kagent-host match are all derived from that name, so the route that answers is "
              "not the one intended.")


def arm_namespace(v):
    if v["cpa_ns"] == v["agp_ns"]:
        return None
    return (f"effective namespaces differ: core-provider-agent renders its RemoteMCPServer into "
            f"{v['cpa_ns']!r} ({v['cpa_ns_src']}) but {AGP} renders the front Service and its "
            f"route host into {v['agp_ns']!r} ({v['agp_ns_src']}). The URL host <name>.<namespace> "
            f"then names a Service that is not there, or one that belongs to something else.")


def arm_port(v):
    if str(v["cpa_port"]) == str(v["agp_port"]):
        return None
    return (f"schemaCatalog.gateway.port is {v['cpa_port']} but {AGP} gateway.port is "
            f"{v['agp_port']}. An ExternalName Service has no port mapping, so the client's port is "
            f"the listener port; nothing absorbs the difference.")


ARMS = [("1 name", arm_name), ("2 namespace", arm_namespace), ("3 port", arm_port)]


def resolve(merged, pins):
    cpa = (get(merged, "componentValues", CPA) or {})
    agp = (get(merged, "componentValues", AGP) or {})
    ext = [e for e in (agp.get("extraMcpServers") or []) if isinstance(e, dict) and "external" in e]
    cpa_ns_key, agp_ns_key = cpa.get("namespace"), get(agp, "kagent", "agentNamespace")
    cpa_rel, cpa_how = release_namespace(CPA, merged, pins)
    agp_rel, agp_how = release_namespace(AGP, merged, pins)
    sc = cpa.get("schemaCatalog") or {}

    def pick(x, default):
        return default if x is None or x == "" else x

    return {
        "external": ext,
        "cpa_name": pick(sc.get("mcpServer"), default_of("cpa.mcpServer")),
        "cpa_ns": str(cpa_ns_key) if cpa_ns_key else cpa_rel,
        "cpa_ns_src": "componentValues namespace" if cpa_ns_key else f"release namespace, {cpa_how}",
        "agp_ns": str(agp_ns_key) if agp_ns_key else agp_rel,
        "agp_ns_src": "kagent.agentNamespace" if agp_ns_key else f"release namespace, {agp_how}",
        "cpa_port": pick((sc.get("gateway") or {}).get("port"), default_of("cpa.port")),
        "agp_port": pick((agp.get("gateway") or {}).get("port"), default_of("agp.port")),
    }


def gateway_on(merged):
    return truthy(get(merged, "componentValues", CPA, "schemaCatalog", "gateway", "enabled"))


def load_pins(root):
    docs = load_docs(os.path.join(root, PINS))
    comps = docs[0].get("components") if docs else None
    if not isinstance(comps, list) or not comps:
        raise Refusal(f"{PINS} has no components list")
    return {c["name"]: c for c in comps if isinstance(c, dict) and "name" in c}


def run(root, arms=None):
    arms = ARMS if arms is None else arms
    pins = load_pins(root)
    base_docs = load_docs(os.path.join(root, BASE_VALUES))
    base = base_docs[0] if base_docs else {}
    files = []
    for pat in SOURCES:
        hits = sorted(glob.glob(os.path.join(root, pat), recursive=True))
        if not hits and "*" not in pat:
            raise Refusal(f"source {pat!r} does not exist under {root}")
        files += [h for h in hits if h not in files]
    carrying = on = off = 0
    findings = []
    for f in files:
        rel = os.path.relpath(f, root)
        for doc in load_docs(f):
            if not isinstance(doc.get("componentValues"), dict):
                continue
            carrying += 1
            merged = deep_merge(base, doc)
            if not gateway_on(merged):
                off += 1
                continue
            on += 1
            view = resolve(merged, pins)
            for label, fn in arms:
                msg = fn(view)
                if msg:
                    findings.append((rel, label, msg))
    if carrying == 0:
        raise Refusal(f"{len(files)} file(s) matched but none carries componentValues: "
                      f"0 files checked would read as a pass")
    print(f"{len(files)} file(s) matched, {carrying} carry componentValues: {on} with gateway mode "
          f"on (arms {', '.join(l for l, _ in arms)} evaluated), {off} with it off or absent "
          f"(asserted nothing)")
    if on == 0:
        print("note: no file turns gateway mode on, so no arm ran on this tree; --self-test is what "
              "proves the arms detect")
    if not findings:
        print("ok: no gateway-mode invariant violated")
        return 0
    for rel, label, msg in findings:
        print(f"::error file={rel}::gateway-mode invariant ARM {label} violated: {msg}")
    print(f"\nREFUSED: {len(findings)} violation(s) (#1431). Every one is a SILENT misdelivery: the "
          f"route exists and resolves, and serves the wrong thing.")
    return 1


def helm_pull_values(pin):
    """The pinned chart's published values.yaml, from the repo THE PIN NAMES (its `repo` key is the
    registry authority). Any failure to pull is a Refusal: an unreadable chart verifies nothing."""
    repo, chart, ver = pin.get("repo"), pin.get("chart") or pin["name"], str(pin.get("version") or "")
    if not repo or not ver:
        raise Refusal(f"pin {pin.get('name')!r} has no repo/version to pull")
    with tempfile.TemporaryDirectory() as td:
        try:
            r = subprocess.run(["helm", "pull", f"{repo}/{chart}", "--version", ver, "--untar",
                                "--untardir", td], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Refusal(f"helm pull {chart} {ver}: {e}")
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1]
            raise Refusal(f"cannot pull {chart} {ver} from {repo}: {tail}")
        dirs = [d for d in pathlib.Path(td).iterdir() if d.is_dir()]
        if len(dirs) != 1 or not (dirs[0] / "values.yaml").is_file():
            raise Refusal(f"helm pull {chart} {ver} did not yield one chart with a values.yaml")
        try:
            return yaml.safe_load((dirs[0] / "values.yaml").read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise Refusal(f"{chart} {ver} values.yaml unparseable: {e}")


def gateway_on_count(root):
    base_docs = load_docs(os.path.join(root, BASE_VALUES))
    base = base_docs[0] if base_docs else {}
    n = 0
    for pat in SOURCES:
        for f in sorted(glob.glob(os.path.join(root, pat), recursive=True)):
            for doc in load_docs(f):
                if isinstance(doc.get("componentValues"), dict) and gateway_on(deep_merge(base, doc)):
                    n += 1
    return n


def guard_defaults(root, fetch=helm_pull_values, table=None):
    """Assert each recorded chart default still holds in the pinned chart. -> exit code."""
    table = CHART_DEFAULTS if table is None else table
    pins = load_pins(root)
    bad, absent = [], []
    for key, comp, path, recorded in table:
        if comp not in pins:
            raise Refusal(f"CHART_DEFAULTS names {comp!r}, which is not pinned in {PINS}")
        pin = pins[comp]
        actual = get(fetch(pin), *path)
        where = f"{comp} {pin.get('version')} values.yaml {'.'.join(path)}"
        if actual is None:
            absent.append(where)
        elif str(actual) != str(recorded):
            bad.append((key, where, recorded, actual))
    print(f"{len(table)} recorded chart default(s) checked against the pinned charts: "
          f"{len(table) - len(bad) - len(absent)} match, {len(bad)} drifted, {len(absent)} not carried")
    for key, where, recorded, actual in bad:
        print(f"::error::CHART_DEFAULTS[{key}] is stale: {where} is {actual!r}, the gate recorded "
              f"{recorded!r}. The gate would compare an unset leaf against a number the chart no "
              f"longer uses. Update CHART_DEFAULTS, and re-read what the change does to arms 1-3.")
    for where in absent:
        print(f"::warning::{where} is not in the pinned chart: the recorded default cannot be verified.")
    on = gateway_on_count(root) if absent else 0
    if absent and on:
        print(f"::error::{on} file(s) turn gateway mode on, but the pinned chart does not carry "
              f"{len(absent)} key(s) the gate relies on (above): the chart ignores that setting.")
    if bad or (absent and on):
        return 1
    print("ok: every recorded default that the pinned charts carry still matches")
    return 0


def guard_captured(root, fetch, table=None):
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        try:
            rc = guard_defaults(root, fetch, table)
        except Refusal as e:
            print(f"::error::check-gateway-mode-invariants: {e}")
            rc = 2
    return rc, buf.getvalue()


def main_guard(root):
    try:
        return guard_defaults(root)
    except Refusal as e:
        print(f"::error::check-gateway-mode-invariants: REFUSED (fail closed): {e}", file=sys.stderr)
        return 2


def run_captured(root, arms=None):
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        try:
            rc = run(root, arms)
        except Refusal as e:
            print(f"::error::check-gateway-mode-invariants: {e}")
            rc = 2
    return rc, buf.getvalue()


def main_run(root):
    try:
        return run(root)
    except Refusal as e:
        print(f"::error::check-gateway-mode-invariants: REFUSED (fail closed): {e}", file=sys.stderr)
        return 2


def self_test():
    real = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    ok = True

    def check(label, cond):
        nonlocal ok
        print(f"{'ok  ' if cond else 'FAIL'}  {label}")
        ok &= bool(cond)

    check("the gate has exactly three arms, 1 name / 2 namespace / 3 port",
          [l for l, _ in ARMS] == ["1 name", "2 namespace", "3 port"])
    real_pins = load_pins(real)
    check(f"the real pins carry both components, neither with its own namespace "
          f"(cpa={real_pins.get(CPA, {}).get('namespace')!r}, agp={real_pins.get(AGP, {}).get('namespace')!r})",
          CPA in real_pins and AGP in real_pins)

    def tree(cv, pin_ns=None, krateo=None, enabled=None):
        """A tree = the REAL chart/values.yaml + the REAL pins (optionally with a pin namespace
        added), plus one overlay carrying `cv` as clusters/fx/values.yaml."""
        d = tempfile.mkdtemp(prefix="gwinv-")
        for rel in (BASE_VALUES, PINS, "chart/values-agent-only.yaml"):
            os.makedirs(os.path.dirname(os.path.join(d, rel)), exist_ok=True)
            shutil.copy(os.path.join(real, rel), os.path.join(d, rel))
        if pin_ns:
            p = os.path.join(d, PINS)
            doc = yaml.safe_load(open(p, encoding="utf-8"))
            for c in doc["components"]:
                if c["name"] in pin_ns:
                    c["namespace"] = pin_ns[c["name"]]
            yaml.safe_dump(doc, open(p, "w", encoding="utf-8"))
        os.makedirs(os.path.join(d, "clusters", "fx"))
        overlay = {"componentValues": cv}
        if krateo:
            overlay["namespaces"] = {"krateo": krateo}
        yaml.safe_dump(overlay, open(os.path.join(d, "clusters", "fx", "values.yaml"), "w"))
        return d

    def cv(enabled=True, mcp="flux-schema-mcp-server", ent="flux-schema-mcp-server", cport=8080,
           aport=8080, cns=None, ans=None):
        cpa = {"schemaCatalog": {"mcpServer": mcp, "gateway": {"enabled": enabled, "port": cport}}}
        if cns:
            cpa["namespace"] = cns
        agp = {"gateway": {"port": aport},
               "extraMcpServers": [{"name": ent, "port": 443, "external": {"host": "schemas.fluxoperator.dev"}}]}
        if ans:
            agp["kagent"] = {"agentNamespace": ans}
        return {CPA: cpa, AGP: agp}

    def expect(label, rc_want, arm_want, *a, only=True, **kw):
        """Run end to end. A must-fail fixture must exit 1, name its arm, and name NO other arm."""
        d = tree(*a, **kw) if a else tree(**kw)
        rc, out = run_captured(d)
        named = {l for l, _ in ARMS if f"ARM {l} violated" in out}
        good = rc == rc_want and (named == ({arm_want} if arm_want else set()))
        check(f"{label} -> exit {rc} (want {rc_want}), arms named {sorted(named)}", good)
        if arm_want:
            msgs = [ln for ln in out.splitlines() if f"ARM {arm_want} violated" in ln]
            print(f"      failure message: {msgs[0] if msgs else out.strip()}")
        return d

    # FIXTURE 4: all satisfied -> PASS, and the arms really ran.
    d = tree(cv())
    rc, out = run_captured(d)
    check(f"4 all three satisfied -> exit {rc} (want 0), the arms ran on 1 file",
          rc == 0 and "1 with gateway mode on" in out)
    # FIXTURE 1: arm 1 violated alone.
    expect("1 mcpServer != the external entry's name", 1, "1 name", cv(mcp="schema-catalog"))
    expect("1b no entry carries an `external` key", 1, "1 name",
           {CPA: cv()[CPA], AGP: {"extraMcpServers": [{"name": "flux-schema-mcp-server", "port": 8080}]}})
    expect("1c mcpServer UNSET falls to the chart default, entry named otherwise", 1, "1 name",
           {CPA: {"schemaCatalog": {"gateway": {"enabled": True}}},
            AGP: cv(ent="other")[AGP]})
    # FIXTURE 2: arm 2 violated alone.
    expect("2a explicit keys differ", 1, "2 namespace", cv(cns="ns-a", ans="ns-b"))
    expect("2b BOTH KEYS UNSET, release namespaces differ (agp pinned to another namespace)",
           1, "2 namespace", cv(), pin_ns={AGP: "agp-ns"})
    expect("2c both keys unset, cpa pinned to another namespace", 1, "2 namespace", cv(),
           pin_ns={CPA: "cpa-ns"})
    expect("2d cpa key set, agp key unset: key differs from the agp release namespace",
           1, "2 namespace", cv(cns="elsewhere"))
    expect("2e agp key set, cpa unset, key differs from cpa release namespace",
           1, "2 namespace", cv(ans="elsewhere"))
    # arm 2 must PASS when the EFFECTIVE values agree, however they got there.
    expect("2f keys unset, releases differ from krateo but equal each other", 0, None, cv(),
           pin_ns={CPA: "same", AGP: "same"})
    expect("2g cpa key equals the agp pin's namespace, agp key unset", 0, None, cv(cns="agp-ns"),
           pin_ns={AGP: "agp-ns"})
    expect("2h namespaces.krateo moved, both unset -> both follow it", 0, None, cv(), krateo="other")
    # FIXTURE 3: arm 3 violated alone.
    expect("3 ports differ", 1, "3 port", cv(cport=8081, aport=8080))
    expect("3b cpa port unset (chart default 8080), agp port set to 9090", 1, "3 port",
           {CPA: {"schemaCatalog": {"mcpServer": "flux-schema-mcp-server", "gateway": {"enabled": True}}},
            AGP: cv(aport=9090)[AGP]})
    # FIXTURE 5: gateway off / absent with EVERYTHING wrong -> PASS, asserting nothing.
    wrong = cv(enabled=False, mcp="x", ent="y", cport=1, aport=2, cns="a", ans="b")
    d = expect("5a gateway.enabled false, name+ns+port all wrong", 0, None, wrong, pin_ns={AGP: "q"})
    check("5a asserted nothing (0 with gateway mode on)", "0 with gateway mode on" in run_captured(d)[1])
    absent = cv(mcp="x", ent="y", cport=1, aport=2, cns="a", ans="b")
    del absent[CPA]["schemaCatalog"]["gateway"]["enabled"]
    expect("5b gateway.enabled absent, everything wrong", 0, None, absent, pin_ns={AGP: "q"})
    # Helm truthiness: the string "false" is TRUE to the chart's `if`, so the gate must be on.
    expect('5c enabled: "false" (a string, TRUTHY in helm) with arm 3 wrong is judged', 1, "3 port",
           cv(enabled="false", cport=1))
    # An unresolvable release namespace refuses rather than guessing.
    d = tree(cv())
    doc = yaml.safe_load(open(os.path.join(d, PINS), encoding="utf-8"))
    doc["components"] = [c for c in doc["components"] if c["name"] != AGP]
    yaml.safe_dump(doc, open(os.path.join(d, PINS), "w"))
    rc, _ = run_captured(d)
    check(f"agp neither pinned nor appended -> exit {rc} (want 2, not a guess)", rc == 2)
    d = tree(cv())
    os.remove(os.path.join(d, PINS))
    rc, _ = run_captured(d)
    check(f"missing pins file fails closed -> exit {rc} (want 2)", rc == 2)
    d = tree(cv())
    os.remove(os.path.join(d, BASE_VALUES))
    rc, _ = run_captured(d)
    check(f"missing chart/values.yaml fails closed -> exit {rc} (want 2)", rc == 2)

    # ABLATION: delete each arm in turn; its own must-fail fixture must then PASS (the gate would
    # have gone blind), and the other arms must still catch their fixtures.
    fixtures = {
        "1 name": tree(cv(mcp="schema-catalog")),
        "2 namespace": tree(cv(), pin_ns={AGP: "agp-ns"}),
        "3 port": tree(cv(cport=8081)),
    }
    for label, _ in ARMS:
        reduced = [a for a in ARMS if a[0] != label]
        rc_own, _ = run_captured(fixtures[label], reduced)
        rc_full, _ = run_captured(fixtures[label])
        others = [run_captured(fixtures[o], reduced)[0] for o in fixtures if o != label]
        check(f"ablation: without arm {label} its fixture goes {rc_full}->{rc_own} (want 1->0), "
              f"the other arms still fail theirs {others}",
              rc_full == 1 and rc_own == 0 and all(r == 1 for r in others))

    # THE GUARD ON CHART_DEFAULTS. A fake `fetch` stands in for helm pull: it returns what a chart
    # carrying exactly the recorded defaults would have.
    def chart_with(table):
        def fetch(pin):
            out = {}
            for _, comp, path, val in table:
                if comp == pin["name"]:
                    node = out
                    for k in path[:-1]:
                        node = node.setdefault(k, {})
                    node[path[-1]] = val
            return out
        return fetch

    d0 = tree(cv(enabled=False))
    rc, out = guard_captured(d0, chart_with(CHART_DEFAULTS))
    check(f"G1 charts carry exactly the recorded defaults -> exit {rc} (want 0)",
          rc == 0 and "3 match, 0 drifted, 0 not carried" in out)
    corrupt = [(k, c, p, (9999 if isinstance(v, int) else "corrupted")) if k == "agp.port" else (k, c, p, v)
               for k, c, p, v in CHART_DEFAULTS]
    rc, out = guard_captured(d0, chart_with(CHART_DEFAULTS), corrupt)
    msg = next((ln for ln in out.splitlines() if "is stale" in ln), out.strip())
    check(f"G2 a CORRUPTED recorded default (agp.port=9999) is refused -> exit {rc} (want 1), "
          f"message names path, recorded and actual",
          rc == 1 and "agentgateway-policies" in msg and "gateway.port" in msg and "9999" in msg
          and "8080" in msg)
    print(f"      failure message: {msg}")
    moved = [(k, c, p, 8081 if k == "cpa.port" else v) for k, c, p, v in CHART_DEFAULTS]
    rc, out = guard_captured(d0, chart_with(moved))
    check(f"G3 the CHART moves (cpa gateway.port 8080 -> 8081) -> exit {rc} (want 1)",
          rc == 1 and "CHART_DEFAULTS[cpa.port] is stale" in out)
    cpa_less = [r for r in CHART_DEFAULTS if r[1] != CPA]
    rc, out = guard_captured(d0, chart_with(cpa_less))
    check(f"G4 pinned cpa lacks the keys, gateway mode off everywhere -> exit {rc} (want 0), warned",
          rc == 0 and out.count("::warning::") == 2)
    rc, out = guard_captured(tree(cv()), chart_with(cpa_less))
    check(f"G5 pinned cpa lacks the keys while a file turns gateway mode on -> exit {rc} (want 1)",
          rc == 1 and "chart ignores that setting" in out)
    def dead(pin):
        raise Refusal("cannot pull")
    rc, _ = guard_captured(d0, dead)
    check(f"G6 a chart that cannot be pulled fails closed -> exit {rc} (want 2)", rc == 2)
    rc, _ = guard_captured(d0, chart_with(CHART_DEFAULTS), CHART_DEFAULTS + [("x", "no-such", ("a",), 1)])
    check(f"G7 CHART_DEFAULTS naming an unpinned component refuses -> exit {rc} (want 2)", rc == 2)
    # the real pins really contain what the table needs, and its keys feed resolve()
    check("every CHART_DEFAULTS component is pinned in the real pins",
          all(c in real_pins for _, c, _, _ in CHART_DEFAULTS))

    rc, out = run_captured(real)
    check(f"real tree -> exit {rc} (want 0)", rc == 0)
    print(out.strip().splitlines()[0] if out.strip() else "(no output)")
    return 0 if ok else 1


def main():
    args = _parse_args(sys.argv[1:])
    if args.self_test:
        return self_test()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if args.root is not None:
        root = os.path.abspath(args.root)
    if args.chart_defaults:
        return main_guard(root)
    return main_run(root)


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-gateway-mode-invariants.py", allow_abbrev=False,
                                 description='gateway-mode-invariants gate. With no arguments, runs the gate against this checkout.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--root", metavar="DIR", help="run the gate against the tree rooted at DIR instead of this checkout")
    ap.add_argument("--chart-defaults", action="store_true", help="run the chart-defaults guard instead of the main check")
    return ap.parse_args(argv)


if __name__ == "__main__":
    sys.exit(main())
