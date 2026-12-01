#!/usr/bin/env python3
"""Offline fixtures for check-private-image-wiring.py. No network, no chart pulls.

Each case writes a synthetic helper, pins file and (pre-resolved) image/probe data, runs the REAL gate
script as a subprocess, and asserts its exit code and output. The exit code is read from the
subprocess directly, never through a pipe. The detector must detect: the FALSIFIER case feeds the
real pre-fix state and fails this suite if the gate passes it.

    python3 -I .github/scripts/check-private-image-wiring-fixtures.py
"""
import json
import os
import subprocess
import sys
import tempfile

GATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check-private-image-wiring.py")

EIGHT = ["agentgateway-policies", "alert-provider", "config-refs-mcp-server", "core-provider-agent",
         "kagent", "repo-mcp-server", "structure-graph-mcp-server", "zendesk-kog"]


def helper(names, comment_naming=("agentiko-mcp-server",)):
    """A helper whose block has long comments that NAME components, as the real one does."""
    out = ['{{/* preamble */}}', '{{- define "inst.privateImageComponents" -}}', "components:"]
    for n in names:
        out += ["- name: %s" % n, "  path:", "  - imagePullSecrets"]
        if n == names[0]:
            out.append("{{/* NOTE: %s is deliberately NOT here: a grep would match this line. */}}"
                       % ", ".join(comment_naming))
    out += ["{{- end -}}", '{{- define "other" -}}', "{{- if true -}}x{{- end -}}", "{{- end -}}"]
    return "\n".join(out) + "\n"


def run(helper_text, comps, probes, exclusions=None, strict=False, pins=None):
    with tempfile.TemporaryDirectory() as d:
        h, pf, fx = (os.path.join(d, n) for n in ("h.tpl", "pins.yaml", "fx.json"))
        names = pins if pins is not None else list(comps)
        with open(h, "w") as f:
            f.write(helper_text)
        with open(pf, "w") as f:
            f.write("components:\n" + "".join("- name: %s\n  version: 1.0.0\n" % n for n in names))
        with open(fx, "w") as f:
            json.dump({"components": comps, "probes": probes}, f)
        env = dict(os.environ, HELPERS=h, PINS=pf, FIXTURE_PROBES=fx, STRICT_UNCHECKED="1" if strict else "0")
        env.pop("EXCLUSIONS_FILE", None)
        if exclusions is not None:
            ef = os.path.join(d, "ex.json")
            with open(ef, "w") as f:
                json.dump(exclusions, f)
            env["EXCLUSIONS_FILE"] = ef
        p = subprocess.run([sys.executable, "-I", GATE], capture_output=True, text=True, env=env, timeout=60)
        return p.returncode, p.stdout + p.stderr


def comp(*images, pull="ok"):
    return {"pull": pull, "images": [list(i) for i in images]}


PRIV = ("ghcr.io", "krateo-agentiko/agentiko-mcp-server")
PUB = ("ghcr.io", "kagent-dev/kagent/golang-adk")

fails = []


def case(name, got, want_code, must_contain=(), must_not_contain=()):
    code, out = got
    ok = code == want_code and all(m in out for m in must_contain) and not any(m in out for m in must_not_contain)
    print("%-4s %-58s exit=%d (want %d)" % ("PASS" if ok else "FAIL", name, code, want_code))
    if not ok:
        fails.append(name)
        print("     output: " + out.strip().replace("\n", "\n     "))


# 1. private image on an unwired component -> 3, named, with repo and probe result
case("private image, component unwired -> 3",
     run(helper(["repo-mcp-server"]), {"repo-mcp-server": comp(PUB), "agentiko-mcp-server": comp(PRIV)},
         {PRIV[1]: 401, PUB[1]: 200}),
     3, ["agentiko-mcp-server", "ghcr.io/krateo-agentiko/agentiko-mcp-server -> 401 PRIVATE"])

# 2. same component wired -> 0
case("same component wired -> 0",
     run(helper(["repo-mcp-server", "agentiko-mcp-server"]),
         {"repo-mcp-server": comp(PUB), "agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 401, PUB[1]: 200}),
     0, ["WIRED     agentiko-mcp-server"], ["UNWIRED"])

# 3. a name appearing ONLY in a comment inside the block is not 'wired' (parse, do not grep)
case("name only in a comment is NOT wired -> 3",
     run(helper(["repo-mcp-server"], comment_naming=("agentiko-mcp-server",)),
         {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 401}),
     3, ["UNWIRED   agentiko-mcp-server"])

# 4. failed probe -> UNCHECKED, named, not a pass
case("probe returns 500 -> UNCHECKED, named, not 'checked'",
     run(helper(["repo-mcp-server"]), {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 500}),
     0, ["UNCHECKED (1): agentiko-mcp-server", "returned 500", "0 of 1 components checked"],
     ["UNWIRED", "every private-image component is wired"])
case("probe network error + STRICT_UNCHECKED -> 3",
     run(helper(["repo-mcp-server"]), {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: "error: timed out"},
         strict=True),
     3, ["UNCHECKED (1): agentiko-mcp-server", "error: timed out", "STRICT_UNCHECKED"])
case("chart pull failed -> UNCHECKED, named, never public",
     run(helper(["repo-mcp-server"]),
         {"agentiko-mcp-server": comp(pull="helm pull exit 1: 401 unauthorized")}, {}, strict=True),
     3, ["UNCHECKED (1): agentiko-mcp-server", "helm pull exit 1: 401 unauthorized"])

# 5. denominator is always printed
case("denominator printed: N of M, pulls failed, probes",
     run(helper(["repo-mcp-server"]), {"a": comp(PUB), "b": comp(pull="x")}, {PUB[1]: 200}),
     0, ["1 of 2 components checked; 1 chart(s) could not be pulled; 1 ghcr.io repositories probed"])

# 6. helper cannot be parsed -> 2
case("helper has no define -> 2", run("nothing here\n", {"a": comp(PUB)}, {PUB[1]: 200}), 2, ["REFUSED"])
case("helper block is not YAML -> 2",
     run('{{- define "inst.privateImageComponents" -}}\ncomponents: [\n{{- end -}}\n',
         {"a": comp(PUB)}, {PUB[1]: 200}), 2, ["REFUSED"])
case("helper block has an unterminated define -> 2",
     run('{{- define "inst.privateImageComponents" -}}\ncomponents:\n- name: a\n  path:\n  - x\n',
         {"a": comp(PUB)}, {PUB[1]: 200}), 2, ["REFUSED"])
code, out = run(helper(["a"]), {"a": comp(PUB)}, {PUB[1]: 200})
with tempfile.TemporaryDirectory() as d:
    env = dict(os.environ, HELPERS=os.path.join(d, "missing.tpl"), PINS=os.path.join(d, "missing.yaml"))
    p = subprocess.run([sys.executable, "-I", GATE], capture_output=True, text=True, env=env)
    case("helper file missing -> 2", (p.returncode, p.stdout + p.stderr), 2, ["REFUSED"])
    open(os.path.join(d, "h.tpl"), "w").write(helper(["a"]))
    env["HELPERS"] = os.path.join(d, "h.tpl")
    p = subprocess.run([sys.executable, "-I", GATE], capture_output=True, text=True, env=env)
    case("pins file missing -> 2", (p.returncode, p.stdout + p.stderr), 2, ["REFUSED"])

# 7. dead list entry -> warning, still 0
case("dead list entry -> WARNING, exit 0",
     run(helper(["repo-mcp-server", "alert-provider"]),
         {"repo-mcp-server": comp(PRIV), "alert-provider": comp(PUB)}, {PRIV[1]: 401, PUB[1]: 200}),
     0, ["WARNING   dead list entry: alert-provider"])

# 8. exclusions: with a reason it excludes (and prints it); without a reason it must still FAIL
case("exclusion WITH a reason -> excluded, exit 0, reason quoted",
     run(helper(["repo-mcp-server"]), {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 401},
         exclusions={"agentiko-mcp-server": {"reason": "ships no workload", "source": "pins:123"}}),
     0, ["EXCLUDED  agentiko-mcp-server -- ships no workload [source: pins:123]"], ["UNWIRED"])
case("exclusion WITHOUT a reason -> still 3",
     run(helper(["repo-mcp-server"]), {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 401},
         exclusions={"agentiko-mcp-server": {"reason": "  ", "source": "x"}}),
     3, ["UNWIRED   agentiko-mcp-server", "has NO reason"])
case("exclusion with no reason key -> still 3",
     run(helper(["repo-mcp-server"]), {"agentiko-mcp-server": comp(PRIV)}, {PRIV[1]: 401},
         exclusions={"agentiko-mcp-server": {}}),
     3, ["UNWIRED   agentiko-mcp-server"])

# 9. non-ghcr image is not probed and not read as public or private; it is named
case("non-ghcr image is named as not probed",
     run(helper(["repo-mcp-server"]), {"a": comp(("quay.io", "x/y"), (None, "busybox"))}, {}),
     0, ["not probed a: quay.io/x/y", "not probed a: busybox"])

# 10. FALSIFIER: the REAL pre-fix state -- the eight-name list, agentiko-mcp-server with a private image.
code, out = run(helper(EIGHT), {"agentiko-mcp-server": comp(PRIV), "kagent": comp(PUB)},
                {PRIV[1]: 401, PUB[1]: 200}, pins=["agentiko-mcp-server", "kagent"])
case("FALSIFIER: pre-fix eight-name list + private bridge -> 3 naming it", (code, out), 3,
     ["UNWIRED   agentiko-mcp-server"])
# ...and the post-fix list (nine names) on the same input passes, so the falsifier discriminates.
case("falsifier control: post-fix nine-name list -> 0",
     run(helper(EIGHT + ["agentiko-mcp-server"]), {"agentiko-mcp-server": comp(PRIV), "kagent": comp(PUB)},
         {PRIV[1]: 401, PUB[1]: 200}, pins=["agentiko-mcp-server", "kagent"]),
     0, ["WIRED     agentiko-mcp-server"], ["UNWIRED"])

# 11. unit: image extraction (registry inheritance, tag/digest stripping)
sys.path.insert(0, os.path.dirname(GATE))
import importlib.util
spec = importlib.util.spec_from_file_location("gate", GATE)
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
got = g.extract_images({
    "image": {"repository": "ghcr.io/o/a:1.2@sha256:ab"},
    "sub": {"registry": "ghcr.io", "x": {"repository": "o/b"}},
    "other": "ignored",
    "tool": {"image": "quay.io/q/c:9"},
})
want = {("ghcr.io", "o/a"), ("ghcr.io", "o/b"), ("quay.io", "q/c")}
ok = got == want
print("%-4s %-58s" % ("PASS" if ok else "FAIL", "extract_images: registry inheritance, tag+digest stripped"))
if not ok:
    fails.append("extract_images")
    print("     got", got)

print("\n%d case(s) failed: %s" % (len(fails), fails) if fails else "\nall cases passed")
sys.exit(1 if fails else 0)
