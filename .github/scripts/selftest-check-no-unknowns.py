#!/usr/bin/env python3
"""Self-test for check-no-unknowns.py: K8S_NATIVE_ARRAYS must match only a node reached through an
array (path ends in `/items`), never a bare object that merely shares an array's NAME (#1638).

Usage: selftest-check-no-unknowns.py [path-to-check-no-unknowns.py]
Each case writes a tiny chart/values.schema.json into a temp dir and runs the script there, because
the script reads a cwd-relative schema path.
"""
import json, os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "check-no-unknowns.py"))

def wrap(path_keys, leaf):
    """Nest `leaf` under properties/<k> for each k in path_keys."""
    node = leaf
    for k in reversed(path_keys):
        node = {"type": "object", "additionalProperties": False, "properties": {k: node}}
    return node

OPEN = {"type": "object"}
CASES = [
    # (name, schema, expected exit, substring expected in output)
    ("open object named `listeners`, NOT an array element -> must be reported",
     wrap(["foo", "listeners"], OPEN), 1, "/properties/foo/properties/listeners"),
    ("open object named `resources` is k8s-native (K8S_NATIVE_OPEN) -> allowed by that list",
     wrap(["foo", "resources"], OPEN), 0, "OK"),
    ("open object named `env`, NOT an array element -> must be reported",
     wrap(["foo", "env"], OPEN), 1, "/properties/foo/properties/env"),
    ("open object named `tls`, NOT an array element -> must be reported",
     wrap(["foo", "tls"], OPEN), 1, "/properties/foo/properties/tls"),
    ("open element of array `env` (.../env/items) -> legitimately allowed",
     wrap(["foo"], {"type": "object", "additionalProperties": False, "properties":
                    {"env": {"type": "array", "items": OPEN}}}), 0, "OK"),
    ("open element of array `resources` (.../resources/items) -> allowed",
     wrap(["foo"], {"type": "object", "additionalProperties": False, "properties":
                    {"resources": {"type": "array", "items": OPEN}}}), 0, "OK"),
    ("open object with an unlisted name -> still reported",
     wrap(["foo", "zzz"], OPEN), 1, "/properties/foo/properties/zzz"),
    ("the two core-provider `resources` object nodes keep passing",
     wrap(["core-provider"], {"type": "object", "additionalProperties": False, "properties": {
         "resources": OPEN,
         "chartInspector": {"type": "object", "additionalProperties": False,
                            "properties": {"resources": OPEN}}}}), 0, "OK"),
]

fails = 0
for name, schema, want_rc, want_text in CASES:
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "chart"))
        with open(os.path.join(d, "chart", "values.schema.json"), "w") as f:
            json.dump(schema, f)
        p = subprocess.run([sys.executable, SCRIPT], cwd=d, capture_output=True, text=True)
    rc = p.returncode
    out = p.stdout + p.stderr
    ok = rc == want_rc and want_text in out
    print(f"{'PASS' if ok else 'FAIL'}: {name} (exit {rc}, want {want_rc})")
    if not ok:
        fails += 1
        print("    output: " + out.strip().replace("\n", "\n    "))
print(f"{len(CASES) - fails}/{len(CASES)} cases passed")
sys.exit(1 if fails else 0)
