#!/usr/bin/env python3
"""Every MCP-serving component whose feature is ON must be in agentgateway-policies' effective MCP list.

WHY. componentValues.agentgateway-policies.mcpServerDefaults.front is {enabled: true} in
chart/values.yaml, so every in-cluster agp entry renders a `-front` HTTPRoute + ExternalName Service.
A component with its feature ON and NO agp entry gets no front at all: no error, just an MCP server
nothing routes to.

THE EFFECTIVE LIST is NOT in chart/values.yaml. The installer sets `extraMcpServers` (one external
entry) and does not set `mcpServers`, so the in-cluster list is the pinned agp chart's OWN DEFAULT
`mcpServers`. This gate pulls the pinned chart (`helm pull`, repo from the pin) and computes
    effective = (installer componentValues.agentgateway-policies.mcpServers
                 if set, else the chart's default mcpServers)
                + chart default extraMcpServers + installer extraMcpServers
(a list the installer sets REPLACES the chart's, helm rules; extraMcpServers is appended by the chart).

WHICH COMPONENTS ARE "MCP-SERVING". DERIVED from chart/files/component-pins.min.yaml: `kind` ends in
`McpServer`, or `name` ends in `-mcp-server`. THIS COULD MISS a component that serves MCP under
neither a matching kind nor name. As a tripwire, components marked `mcpBackend: true` (the roll-guard
marker) that this derivation does NOT pick up are printed as NOT-DERIVED on every run, so a reader sees
what was not checked (today: kagent, whose tool server the chart lists as `kagent-tools`, and
core-provider-agent). They are listed, not asserted.

NAME MATCH. Entry names are not the component names (config-refs-mcp-server -> `config-refs`). Both
sides are compared with a trailing `-mcp-server` removed. A component may instead be routed by the
chart's `mcpEntry` (backend: <component name>, enabled: true): agentiko-mcp-server is served that way,
not through mcpServers. That route is accepted only if the effective mcpEntry is enabled and names it.

GATING. A component is checked only when its `feature` AND every `requiresFeatures` entry are truthy
(helm truthiness) in the scenario's merged values. Scenarios: chart/values.yaml, and chart/values.yaml
+ chart/values-agent-only.yaml. Everything else is printed SKIPPED with the feature that is off.
Per-cluster `components:` overrides (clusters/demo) are NOT evaluated.

EXIT: 0 clean | 1 REFUSED (a real violation) | 2 ENVIRONMENT (could not evaluate: pull failed,
unreadable file, empty effective set). A pull failure must never read as a missing entry (#1465).

    check-mcp-feature-has-agp-entry.py                run on the tree (needs helm + registry login)
    check-mcp-feature-has-agp-entry.py --chart-values FILE   use FILE as the agp chart values.yaml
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
OVERLAYS = ["chart/values-agent-only.yaml"]
PINS = "chart/files/component-pins.min.yaml"
AGP = "agentgateway-policies"
SUFFIX = "-mcp-server"
# The positive control: a name the chart's default list must contain, else the pull read the wrong
# thing (or an empty list) and every component would look unroutable.
EXPECT = "repo"


class Environment(Exception):
    pass


def norm(name):
    name = str(name)
    return name[: -len(SUFFIX)] if name.endswith(SUFFIX) else name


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


def derive_mcp(pins):
    """(serving, not_derived): serving = components whose kind/name says MCP server."""
    serving, other = [], []
    for c in pins:
        if str(c.get("kind", "")).endswith("McpServer") or str(c.get("name", "")).endswith(SUFFIX):
            serving.append(c)
        elif c.get("mcpBackend"):
            other.append(c)
    return serving, other


def helm_pull_values(pin):
    repo, chart, ver = pin.get("repo"), pin.get("chart") or pin["name"], str(pin.get("version") or "")
    if not repo or not ver:
        raise Environment(f"pin {pin.get('name')!r} has no repo/version to pull")
    with tempfile.TemporaryDirectory() as td:
        try:
            r = subprocess.run(["helm", "pull", f"{repo}/{chart}", "--version", ver, "--untar",
                                "--untardir", td], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Environment(f"helm pull {chart} {ver}: {e}")
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1]
            raise Environment(f"cannot pull {chart} {ver} from {repo}: {tail}")
        dirs = [d for d in pathlib.Path(td).iterdir() if d.is_dir()]
        if len(dirs) != 1 or not (dirs[0] / "values.yaml").is_file():
            raise Environment(f"helm pull {chart} {ver} did not yield one chart with a values.yaml")
        try:
            return yaml.safe_load((dirs[0] / "values.yaml").read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            raise Environment(f"{chart} {ver} values.yaml unparseable: {e}")


def entries(lst, origin):
    out = {}
    for e in lst or []:
        if isinstance(e, dict) and e.get("name"):
            out[norm(e["name"])] = (e["name"], origin, "external" if e.get("external") else "in-cluster")
    return out


def effective(chart_vals, merged):
    """name -> (entry name, origin, kind). Raises Environment on an empty set or a failed control."""
    defaults = entries(chart_vals.get("mcpServers"), "agp chart default mcpServers")
    if not defaults or EXPECT not in defaults:
        raise Environment(
            f"positive control failed: the agp chart's default mcpServers has {sorted(defaults)} and "
            f"must contain {EXPECT!r}; the pull read the wrong thing, or the chart moved its list")
    icv = (merged.get("componentValues") or {}).get(AGP) or {}
    eff = {}
    if "mcpServers" in icv and icv["mcpServers"] is not None:
        eff.update(entries(icv["mcpServers"], "installer mcpServers (REPLACES chart default)"))
    else:
        eff.update(defaults)
    eff.update(entries(chart_vals.get("extraMcpServers"), "agp chart default extraMcpServers"))
    eff.update(entries(icv.get("extraMcpServers"), "installer extraMcpServers"))
    if not eff:
        raise Environment("effective MCP server set is empty")
    entry = copy.deepcopy(chart_vals.get("mcpEntry") or {})
    entry = deep_merge(entry, icv.get("mcpEntry") or {})
    return eff, entry


def evaluate(label, pins, merged, chart_vals):
    """Return (lines, refused). Raises Environment."""
    eff, mcp_entry = effective(chart_vals, merged)
    serving, other = derive_mcp(pins)
    feats = merged.get("features")
    if not isinstance(feats, dict):
        raise Environment(f"{label}: no `features` mapping in the merged values")
    lines = [f"  effective set ({len(eff)}): " + ", ".join(
        f"{v[0]} [{v[2]}; {v[1]}]" for v in sorted(eff.values()))]
    refused = []
    for c in serving:
        name, need = c["name"], [c.get("feature")] + list(c.get("requiresFeatures") or [])
        off = [f for f in need if f and not truthy(feats.get(f))]
        if off:
            lines.append(f"  SKIPPED  {name}: feature {off[0]} is OFF (not checked)")
            continue
        hit = eff.get(norm(name))
        if hit:
            how = "exempt (external, no front by design)" if hit[2] == "external" else "ok"
            lines.append(f"  {how:<8} {name} -> entry {hit[0]!r} ({hit[1]})")
        elif truthy(mcp_entry.get("enabled")) and mcp_entry.get("backend") == name:
            lines.append(f"  ok       {name} -> mcpEntry.backend (enabled)")
        else:
            refused.append(name)
            lines.append(f"  REFUSED  {name}: feature {c.get('feature')} is ON but no entry "
                         f"{norm(name)!r} (or {name!r}) in the effective MCP set and no enabled "
                         f"mcpEntry.backend names it: the gateway has nothing to route")
    for c in other:
        lines.append(f"  NOT-DERIVED {c['name']}: mcpBackend=true but kind/name say not an MCP server; "
                     f"listed, not asserted")
    return lines, refused


def scenarios(root):
    base = load(os.path.join(root, BASE))
    out = [(BASE, base)]
    for o in OVERLAYS:
        out.append((f"{BASE} + {o}", deep_merge(base, load(os.path.join(root, o)))))
    return out


def run(root, fetch=helm_pull_values):
    pins_doc = load(os.path.join(root, PINS))
    pins = pins_doc.get("components")
    if not isinstance(pins, list) or not pins:
        raise Environment(f"{PINS} has no components list")
    agp = next((c for c in pins if c.get("name") == AGP), None)
    if not agp:
        raise Environment(f"{AGP} is not pinned in {PINS}")
    chart_vals = fetch(agp)
    print(f"agp chart {agp.get('version')} pulled from {agp.get('repo')}")
    refused = False
    for label, merged in scenarios(root):
        print(f"scenario {label}")
        lines, bad = evaluate(label, pins, merged, chart_vals)
        print("\n".join(lines))
        refused = refused or bool(bad)
    return 1 if refused else 0


def main_run(root, fetch=helm_pull_values):
    try:
        rc = run(root, fetch)
    except Environment as e:
        print(f"ENVIRONMENT: cannot evaluate, this is NOT a finding about the tree: {e}")
        return 2
    if rc:
        print("REFUSED: a feature is on whose MCP server has no agentgateway-policies entry")
    else:
        print("OK")
    return rc


def self_test():
    ok = True

    def check(label, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + label)
        ok = ok and cond

    def comp(name, feature, **kw):
        return dict(name=name, kind="XMcpServer", feature=feature, **kw)

    chart = {"mcpServers": [{"name": "repo-mcp-server"}, {"name": "config-refs"}],
             "extraMcpServers": [], "mcpEntry": {"enabled": False, "backend": "kagent"}}

    def ev(pins, feats, vals=None, chart_vals=chart):
        merged = {"features": feats, "componentValues": {AGP: vals or {}}}
        try:
            _, bad = evaluate("t", pins, merged, chart_vals)
            return "refused" if bad else "pass"
        except Environment:
            return "environment"

    P = [comp("repo-mcp-server", "a")]
    check("S1 feature on + entry present -> pass", ev(P, {"a": True}) == "pass")
    check("S2 feature on + entry ABSENT -> refused (the failing case)",
          ev([comp("structure-graph-mcp-server", "a")], {"a": True}) == "refused")
    check("S3 feature off + entry absent -> skipped, pass",
          ev([comp("structure-graph-mcp-server", "a")], {"a": False}) == "pass")
    check("S4 external entry -> exempt, pass",
          ev([comp("flux-schema-mcp-server", "a")], {"a": True},
             {"extraMcpServers": [{"name": "flux-schema-mcp-server", "external": {"host": "x"}}]}) == "pass")
    check("S5 empty effective set -> environment",
          ev(P, {"a": True}, chart_vals={"mcpServers": [], "extraMcpServers": []}) == "environment")
    check("S6 chart default lacks the control name -> environment, not refused",
          ev(P, {"a": True}, chart_vals={"mcpServers": [{"name": "other"}]}) == "environment")
    check("S7 name differs from component (config-refs) -> pass",
          ev([comp("config-refs-mcp-server", "a")], {"a": True}) == "pass")
    check("S8 installer mcpServers REPLACES the default: dropped entry -> refused",
          ev(P, {"a": True}, {"mcpServers": [{"name": "config-refs"}]}) == "refused")
    check("S9 requiresFeatures off -> skipped",
          ev([comp("x-mcp-server", "a", requiresFeatures=["b"])], {"a": True, "b": False}) == "pass")
    check("S10 mcpEntry.backend enabled naming the component -> pass",
          ev([comp("agentiko-mcp-server", "a")], {"a": True},
             {"mcpEntry": {"enabled": True, "backend": "agentiko-mcp-server"}}) == "pass")
    check("S11 mcpEntry.backend naming it but NOT enabled -> refused",
          ev([comp("agentiko-mcp-server", "a")], {"a": True},
             {"mcpEntry": {"backend": "agentiko-mcp-server"}}) == "refused")
    check("S12 derive: kind/name match, mcpBackend-only is NOT-DERIVED",
          [c["name"] for c in derive_mcp([comp("a-mcp-server", "f"), {"name": "kagent", "kind": "Kagent",
           "mcpBackend": True}, {"name": "plain", "kind": "P"}])[0]] == ["a-mcp-server"]
          and [c["name"] for c in derive_mcp([{"name": "kagent", "kind": "Kagent", "mcpBackend": True}])[1]]
          == ["kagent"])

    def dead(pin):
        raise Environment("cannot pull")
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "chart/files"))
        pathlib.Path(td, BASE).write_text("features: {a: true}\n")
        pathlib.Path(td, OVERLAYS[0]).write_text("features: {a: true}\n")
        pathlib.Path(td, PINS).write_text(yaml.safe_dump({"components": [
            {"name": AGP, "version": "1", "repo": "oci://x"}, comp("repo-mcp-server", "a")]}))
        rc = main_run(td, dead)
        check(f"S13 a failed pull is ENVIRONMENT (exit {rc}, want 2), not REFUSED", rc == 2)
        rc = main_run(td, lambda pin: chart)
        check(f"S14 whole tree with a good fetch passes (exit {rc}, want 0)", rc == 0)
        pathlib.Path(td, PINS).write_text(yaml.safe_dump({"components": [
            {"name": AGP, "version": "1", "repo": "oci://x"}, comp("zzz-mcp-server", "a")]}))
        rc = main_run(td, lambda pin: chart)
        check(f"S15 whole tree with a missing entry is REFUSED (exit {rc}, want 1)", rc == 1)
    print("self-test " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


def main():
    if "--self-test" in sys.argv:
        return self_test()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    fetch = helm_pull_values
    if "--chart-values" in sys.argv:
        path = sys.argv[sys.argv.index("--chart-values") + 1]

        def fetch(pin, path=path):
            try:
                return yaml.safe_load(open(path, encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as e:
                raise Environment(f"cannot read {path}: {e}")
    return main_run(root, fetch)


if __name__ == "__main__":
    sys.exit(main())
