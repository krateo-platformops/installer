#!/usr/bin/env python3
"""PR guard: run hack/chart-root-schema-gate.py on the components THIS PULL REQUEST pins.

WHY THIS EXISTS. check-chart-root-schema-gate.yaml used to run only selftest-chart-root-schema-gate.py,
which proves the gate's RULES against fixtures and never looks at a pin. The only check that looks at
pins is the nightly `--all` sweep, which has failed unnoticed before. So a PR could add or bump a pin
whose chart's root `required` would wedge the Installer umbrella and still show every check green:
#1532 landed with 70 green checks carrying exactly such a pin (tenant-capacity). This script closes
that path: the PR's own changed pins are gated on the PR.

WHAT "CHANGED" MEANS. Components in chart/files/component-pins.yaml that are ADDED, or whose
`version`, `chart`, `repo`, `expose`, `serviceType` or `serviceValuesPath` differ, comparing the PARSED pins at HEAD against the PARSED pins at the
base ref. Never a text diff: a text diff names a chart a stale branch merely carries old values for.
(`chart` and `repo` are included beyond "version" because they change which artifact is pulled.)
A pin that is only removed has nothing to pull and is not gated.

EXIT CODES (the gate's, passed through so a job fails loudly on every one but 0)
  0  every changed component's root schema is fine, or NOTHING CHANGED (stated explicitly)
  2  WITHHELD: a chart could not be pulled or examined; a gate that examined nothing passes nothing
  3  REFUSED: a changed pin's chart root schema would reject values core-provider injects
  1  anything unexpected (a crash, an unknown gate exit code, an unreadable base ref)

USAGE
  check-pr-pins-root-schema.py --base-ref origin/main [--pins chart/files/component-pins.yaml]
      (--pins is the HEAD file to read; the base copy is always chart/files/component-pins.yaml at the ref)
  check-pr-pins-root-schema.py --base-ref origin/main --list-only   # writes changed=/count= to $GITHUB_OUTPUT
  check-pr-pins-root-schema.py --self-test                          # offline; includes the planted refusal
"""
import argparse
import contextlib
import importlib.util
import io
import os
import pathlib
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
PINS_PATH = "chart/files/component-pins.yaml"
GATE_PATH = ROOT / "hack" / "chart-root-schema-gate.py"
# The fields whose change means a DIFFERENT artifact is pulled, or a different verdict on the same one.
IDENTITY = ("version", "chart", "repo", "expose", "serviceType", "serviceValuesPath")


def load_gate():
    spec = importlib.util.spec_from_file_location("chart_root_schema_gate", GATE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_pins(text, label):
    doc = yaml.safe_load(text)
    comps = (doc or {}).get("components") if isinstance(doc, dict) else None
    if not comps:
        # An empty parse must not read as "nothing changed": that is a pass over nothing.
        raise SystemExit(f"::error::{label}: parsed ZERO components from the pins file. "
                         f"Refusing to treat an unreadable file as an empty change set.")
    out = {}
    for c in comps:
        if not isinstance(c, dict) or not c.get("name"):
            raise SystemExit(f"::error::{label}: a pin has no name: {c!r}")
        out[c["name"]] = c
    return out


def changed_components(head, base):
    """Names added at HEAD, or whose version/chart/repo differ from BASE. Sorted."""
    out = []
    for name, c in head.items():
        b = base.get(name)
        if b is None or any(str(c.get(k)) != str(b.get(k)) for k in IDENTITY):
            out.append(name)
    return sorted(out)


def read_base(base_ref, pins_path):
    r = subprocess.run(["git", "show", f"{base_ref}:{pins_path}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"::error::cannot read {pins_path} at {base_ref}: "
                         f"{(r.stderr or r.stdout).strip()[:200]}. Without the base there is no "
                         f"change set, and a guard that cannot compute one must not pass.")
    return r.stdout


def run_gate(gate, pins_path, names):
    """Run the real gate once over `names`; map its exit code to this job's."""
    argv = ["--pins", pins_path]
    for n in names:
        argv += ["--only", n]
    try:
        rc = gate.main(argv)
    except SystemExit as e:  # the gate sys.exits on a missing PyYAML
        rc = e.code if isinstance(e.code, int) else 1
    if rc == 0:
        print(f"check-pr-pins-root-schema: OK -- {len(names)} changed component(s) gated: "
              f"{', '.join(names)}")
        return 0
    if rc == 3:
        print("::error::check-pr-pins-root-schema: REFUSED (gate exit 3). A pin this PR adds or bumps "
              "is refused against its chart (root schema, or the `service` mark). See REFUSE "
              "lines above.")
        return 3
    if rc == 2:
        print("::error::check-pr-pins-root-schema: WITHHELD (gate exit 2). A changed chart could not "
              "be pulled or examined, so this PR's pins were NOT verified. That is a failure, not a "
              "pass.")
        return 2
    print(f"::error::check-pr-pins-root-schema: UNEXPECTED gate exit {rc!r}; treating as failure.")
    return 1


def emit_outputs(names):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"count={len(names)}\nchanged={','.join(names)}\n")


def run(base_ref, pins_path, list_only):
    head = parse_pins(pathlib.Path(pins_path).read_text(), f"HEAD {pins_path}")
    base = parse_pins(read_base(base_ref, PINS_PATH), f"{base_ref} {PINS_PATH}")
    names = changed_components(head, base)
    print(f"check-pr-pins-root-schema: {len(head)} pins at HEAD, {len(base)} at {base_ref}; "
          f"changed (added or {'/'.join(IDENTITY)} differs): {names or 'NONE'}")
    if list_only:
        emit_outputs(names)
        return 0
    if not names:
        print("check-pr-pins-root-schema: no changed components, so there is nothing to gate. "
              "This is an explicit pass over an empty change set, not a skipped check.")
        return 0
    gate = load_gate()
    real_run = subprocess.run

    def tee_run(cmd, *a, **k):
        # The gate captures `helm pull` output and prints nothing of it, so a green run carried no
        # evidence that a chart was pulled. Echo it (stderr included) so the log shows the pull and
        # its digest, and a pull that failed shows why.
        r = real_run(cmd, *a, **k)
        if isinstance(cmd, list) and cmd[:2] == ["helm", "pull"]:
            for line in ((r.stdout or "") + (r.stderr or "")).strip().splitlines():
                print(f"  helm pull {cmd[2]}:{cmd[4]} -> exit {r.returncode}: {line}")
        return r

    subprocess.run = tee_run
    try:
        return run_gate(gate, pins_path, names)
    finally:
        subprocess.run = real_run


# ---------------------------------------------------------------------------------------------
# Self-test: offline and deterministic. The PLANTED CONTROL is the point: a pin whose chart has an
# undeclared root `required` must be REFUSED through the same code path a real PR takes, or this
# step proves nothing about pins (the failure it was written for).
# ---------------------------------------------------------------------------------------------
def self_test():
    os.chdir(ROOT)  # the gate reads chart/values.schema.json relative to the repo root
    gate = load_gate()
    fails = []

    def check(label, ok, detail=""):
        print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' -- ' + detail) if (detail and not ok) else ''}")
        if not ok:
            fails.append(label)

    # --- change-set computation, on parsed pins -------------------------------------------------
    def pin(name, version, **kw):
        d = {"name": name, "version": version}
        d.update(kw)
        return d

    base = {p["name"]: p for p in [pin("a", "1.0.0"), pin("b", "2.0.0"), pin("c", "3.0.0", chart="c", repo="r1"),
                                   pin("gone", "1.0.0")]}
    head = {p["name"]: p for p in [pin("a", "1.0.0"), pin("b", "2.0.1"), pin("c", "3.0.0", chart="c", repo="r2"),
                                   pin("new", "0.1.0")]}
    got = changed_components(head, base)
    check("change set = added + version/repo changed, unchanged and removed excluded",
          got == ["b", "c", "new"], str(got))
    check("identical pins -> empty change set", changed_components(base, base) == [])
    check("a mark added to an unchanged version is gated",
          changed_components({"a": pin("a", "1.0.0", serviceType=False)}, {"a": pin("a", "1.0.0")}) == ["a"])
    try:
        parse_pins("components: []\n", "fixture")
        check("an empty parse is an error, not an empty change set", False)
    except SystemExit:
        check("an empty parse is an error, not an empty change set", True)

    # --- planted control, through the real gate ---------------------------------------------------
    PLANT = "planted-undeclared-root-required"  # not in chart/values.schema.json componentValues
    GOOD = "planted-permissive-root"
    pins_file = pathlib.Path(tempfile.mkdtemp(prefix="pr-pins-selftest-")) / "pins.yaml"
    pins_file.write_text(yaml.safe_dump({"components": [
        {"name": PLANT, "chart": PLANT, "version": "0.0.1"},
        {"name": GOOD, "chart": GOOD, "version": "0.0.1"}]}))
    schemas = {
        PLANT: {"type": "object", "additionalProperties": True, "required": ["undeclaredKey"],
                "properties": {"global": {"type": "object"}, "undeclaredKey": {"type": "string"}}},
        GOOD: {"type": "object", "additionalProperties": True, "properties": {"global": {"type": "object"}}},
    }
    real_pull, real_main = gate.pull, gate.main

    def fake_pull(repo, name, version, into):
        if name in schemas:
            return (schemas[name], {}, []), None
        return None, "planted pull failure"

    def quiet(fn, *a):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(*a)
        return rc, buf.getvalue()

    try:
        gate.pull = fake_pull
        rc, out = quiet(run_gate, gate, str(pins_file), [PLANT])
        check("PLANTED CONTROL: a pin whose chart has an undeclared root required is REFUSED (exit 3)",
              rc == 3 and "REFUSE" in out, f"rc={rc}\n{out}")
        rc, out = quiet(run_gate, gate, str(pins_file), [GOOD])
        check("CONTROL: the permissive twin passes (exit 0), so the refusal is not blanket", rc == 0, f"rc={rc}\n{out}")
        rc, out = quiet(run_gate, gate, str(pins_file), [GOOD, PLANT])
        check("one refused pin among passing ones still fails the job (exit 3)", rc == 3, f"rc={rc}")
        rc, out = quiet(run_gate, gate, str(pins_file), ["not-pullable"])
        check("a chart the gate cannot examine fails the job (exit 2, not a pass)", rc == 2, f"rc={rc}\n{out}")
        gate.main = lambda argv: 9
        rc, out = quiet(run_gate, gate, str(pins_file), [GOOD])
        check("an unexpected gate exit code fails the job (exit 1)", rc == 1, f"rc={rc}")
    finally:
        gate.pull, gate.main = real_pull, real_main

    if fails:
        print(f"check-pr-pins-root-schema --self-test: FAILED ({len(fails)}): {fails}")
        return 1
    print("check-pr-pins-root-schema --self-test: OK -- the PR step detects a refusable pin, passes its "
          "permissive twin, and fails loudly on withhold and on an unexpected exit.")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-ref")
    ap.add_argument("--pins", default=PINS_PATH)
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not a.base_ref:
        print("::error::--base-ref is required (e.g. origin/main)")
        return 1
    return run(a.base_ref, a.pins, a.list_only)


if __name__ == "__main__":
    sys.exit(main())
