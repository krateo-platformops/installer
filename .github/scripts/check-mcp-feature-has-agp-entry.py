#!/usr/bin/env python3
"""Every MCP-serving component whose feature is ON must be in agentgateway-policies' effective MCP list.

WHY. componentValues.agentgateway-policies.mcpServerDefaults.front is {enabled: true} in
chart/values.yaml, so every in-cluster agp entry renders a `-front` HTTPRoute + ExternalName Service.
A component with its feature ON and NO agp entry gets no front at all: no error, just an MCP server
nothing routes to.

THE EFFECTIVE LIST IS RENDERED, NOT READ FROM DEFAULTS. The installer sets `extraMcpServers` and does
not set `mcpServers`, so the in-cluster list is the pinned chart's own default. This gate pulls the
PINNED agentgateway-policies chart (version and repo from the pin) and `helm template`s it with the
scenario's own componentValues.agentgateway-policies, so the union is computed the way the chart does
it and there is no second copy of agp's list to drift. Names are read from each rendered
AgentgatewayBackend's `spec.mcp.targets[].name` (the entry's own `name` field), NEVER from a rendered
metadata.name: those are truncated at 63 characters and, from agp 0.8.2 (#201), hash-suffixed.

THE MAP. COMPONENT_ENTRY below is the declared component -> entry mapping; string equality is not
used, so a rename fails loudly. A pinned component that is MCP-serving by kind (`...McpServer`) or name
(`...-mcp-server`) but is NOT in the map is REFUSED once its feature is on: nobody declared where it is
routed. A map key that is no longer a pinned component is REFUSED too. Components marked
`mcpBackend: true` that are neither mapped nor derived are listed NOT-DERIVED (genuinely not MCP
servers, e.g. core-provider-agent), not asserted. The derivation could still miss an MCP server whose
kind and name say nothing and that is not in the map; declare it in the map.

mcpEntry. agentiko-mcp-server is not an mcpServers entry: the chart routes it via `mcpEntry.backend`.
That route is accepted when the INSTALLER's componentValues set mcpEntry.enabled true and backend to the
component name (the chart default is off, so unset means off).

GATING. Checked only when the component's `feature` AND every `requiresFeatures` entry are truthy (helm
truthiness) in the scenario's merged values. Scenarios: chart/values.yaml, and chart/values.yaml + each
profile in OVERLAYS (the agent-only profile and the full example). The rest is printed SKIPPED with the
feature that is off.

registerOnly. A pinned component that a scenario's own `components` list marks `registerOnly: true` is
registered but not installed (Pass A registers it, Pass B never emits it), so it needs no route: it is
SKIPPED, and the line names the file that says so ("registerOnly in <file>"), so an omission stays
visible. Only an explicit `registerOnly: true` counts; another name, `false` or no entry does not. A
component that is registerOnly AND routed (mcpEntry enabled with its backend) is REFUSED as a
contradiction: one of the two statements is wrong. Per-cluster
`components:` overrides (clusters/demo) are not evaluated. External entries (static.host, no
backendRef) are exempt: no in-cluster component, no front by design.

EXIT: 0 clean | 1 REFUSED (a real violation) | 2 ENVIRONMENT (could not evaluate: pull or render
failed, unreadable file, empty set, positive control failed). A pull failure must never read as a
missing entry (#1465).

    check-mcp-feature-has-agp-entry.py            run on the tree (needs helm + registry login)
    check-mcp-feature-has-agp-entry.py --self-test
"""
import copy
import os
import pathlib
import subprocess
import sys
import tempfile

import yaml

BASE = "chart/values.yaml"
OVERLAYS = ["chart/values-agent-only.yaml", "examples/kind-full-profile/values-full.yaml"]
PINS = "chart/files/component-pins.min.yaml"
AGP = "agentgateway-policies"
SUFFIX = "-mcp-server"
# The positive control: with no installer `mcpServers`, the render must contain this entry name, else
# the render read the wrong thing (or an empty list) and every component would look unroutable.
EXPECT = "repo-mcp-server"
MCP_ENTRY = "<mcpEntry.backend>"

# DECLARED component (pin name) -> agp entry `name`. NOT string equality: a rename must fail here.
# builder-gate is NOT mapped here: it is not a pinned component with an MCP kind/name, so this gate
# never derives it. Its three `extraMcpServers` entries (tokenPassthrough: true) live in
# chart/values.yaml, named builder-gate-blueprint-builder, builder-gate-controller-builder and
# builder-gate-portal-builder. THE `-builder` SUFFIX MATTERS: an entry name is the `x-kagent-host`
# value and must equal the builder-gate Service name, which comes from each cluster's
# `instances[].name` (the chart defaults `instances: []`, so the chart alone cannot tell you the
# names). Source: the live Services on krateo-057, builder-gate-blueprint-builder,
# builder-gate-controller-builder, builder-gate-portal-builder. A wrong name renders fine, passes
# every structural check, and routes to a host that does not exist.
# The `kagent-tools` entry fronts the RemoteMCPServer `kagent-tool-server`, which is not itself a
# pin; the pin that carries it is `kagent`.
# structure-graph-mcp-server is mapped from agp 0.8.2, whose default `mcpServers` carries an entry
# named exactly `structure-graph-mcp-server` (port 8080, path /mcp, StreamableHTTP).
# agentiko-portal-mcp-server is mapped from agp 0.8.6, whose default `mcpServers` carries `agentiko-portal`.
COMPONENT_ENTRY = {
    "repo-mcp-server": "repo-mcp-server",
    "config-refs-mcp-server": "config-refs",
    "agentiko-portal-mcp-server": "agentiko-portal",
    "clickhouse-mcp-server": "clickhouse-mcp-server",
    "kagent": "kagent-tools",
    "agentiko-mcp-server": MCP_ENTRY,
    "structure-graph-mcp-server": "structure-graph-mcp-server",
}


class Environment(Exception):
    pass


def truthy(v):
    return bool(v) if v is not None else False


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in over.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            docs = [d for d in yaml.safe_load_all(fh) if isinstance(d, dict)]
    except (OSError, yaml.YAMLError) as e:
        raise Environment(f"cannot read {path}: {e}")
    if not docs:
        raise Environment(f"{path} holds no mapping")
    return docs[0]


def derived(c):
    return str(c.get("kind", "")).endswith("McpServer") or str(c.get("name", "")).endswith(SUFFIX)


class HelmRender:
    """Pull the pinned chart once; render it per scenario. Every failure is Environment."""

    def __init__(self, pin):
        self.pin, self.td, self.dir = pin, tempfile.TemporaryDirectory(), None

    def _pull(self):
        pin = self.pin
        repo, chart, ver = pin.get("repo"), pin.get("chart") or pin["name"], str(pin.get("version") or "")
        if not repo or not ver:
            raise Environment(f"pin {pin.get('name')!r} has no repo/version to pull")
        try:
            r = subprocess.run(["helm", "pull", f"{repo}/{chart}", "--version", ver, "--untar",
                                "--untardir", self.td.name], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Environment(f"helm pull {chart} {ver}: {e}")
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1]
            raise Environment(f"cannot pull {chart} {ver} from {repo}: {tail}")
        dirs = [d for d in pathlib.Path(self.td.name).iterdir() if d.is_dir()]
        if len(dirs) != 1:
            raise Environment(f"helm pull {chart} {ver} did not yield exactly one chart directory")
        self.dir = dirs[0]

    def __call__(self, values):
        if self.dir is None:
            self._pull()
        vf = pathlib.Path(self.td.name) / "scenario-values.yaml"
        vf.write_text(yaml.safe_dump(values or {}), encoding="utf-8")
        try:
            r = subprocess.run(["helm", "template", "agp", str(self.dir), "-f", str(vf)],
                               capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Environment(f"helm template: {e}")
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1]
            raise Environment(f"helm template of the pinned chart failed: {tail}")
        try:
            return [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]
        except yaml.YAMLError as e:
            raise Environment(f"helm template output unparseable: {e}")


def rendered_entries(docs):
    """entry name -> 'external' | 'in-cluster', from AgentgatewayBackend spec.mcp.targets[].name.
    NEVER from metadata.name (truncated / hash-suffixed)."""
    out = {}
    for d in docs:
        if d.get("kind") != "AgentgatewayBackend":
            continue
        for t in ((d.get("spec") or {}).get("mcp") or {}).get("targets") or []:
            if isinstance(t, dict) and t.get("name"):
                st = t.get("static") or {}
                out[t["name"]] = "external" if st.get("host") and not st.get("backendRef") else "in-cluster"
    return out


def register_only(merged, origin=None):
    """name -> where the scenario says registerOnly: true. `origin` (name -> file label) is filled by
    scenarios() for the overlay files; a mapping that came from the merged values alone is labelled
    by the scenario."""
    out = {}
    for e in merged.get("components") or []:
        if isinstance(e, dict) and e.get("name") and e.get("registerOnly") is True:
            out[str(e["name"])] = (origin or {}).get(str(e["name"])) or "the scenario values"
    return out


def agp_values(merged):
    return (merged.get("componentValues") or {}).get(AGP) or {}


def evaluate(label, pins, merged, render, origin=None):
    """Return (lines, refused). Raises Environment."""
    icv = agp_values(merged)
    eff = rendered_entries(render(icv))
    if not eff:
        raise Environment("the rendered agp chart has no MCP backends (empty effective set)")
    if "mcpServers" not in icv and EXPECT not in eff:
        raise Environment(
            f"positive control failed: the render has {sorted(eff)} and must contain {EXPECT!r}; "
            f"the render read the wrong thing, or the chart moved its list")
    feats = merged.get("features")
    if not isinstance(feats, dict):
        raise Environment(f"{label}: no `features` mapping in the merged values")
    mcp_entry = icv.get("mcpEntry") or {}
    reg = register_only(merged, origin)
    lines = [f"  effective set from render ({len(eff)}): " + ", ".join(
        f"{n} [{k}]" for n, k in sorted(eff.items()))]
    refused, by_name = [], {c["name"]: c for c in pins}
    for k in COMPONENT_ENTRY:
        if k not in by_name:
            refused.append(k)
            lines.append(f"  REFUSED  map row {k!r} names a component that is no longer pinned: "
                         f"a rename or removal must update COMPONENT_ENTRY")
    for c in pins:
        name = c["name"]
        if name not in COMPONENT_ENTRY and not derived(c):
            if c.get("mcpBackend"):
                lines.append(f"  NOT-DERIVED {name}: mcpBackend=true, not in the map, kind/name say "
                             f"not an MCP server; listed, not asserted")
            continue
        need = [c.get("feature")] + list(c.get("requiresFeatures") or [])
        off = [f for f in need if f and not truthy(feats.get(f))]
        if off:
            lines.append(f"  SKIPPED  {name}: feature {off[0]} is OFF (not checked)")
            continue
        want = COMPONENT_ENTRY.get(name)
        if name in reg:
            if want == MCP_ENTRY and truthy(mcp_entry.get("enabled")) and mcp_entry.get("backend") == name:
                refused.append(name)
                lines.append(f"  REFUSED  {name}: registerOnly in {reg[name]} (never installed) AND the installer's "
                             f"mcpEntry routes to it (enabled, backend {name!r}): contradiction, one of the two is wrong")
            else:
                lines.append(f"  SKIPPED  {name}: registerOnly in {reg[name]} (registered, not installed: "
                             f"no route needed)")
            continue
        if want is None:
            refused.append(name)
            lines.append(f"  REFUSED  {name}: feature {c.get('feature')} is ON, it looks like an MCP "
                         f"server, and COMPONENT_ENTRY does not declare its agp entry")
        elif want == MCP_ENTRY:
            if truthy(mcp_entry.get("enabled")) and mcp_entry.get("backend") == name:
                lines.append(f"  ok       {name} -> mcpEntry.backend (enabled, installer values)")
            else:
                refused.append(name)
                lines.append(f"  REFUSED  {name}: feature {c.get('feature')} is ON but the installer's "
                             f"mcpEntry is not enabled with backend {name!r}")
        elif want in eff:
            tag = "exempt" if eff[want] == "external" else "ok"
            lines.append(f"  {tag:<8} {name} -> entry {want!r} (rendered)")
        else:
            refused.append(name)
            lines.append(f"  REFUSED  {name}: feature {c.get('feature')} is ON but the rendered agp has "
                         f"no MCP entry {want!r}: the gateway has nothing to route")
    return lines, refused


def scenarios(root):
    """(label, merged values, registerOnly origin). The origin is the overlay file that sets the entry."""
    base = load(os.path.join(root, BASE))
    out = [(BASE, base, register_only(base, {n: BASE for n in register_only(base)}))]
    for o in OVERLAYS:
        ov = load(os.path.join(root, o))
        out.append((f"{BASE} + {o}", deep_merge(base, ov), register_only(ov, {n: o for n in register_only(ov)})))
    return out


def run(root, make_render=HelmRender):
    pins = load(os.path.join(root, PINS)).get("components")
    if not isinstance(pins, list) or not pins:
        raise Environment(f"{PINS} has no components list")
    agp = next((c for c in pins if c.get("name") == AGP), None)
    if not agp:
        raise Environment(f"{AGP} is not pinned in {PINS}")
    render = make_render(agp)
    print(f"agp chart {agp.get('version')} from {agp.get('repo')}, rendered per scenario")
    refused = False
    for label, merged, origin in scenarios(root):
        print(f"scenario {label}")
        lines, bad = evaluate(label, pins, merged, render, origin)
        print("\n".join(lines))
        refused = refused or bool(bad)
    return 1 if refused else 0


def main_run(root, make_render=HelmRender):
    try:
        rc = run(root, make_render)
    except Environment as e:
        print(f"ENVIRONMENT: cannot evaluate, this is NOT a finding about the tree: {e}")
        return 2
    print("REFUSED: a feature is on whose MCP server has no agentgateway-policies entry" if rc else "OK")
    return rc


def self_test():
    ok = True

    def check(label, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + label)
        ok = ok and cond

    def be(name, host=None, meta=None):
        st = {"host": host} if host else {"backendRef": {"name": name}}
        return {"kind": "AgentgatewayBackend", "metadata": {"name": meta or "TRUNC"},
                "spec": {"mcp": {"targets": [{"name": name, "static": st}]}}}

    DOCS = [be("repo-mcp-server"), be("config-refs"), be("kagent-tools"), be("flux", host="x.dev")]
    comps = lambda *cs: list(cs)
    C = lambda name, feat, **kw: dict(name=name, kind="XMcpServer", feature=feat, **kw)

    def ev(pins, feats, vals=None, docs=DOCS, pad=True, components=None, out=None):
        # every map row must name a pinned component, so pad with off-feature stubs for the rest
        if pad:
            have = {c["name"] for c in pins}
            pins = pins + [dict(name=k, kind="XMcpServer", feature="off") for k in COMPONENT_ENTRY
                           if k not in have]
        merged = {"features": feats, "componentValues": {AGP: vals or {}}}
        if components is not None:
            merged["components"] = components
        try:
            lines, bad = evaluate("t", pins, merged, lambda v: docs,
                                  {n: "values-x.yaml" for n in register_only(merged)})
            if out is not None:
                out.extend(lines)
            return "refused" if bad else "pass"
        except Environment:
            return "environment"

    R = C("repo-mcp-server", "a")
    check("S1 feature on + entry present -> pass", ev([R], {"a": True}) == "pass")
    check("S2 feature on + entry ABSENT from the render -> refused (failing case)",
          ev([C("clickhouse-mcp-server", "a")], {"a": True}) == "refused")
    check("S3 feature off + entry absent -> skipped, pass",
          ev([C("clickhouse-mcp-server", "a")], {"a": False}) == "pass")
    check("S4 external entry rendered -> exempt, no component needed",
          rendered_entries(DOCS)["flux"] == "external" and ev([R], {"a": True}) == "pass")
    check("S5 empty effective set -> environment", ev([R], {"a": True}, docs=[]) == "environment")
    check("S6 render lacks the control name -> environment, not refused",
          ev([R], {"a": True}, docs=[be("kagent-tools")]) == "environment")
    check("S7 mapped name differs (config-refs-mcp-server -> config-refs) -> pass",
          ev([C("config-refs-mcp-server", "a")], {"a": True}) == "pass")
    check("S8 kagent -> kagent-tools via the map: was NOT-DERIVED, now asserted -> pass",
          ev([dict(name="kagent", kind="Kagent", mcpBackend=True, feature="a")], {"a": True}) == "pass")
    check("S8b kagent-tools missing from the render -> refused",
          ev([dict(name="kagent", kind="Kagent", mcpBackend=True, feature="a")], {"a": True},
             docs=[be("repo-mcp-server")]) == "refused")
    check("S9 unmapped, kind/name says MCP, feature on -> REFUSED (nobody declared it)",
          ev([C("some-unmapped-mcp-server", "a")], {"a": True}) == "refused")
    check("S10 unmapped + feature off -> skipped",
          ev([C("some-unmapped-mcp-server", "a")], {"a": False}) == "pass")
    check("S10b structure-graph-mcp-server is mapped: entry present -> pass, absent -> refused",
          ev([C("structure-graph-mcp-server", "a")], {"a": True},
             docs=DOCS + [be("structure-graph-mcp-server")]) == "pass"
          and ev([C("structure-graph-mcp-server", "a")], {"a": True}) == "refused")
    check("S11 map row whose component is no longer pinned -> refused (rename fails loudly)",
          ev([R], {"a": True}, pad=False) == "refused")
    check("S12 mcpEntry enabled naming the component -> pass; not enabled -> refused",
          ev([C("agentiko-mcp-server", "a")], {"a": True},
             {"mcpEntry": {"enabled": True, "backend": "agentiko-mcp-server"}}) == "pass"
          and ev([C("agentiko-mcp-server", "a")], {"a": True},
                 {"mcpEntry": {"backend": "agentiko-mcp-server"}}) == "refused")
    check("S13 match is on spec.mcp.targets[].name, NOT metadata.name (hash-suffixed name -> pass)",
          ev([R], {"a": True}, docs=[be("repo-mcp-server", meta="agentgateway-policies-mcp-5f0bc182"),
                                     be("config-refs"), be("kagent-tools")]) == "pass")
    check("S14 mcpBackend-only, unmapped, not MCP-named -> NOT-DERIVED, no refusal",
          ev([dict(name="core-provider-agent", kind="CoreProviderAgent", mcpBackend=True, feature="a")],
             {"a": True}) == "pass")

    M = C("agentiko-mcp-server", "a")
    ENTRY_OFF = {"mcpEntry": {"backend": "agentiko-mcp-server"}}
    ENTRY_ON = {"mcpEntry": {"enabled": True, "backend": "agentiko-mcp-server"}}
    ro = lambda **kw: [dict(name="agentiko-mcp-server", **kw)]
    check("S18 no entry, feature on, mcpEntry off -> refused (the starting point)",
          ev([M], {"a": True}, ENTRY_OFF) == "refused")
    check("S19 registerOnly true in the scenario's components -> skipped, pass",
          ev([M], {"a": True}, ENTRY_OFF, components=ro(registerOnly=True)) == "pass")
    seen = []
    ev([M], {"a": True}, ENTRY_OFF, components=ro(registerOnly=True), out=seen)
    check("S20 the skip is NAMED with its reason and file", any(
        "SKIPPED  agentiko-mcp-server: registerOnly in values-x.yaml" in l for l in seen))
    check("S21 registerOnly false -> still refused",
          ev([M], {"a": True}, ENTRY_OFF, components=ro(registerOnly=False)) == "refused")
    check("S22 registerOnly for ANOTHER component -> still refused",
          ev([M], {"a": True}, ENTRY_OFF,
             components=[dict(name="some-other-component", registerOnly=True)]) == "refused")
    check("S23 components entry without registerOnly -> still refused",
          ev([M], {"a": True}, ENTRY_OFF, components=ro(version="1.0.0")) == "refused")
    check("S24 registerOnly AND routed (mcpEntry on, its backend) -> refused as a contradiction",
          ev([M], {"a": True}, ENTRY_ON, components=ro(registerOnly=True)) == "refused")
    seen = []
    ev([M], {"a": True}, ENTRY_ON, components=ro(registerOnly=True), out=seen)
    check("S25 the contradiction is named", any("contradiction" in l for l in seen))
    check("S26 routed and NOT registerOnly -> pass (unchanged)",
          ev([M], {"a": True}, ENTRY_ON) == "pass")
    check("S27 registerOnly skips only the named component: another unrouted one is still refused",
          ev([M, C("clickhouse-mcp-server", "a")], {"a": True}, ENTRY_OFF, components=ro(registerOnly=True)) == "refused")

    def dead(pin):
        def r(values):
            raise Environment("cannot pull")
        return r
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "chart/files"))
        pathlib.Path(td, BASE).write_text("features: {a: true}\n")
        for ov in OVERLAYS:
            os.makedirs(os.path.dirname(os.path.join(td, ov)), exist_ok=True)
            pathlib.Path(td, ov).write_text("features: {a: true}\n")
        agp = {"name": AGP, "version": "1", "repo": "oci://x"}
        pins = lambda *cs: pathlib.Path(td, PINS).write_text(yaml.safe_dump({"components": [agp, *cs]}))
        # every COMPONENT_ENTRY key is pinned, features off except `a`
        full = [dict(name=k, kind="XMcpServer", feature="off") for k in COMPONENT_ENTRY]
        pins(*full)
        rc = main_run(td, dead)
        check(f"S15 a failed pull/render is ENVIRONMENT (exit {rc}, want 2), not REFUSED", rc == 2)
        rc = main_run(td, lambda pin: (lambda v: DOCS))
        check(f"S16 whole tree, good render -> exit {rc} (want 0)", rc == 0)
        next(c for c in full if c["name"] == "clickhouse-mcp-server")["feature"] = "a"
        pins(*full)
        rc = main_run(td, lambda pin: (lambda v: DOCS))
        check(f"S17 whole tree, enabled component missing -> REFUSED exit {rc} (want 1)", rc == 1)
        # the same tree, but the LAST overlay (the full example) states the omission: that scenario passes, the others still refuse
        pathlib.Path(td, OVERLAYS[-1]).write_text(
            "features: {a: true}\ncomponents: [{name: clickhouse-mcp-server, registerOnly: true}]\n")
        rc = main_run(td, lambda pin: (lambda v: DOCS))
        check(f"S28 whole tree: registerOnly in one overlay does not excuse the other scenarios, exit {rc} (want 1)", rc == 1)
        for ov in OVERLAYS:
            pathlib.Path(td, ov).write_text(
                "features: {a: true}\ncomponents: [{name: clickhouse-mcp-server, registerOnly: true}]\n")
        pathlib.Path(td, BASE).write_text(
            "features: {a: true}\ncomponents: [{name: clickhouse-mcp-server, registerOnly: true}]\n")
        rc = main_run(td, lambda pin: (lambda v: DOCS))
        check(f"S29 whole tree: every scenario states the omission -> exit {rc} (want 0)", rc == 0)
    print("self-test " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


def main():
    if "--self-test" in sys.argv:
        return self_test()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return main_run(root)


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-mcp-feature-has-agp-entry.py", allow_abbrev=False,
                                 description='mcp-feature-has-agp-entry gate. With no arguments, runs the gate.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    sys.exit(main())
