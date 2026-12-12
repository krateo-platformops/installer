#!/usr/bin/env python3
"""Read the ControllerProfileResolved condition of CompositionDefinitions from a FILE.

OPERATOR TOOL, reads no cluster: it takes a dump (`kubectl get compositiondefinitions -A -o json`
saved to a file, one CD, or a List) and judges it offline.

core-provider#902 (commit e027407d) adds condition type ControllerProfileResolved to a
CompositionDefinition. It does NOT feed Ready, so nothing here says anything about Ready.

SELF-TEST EXIT: 0 all arms ok, 1 any arm BAD (ran, wrong result), 2 any arm CANNOT-RUN and none BAD.

EXIT CONTRACT (0 pass, 1 measured violation, 2 cannot determine), worst result over all objects wins
in the order 2 > 1 > 0:

  condition absent                                   -> PASS, "not produced by this core-provider".
                                                        Absent is the normal state on every
                                                        core-provider that predates #902 and on any
                                                        definition that names no profile. It never
                                                        fails and this tool never REQUIRES the
                                                        condition.
  True  + a reason vendored as healthy               -> PASS
  False + a reason vendored as unhealthy             -> FAIL (1): object, reason, message printed
  anything else (unknown reason, a known reason with the wrong status, Unknown status, duplicate
  condition, a non-CD document, an empty input)       -> 2. An unrecognised reason means the vendored
                                                        list has drifted from upstream, which is
                                                        exactly what this arm exists to catch.

status.appliedControllerProfile is printed whenever the condition is present.

SINGLE SOURCE: the recognised reasons are read from hack/ready-reasons.yaml
(compositionDefinition.condition_types.ControllerProfileResolved), not copied here. The status each
class implies (healthy -> True, unhealthy -> False) is the one thing fixed in this file.

    check-controller-profile-resolved.py --current FILE [--vendored hack/ready-reasons.yaml]
    check-controller-profile-resolved.py --self-test
"""
import json
import os
import subprocess
import sys
import tempfile

import yaml

COND = "ControllerProfileResolved"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_VENDORED = os.path.join(HERE, "ready-reasons.yaml")


def load_vendored(path):
    d = yaml.safe_load(open(path, encoding="utf-8"))
    e = d["compositionDefinition"]["condition_types"][COND]
    return {"healthy": set(e.get("healthy") or []), "unhealthy": set(e.get("unhealthy") or [])}


def load_docs(path):
    text = open(path, encoding="utf-8").read()
    docs = [d for d in yaml.safe_load_all(text) if d is not None]
    out = []
    for d in docs:
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            out.extend(d["items"])
        elif isinstance(d, list):
            out.extend(d)
        else:
            out.append(d)
    return out


# One line per FAIL reason saying what it MEANS to the reader. NotApplicableInPool is a resting state
# that nothing clears (not even cdc.pool.overrides.<pool>; core-provider never compares the two): it
# is computed on every Observe from spec.controller.pool being set AND the referenced profile setting
# helm.timeout, helm.maxHistory or runtime.goMemLimit. It is always a misconfiguration, so it FAILS
# for pooled CDs too; a profile shared by pooled and dedicated CDs should be split into two profiles.
MEANING = {
    "NotApplicableInPool": "this CD asks for settings that are silently NOT applied, and nothing "
                           "clears this on its own: it persists until the profile drops "
                           "helm.timeout/helm.maxHistory/runtime.goMemLimit or the CD leaves its pool",
}


def judge(obj, vend):
    """-> (rc, line)"""
    if not isinstance(obj, dict) or obj.get("kind") != "CompositionDefinition":
        return 2, "CANNOT DETERMINE: document is not a CompositionDefinition (kind=%r)" % (
            obj.get("kind") if isinstance(obj, dict) else type(obj).__name__)
    md = obj.get("metadata") or {}
    name = "%s/%s" % (md.get("namespace", "-"), md.get("name", "?"))
    st = obj.get("status") or {}
    conds = [c for c in (st.get("conditions") or []) if isinstance(c, dict) and c.get("type") == COND]
    if not conds:
        return 0, "PASS %s: %s absent (not produced by this core-provider)" % (name, COND)
    if len(conds) > 1:
        return 2, "CANNOT DETERMINE %s: %d %s conditions" % (name, len(conds), COND)
    c = conds[0]
    status, reason, msg = c.get("status"), c.get("reason"), c.get("message", "")
    applied = st.get("appliedControllerProfile")
    tail = " appliedControllerProfile=%s" % json.dumps(applied, sort_keys=True)
    if status == "True" and reason in vend["healthy"]:
        return 0, "PASS %s: %s=True/%s%s" % (name, COND, reason, tail)
    if status == "False" and reason in vend["unhealthy"]:
        why = MEANING.get(reason)
        return 1, "FAIL %s: %s=False reason=%s message=%r%s%s" % (
            name, COND, reason, msg, tail, (" -- " + why) if why else "")
    return 2, ("CANNOT DETERMINE %s: %s=%s/%s is not a (status, reason) pair in the vendored list "
               "(healthy=%s unhealthy=%s); the vendored list has drifted from upstream, or the "
               "status is Unknown. message=%r%s"
               % (name, COND, status, reason, sorted(vend["healthy"]), sorted(vend["unhealthy"]), msg, tail))


def run(current, vendored):
    try:
        vend = load_vendored(vendored)
        docs = load_docs(current)
    except (OSError, KeyError, TypeError, yaml.YAMLError) as e:
        print("CANNOT DETERMINE: cannot read input: %s: %s" % (type(e).__name__, e))
        return 2
    if not docs:
        print("CANNOT DETERMINE: no objects in %s (an empty input is not a pass)" % current)
        return 2
    rc = 0
    for d in docs:
        r, line = judge(d, vend)
        print(line)
        rc = max(rc, r)
    return rc


def _cd(name, cond=None, applied=None):
    st = {}
    if cond is not None:
        st["conditions"] = [dict(type=COND, **cond)]
    if applied is not None:
        st["appliedControllerProfile"] = applied
    return {"apiVersion": "core.krateo.io/v1alpha1", "kind": "CompositionDefinition",
            "metadata": {"name": name, "namespace": "ns"}, "status": st}


# Flags for the spawned interpreter. -I (isolated) is what CI uses; it drops user site-packages.
SPAWN_FLAGS = ["-I"]

# Verdict prefixes the gate prints on EVERY path through run()/judge(): a process that executed the
# logic has at least one of these on stdout, whatever its exit code.
VERDICTS = ("PASS ", "FAIL ", "CANNOT DETERMINE")


def cannot_run_reason(p):
    """-> None if the spawned gate genuinely executed its logic, else a short reason.

    DETECTION RULE (behavioural, not tied to any one module): the gate's contract defines only exit
    codes 0/1/2, and on every one of those paths it prints a verdict line (VERDICTS) to stdout.
    The subprocess is judged CANNOT-RUN when it (a) exited outside {0,1,2}, (b) printed no verdict
    line on stdout, or (c) wrote a Python traceback to stderr. An interpreter or import failure
    (ModuleNotFoundError, SyntaxError, missing file) exits 1 with an empty stdout and a traceback,
    so it is caught by (b)/(c) even though 1 is a code the contract defines.

    LIMITS: a heuristic. (1) A crash AFTER the gate has printed a verdict line and exited 0/1/2
    with no traceback would read as having run. (2) An unrelated environmental failure that
    happens to print a verdict-looking line is misread as having run (and then lands in BAD,
    never in a false ok). (3) It cannot tell WHY a process could not run, only that it did not;
    the stderr is printed so a human can. It can never turn a failure into ok: only the exit code
    and the needle can do that.
    """
    if p.returncode not in (0, 1, 2):
        return "exit %d is outside the gate's contract {0,1,2}" % p.returncode
    if not any(v in p.stdout for v in VERDICTS):
        return "no verdict line on stdout (the logic never reached a verdict)"
    if "Traceback (most recent call last)" in p.stderr:
        return "Python traceback on stderr"
    return None


def self_test():
    cases = [
        ("absent", _cd("a"), 0, "not produced by this core-provider"),
        ("True/Resolved", _cd("b", {"status": "True", "reason": "Resolved"}, {"name": "p"}), 0, "appliedControllerProfile"),
        ("False/NotFound", _cd("c", {"status": "False", "reason": "NotFound", "message": "no profile x"}), 1, "no profile x"),
        ("False/NotApplicableInPool", _cd("d", {"status": "False", "reason": "NotApplicableInPool", "message": "helm.timeout"}), 1, "silently NOT applied"),
        ("False/Invalid", _cd("d2", {"status": "False", "reason": "Invalid", "message": "bad"}), 1, "Invalid"),
        ("unknown reason", _cd("e", {"status": "False", "reason": "SomethingNew"}), 2, "drifted"),
        ("known reason wrong status", _cd("f", {"status": "True", "reason": "NotFound"}), 2, "CANNOT DETERMINE"),
        ("Unknown status", _cd("g", {"status": "Unknown", "reason": "Resolved"}), 2, "CANNOT DETERMINE"),
    ]
    bad = cannot = 0
    with tempfile.TemporaryDirectory() as td:
        for label, obj, want, needle in cases:
            f = os.path.join(td, "cd.json")
            json.dump(obj, open(f, "w"))
            p = subprocess.run([sys.executable] + SPAWN_FLAGS + [os.path.abspath(__file__), "--current", f],
                               capture_output=True, text=True)
            why = cannot_run_reason(p)
            if why:
                state = "CANNOT-RUN"
                cannot += 1
            elif p.returncode == want and needle in p.stdout:
                state = "ok"
            else:
                state = "BAD"
                bad += 1
            print("%-10s %-28s exit=%d (want %d)" % (state, label, p.returncode, want))
            if state != "ok":
                if why:
                    print("           reason: %s" % why)
                print("           stdout: %r" % p.stdout)
                print("           stderr: %s" % (p.stderr.strip() or "(empty)").replace("\n", "\n                   "))
        # worst-wins, and an empty input is not a pass (in-process: no spawn, so nothing to "cannot run")
        f = os.path.join(td, "list.json")
        json.dump({"items": [cases[0][1], cases[2][1], cases[5][1]]}, open(f, "w"))
        rc = run(f, DEFAULT_VENDORED)
        print("%-10s %-28s exit=%d (want 2)" % ("ok" if rc == 2 else "BAD", "list: absent+fail+unknown", rc))
        bad += rc != 2
        json.dump({"items": []}, open(f, "w"))
        rc = run(f, DEFAULT_VENDORED)
        print("%-10s %-28s exit=%d (want 2)" % ("ok" if rc == 2 else "BAD", "empty list", rc))
        bad += rc != 2
    # Same ladder as the gate: a measured failure (1) outranks "cannot determine" (2) for the
    # self-test's own verdict; 2 means "I could not tell", and is reported only when nothing was BAD.
    # (The gate's own order is 2 > 1 > 0, but there 2 means the INPUT was undeterminable; here a BAD
    # arm is a proven defect, so it must never be masked by an arm that merely could not run.)
    if bad:
        return 1
    return 2 if cannot else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    a = dict(zip(argv[::2], argv[1::2]))
    if "--current" not in a or set(a) - {"--current", "--vendored"} or len(argv) % 2:
        print("usage: check-controller-profile-resolved.py --current FILE [--vendored FILE] | --self-test")
        return 2
    return run(a["--current"], a.get("--vendored", DEFAULT_VENDORED))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
