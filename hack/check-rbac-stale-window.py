#!/usr/bin/env python3
"""Detect the stale-RBAC window core-provider#166 was meant to close.

WHY THIS EXISTS. Derived RBAC lives in `<release>-krateo-rbac` RoleBindings whose subjects are the
per-version controller ServiceAccounts. #166 re-subjects them in the SAME operation that retires the
old ServiceAccount. Before it, that repair ran only from a composition's own Observe -- so when the
umbrella dependency gate (installer#477) WITHDRAWS a CR there is no Observe, and the stale window had
no upper bound.

The owed measurement could not be taken on the 0.3.434 roll: the before-half found 64 bindings and
ZERO naming a retired ServiceAccount, because every recent bump's Observe had already run. The fix
only has something to exercise during a gate-out window, so the sampling has to span one.

WHAT THIS DETECTOR CAN AND CANNOT SEE, per core-provider reading retire.go. retireController calls
deploy.Undeploy (which deletes the retired controller and its ServiceAccount) and only THEN
deploy.ResubjectDerivedRBAC. Those are sequential calls in one function, so a dangling-subject
window exists in the NORMAL path by construction -- two API round-trips, sub-second. Polling at 5s
misses it essentially always. This detector therefore measures LONG windows only, and a zero is a
bound ("shorter than the interval"), never an absence. The long-window cases are a gate-out, where
no Observe runs the repair at all, and -- unverified, treat as an open question -- a
ResubjectDerivedRBAC failure after the SA is already gone.

WHY IT SAMPLES THE LIVE OBJECT AND NOT LOGS. kubectl logs on 057 retains minutes, not hours, and a
binding's subject mid-window leaves no trace afterwards. By the time you know you wanted the data it
is gone. So: arm this BEFORE the roll.

  python3 hack/check-rbac-stale-window.py --context <ctx> baseline --out <dir>
  python3 hack/check-rbac-stale-window.py --context <ctx> watch --out <dir> --seconds 900 --interval 5
  python3 hack/check-rbac-stale-window.py --out <dir> report
  python3 hack/check-rbac-stale-window.py --self-test        # NO cluster access; exit != 0 on failure

CADENCE. Gate duration sets it: ~90s when the dependency is a bare CRD chart, ~8 minutes when it
sits behind another composition's rollup. The default interval is 10s (a 90s window yields several
samples); the cost is one list of RoleBindings plus one of ServiceAccounts per poll, so the real
cadence is 10s PLUS the two list calls -- every sample records its own wall-clock time and `report`
uses those, never the nominal interval. No window length is hard-coded anywhere.

THE COMPARISON IS A PURE FUNCTION, subject_rows(bindings, serviceaccounts), and --self-test proves it
can fire: a planted binding whose ServiceAccount is absent MUST be reported, a planted binding whose
ServiceAccount exists MUST NOT be, and each of several deliberately broken copies of the function
(mutants: namespace ignored, empty SA list treated as satisfied, any SA accepted, ...) MUST fail that
suite. The per-sample control pushes a fabricated and a known-live subject through the SAME function
that classifies the real bindings -- an earlier version tested a separate `in` expression, so a broken
comparison would not have tripped it.

TOOL STAMP. Every sample, error row and the baseline carry `tool`: a sha256 prefix of THIS SCRIPT'S
BYTES (not a git SHA: `git rev-parse HEAD` returns the repo's HEAD, not the script's last change, and
fails in a tarball). `report` prints the set of stamps first and warns loudly -- without refusing, so
a partly-readable one-shot capture is not destroyed -- if there is more than one, or if none is
present. Merge tool changes BEFORE a baseline, never between a baseline and its report.

PREDICATE. "Dangling" = a RoleBinding named `*-krateo-rbac`, in ANY namespace, with a subject of kind
ServiceAccount whose (namespace, name) -- namespace defaulting to the binding's own -- is absent from
`kubectl get serviceaccounts -A`. "No dangling subject" is evaluated only over those bindings and
those ServiceAccounts, at the instants sampled.

DOES NOT COVER
  * Windows shorter than the sampling gap. retireController deletes the SA and re-subjects in two
    sequential calls, so a sub-second window is missed essentially always; a zero is a BOUND.
  * ClusterRoleBindings, and RoleBindings not named `*-krateo-rbac`.
  * Subjects of kind User/Group, and ServiceAccount subjects it cannot resolve to the right namespace.
  * Whether any gate-out occurred during the watch -- a zero from a roll that withheld no CR
    exercises nothing. It does not observe the gate; correlate with the roll yourself.
  * Whether the binding NAMES the NEW `{resource}-{apiVersion}` ServiceAccount; it only detects a
    subject that does not exist. A binding naming a live but retired SA is NOT flagged. The expected
    name is not derivable read-only (pool SAs like cdc-pool-* are unversioned; the served version is
    what is in flux), so no judgement is made. Instead every sample records the FULL subject names of
    every binding, `report` lists each name change with its bracketing sample times, and an
    informational naming heuristic lists bindings whose SA has a higher-versioned live sibling.
    Reading the transitions is a HUMAN step; the verdict line is about dangling subjects only.
  * Logs: kubectl logs on 057 retains minutes, so nothing here can be reconstructed afterwards.
"""
import argparse, datetime, hashlib, json, os, re, subprocess, sys, time

def content_id(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()[:16]


# WHAT THIS IDENTIFIES: the exact BYTES of this script file as it ran (not a commit, not the repo's
# HEAD). Identical bytes give an identical id however the file got there (tarball, detached copy,
# squash-merge), and any edit changes it. WHAT IT DOES NOT: it says nothing about the repo, the
# python interpreter, or kubectl. Every sample, error row and the baseline carry it so that a tool
# change between a baseline and its report is DETECTED by `report`, not remembered.
TOOL_ID = content_id(open(os.path.abspath(__file__), "rb").read())
UNSTAMPED = "<unstamped>"


def tool_ids(records):
    """Set of tool ids across records; a record with no `tool` field counts as UNSTAMPED, a value
    in its own right -- 'absent' must never read as 'matching'."""
    return sorted({r.get("tool") or UNSTAMPED for r in records})


def tool_warning(records):
    """None if every record carries the SAME real tool id; else a loud multi-line warning."""
    ids = tool_ids(records)
    if len(ids) == 1 and ids[0] != UNSTAMPED:
        return None
    why = ("NO record carries a tool stamp (captured before stamping existed): cannot show the "
           "samples came from one tool version" if ids == [UNSTAMPED] else
           f"records were written by {len(ids)} different tool versions: {ids}")
    return ("  " + "*" * 76 + "\n"
            "  *** TOOL VERSION MISMATCH -- READ BEFORE ANY RESULT BELOW ***\n"
            f"  *** {why}\n"
            "  *** A change in the instrument between samples can look like a change in the cluster\n"
            "  *** (see the 94-of-94 'CHANGED' capture delta that was entirely a new field).\n"
            "  " + "*" * 76)


def kubectl(ctx, *args, check=True):
    r = subprocess.run(["kubectl", "--context", ctx, *args], capture_output=True, text=True,
                       timeout=240, env={**os.environ})
    if check and r.returncode != 0:
        print(f"::error::kubectl {' '.join(args)[:70]} failed: {(r.stderr or '').strip()[:200]}")
        sys.exit(1)
    return r.stdout


def subject_rows(bindings, serviceaccounts):
    """THE COMPARISON, pure (no I/O) so --self-test can plant inputs and mutate it.

    bindings / serviceaccounts are lists of Kubernetes items (dicts). Returns one row per
    ServiceAccount subject of every `*-krateo-rbac` RoleBinding, with `exists` saying whether that
    exact (namespace, name) is among the ServiceAccounts given."""
    live = {(s["metadata"]["namespace"], s["metadata"]["name"]) for s in serviceaccounts}
    rows = []
    for b in bindings:
        if not b["metadata"]["name"].endswith("-krateo-rbac"):
            continue
        ns = b["metadata"]["namespace"]
        for sub in b.get("subjects") or []:
            if sub.get("kind") != "ServiceAccount":
                continue
            key = (sub.get("namespace") or ns, sub.get("name"))
            rows.append({"binding": f"{ns}/{b['metadata']['name']}",
                         "sa": f"{key[0]}/{key[1]}", "exists": key in live})
    return rows


_VER = re.compile(r"^(?P<prefix>.+)-v(?P<ver>\d+(?:-\d+)*)$")


def _vkey(v):
    return tuple(int(x) for x in v.split("-"))


def lagging_candidates(rows, serviceaccounts):
    """INFORMATIONAL ONLY, never part of a verdict. For each subject named `<prefix>-v<N-N-N>` that
    EXISTS, list live ServiceAccounts in the same namespace with the same prefix and a HIGHER
    version. This is a naming heuristic, not the controller's real expected ServiceAccount (that is
    not derivable read-only: pool ServiceAccounts such as cdc-pool-* carry no version, and the
    served version is exactly what is in flux mid-window), and a higher sibling can be an unrelated
    lingering SA. It exists so a human reading the JSONL can see 'binding names A while a newer A'
    exists', nothing more."""
    out = []
    for r in rows:
        ns, name = r["sa"].split("/", 1)
        m = _VER.match(name)
        if not r["exists"] or not m:
            continue
        higher = sorted(s["metadata"]["name"] for s in serviceaccounts
                        if s["metadata"]["namespace"] == ns
                        and (mm := _VER.match(s["metadata"]["name"]))
                        and mm["prefix"] == m["prefix"] and _vkey(mm["ver"]) > _vkey(m["ver"]))
        if higher:
            out.append({"binding": r["binding"], "sa": r["sa"], "higherSiblings": higher})
    return out


def _control(serviceaccounts):
    """Per-sample control through the REAL function: plant a binding naming a fabricated SA (must be
    flagged) and one naming a SA taken from the live list (must not be)."""
    bogus_ns, bogus_name = "krateo-system", "definitely-not-a-real-sa-%d" % int(time.time())
    probe = {"metadata": {"namespace": "ctl", "name": "ctl-krateo-rbac"},
             "subjects": [{"kind": "ServiceAccount", "namespace": bogus_ns, "name": bogus_name}]}
    neg = subject_rows([probe], serviceaccounts)
    pos = None
    if serviceaccounts:
        m = serviceaccounts[0]["metadata"]
        pos = subject_rows([{"metadata": {"namespace": "ctl", "name": "ctl-krateo-rbac"},
                             "subjects": [{"kind": "ServiceAccount", "namespace": m["namespace"],
                                           "name": m["name"]}]}], serviceaccounts)
    negative_flagged = len(neg) == 1 and neg[0]["exists"] is False
    positive_flagged = (len(pos) == 1 and pos[0]["exists"] is False) if pos is not None else None
    return {"negativeSubject": f"{bogus_ns}/{bogus_name}",
            "negativeCorrectlyFlagged": negative_flagged,
            "positiveSubject": pos[0]["sa"] if pos else None,
            "positiveWronglyFlagged": positive_flagged,
            "discriminates": bool(negative_flagged) and positive_flagged is False}


def _by_binding(rows):
    d = {}
    for r in rows:
        d.setdefault(r["binding"], []).append(r["sa"])
    return {k: sorted(v) for k, v in sorted(d.items())}


def transitions(samples):
    """Facts only: every point where a binding's subject set differs between consecutive samples
    that both carry subjectsByBinding. Returns (binding, t_before, t_after, before, after)."""
    out = []
    prev = None
    for r in samples:
        cur = r.get("subjectsByBinding")
        if cur is None:
            continue
        if prev is not None:
            for k in sorted(set(prev[1]) | set(cur)):
                if prev[1].get(k) != cur.get(k):
                    out.append((k, prev[0], r["at"], prev[1].get(k), cur.get(k)))
        prev = (r["at"], cur)
    return out


def _sample(ctx):
    """One observation: every *-krateo-rbac binding's SA subjects, and which of them exist."""
    rb = json.loads(kubectl(ctx, "get", "rolebindings", "-A", "-o", "json"))["items"]
    sa = json.loads(kubectl(ctx, "get", "serviceaccounts", "-A", "-o", "json"))["items"]
    rows = subject_rows(rb, sa)
    return {"at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
            "tool": TOOL_ID,
            "roleBindingsScanned": len(rb),
            "bindings": len({r["binding"] for r in rows}),
            "subjects": len(rows),
            "dangling": [r for r in rows if not r["exists"]],
            # FULL subject names of every binding, every sample: dangling-ness is only a consequence
            # of the old SA being deleted, which may lag (or precede) the re-subjecting. With names
            # in the file, a transition A -> B is readable afterwards even though the tool never
            # judges which name is correct.
            "subjectsByBinding": _by_binding(rows),
            "laggingCandidates": lagging_candidates(rows, sa),
            "liveServiceAccounts": len(sa),
            "control": _control(sa)}


# ---------------------------------------------------------------------------------- self-test
def _b(ns, name, *subs):
    return {"metadata": {"namespace": ns, "name": name}, "subjects": list(subs)}


def _sa(ns, name):
    return {"metadata": {"namespace": ns, "name": name}}


def _s(name, ns=None, kind="ServiceAccount"):
    d = {"kind": kind, "name": name}
    if ns is not None:
        d["namespace"] = ns
    return d


def _planted_cases():
    """(label, bindings, serviceaccounts, expected list of (binding, sa, exists)). Every case is
    in-process input to the comparison; nothing is created anywhere."""
    return [
        ("PLANTED-MISSING: SA absent everywhere",
         [_b("a", "x-krateo-rbac", _s("old-v1", "a"))], [_sa("a", "other")],
         [("a/x-krateo-rbac", "a/old-v1", False)]),
        ("PLANTED-MISSING: SA absent, EMPTY SA list",
         [_b("a", "x-krateo-rbac", _s("old-v1", "a"))], [],
         [("a/x-krateo-rbac", "a/old-v1", False)]),
        ("PLANTED-MISSING: same name exists in a DIFFERENT namespace only",
         [_b("a", "x-krateo-rbac", _s("sa1", "a"))], [_sa("b", "sa1")],
         [("a/x-krateo-rbac", "a/sa1", False)]),
        ("PLANTED-MISSING: subject namespace omitted -> binding ns, SA lives elsewhere",
         [_b("a", "x-krateo-rbac", _s("sa1"))], [_sa("b", "sa1")],
         [("a/x-krateo-rbac", "a/sa1", False)]),
        ("PLANTED-MISSING: other SAs exist, named one does not (one of two subjects)",
         [_b("a", "x-krateo-rbac", _s("new", "a"), _s("old", "a"))], [_sa("a", "new"), _sa("a", "z")],
         [("a/x-krateo-rbac", "a/new", True), ("a/x-krateo-rbac", "a/old", False)]),
        ("PLANTED-PRESENT: SA exists",
         [_b("a", "x-krateo-rbac", _s("sa1", "a"))], [_sa("a", "sa1")],
         [("a/x-krateo-rbac", "a/sa1", True)]),
        ("PLANTED-PRESENT: namespace omitted resolves to binding ns",
         [_b("a", "x-krateo-rbac", _s("sa1"))], [_sa("a", "sa1")],
         [("a/x-krateo-rbac", "a/sa1", True)]),
        ("PLANTED-PRESENT: subject namespace differs from binding ns, SA is there",
         [_b("a", "x-krateo-rbac", _s("sa1", "b"))], [_sa("b", "sa1")],
         [("a/x-krateo-rbac", "b/sa1", True)]),
        ("IGNORED: binding name not *-krateo-rbac",
         [_b("a", "plain", _s("gone", "a"))], [], []),
        ("IGNORED: non-ServiceAccount subject kinds",
         [_b("a", "x-krateo-rbac", _s("u", None, "User"), _s("g", None, "Group"))], [], []),
    ]


def _run_suite(fn):
    """Run every planted case through `fn`; return a list of failure strings (empty = suite passed)."""
    bad = []
    for label, bs, sas, want in _planted_cases():
        got = [(r["binding"], r["sa"], r["exists"]) for r in fn(bs, sas)]
        if got != want:
            bad.append(f"{label}: got {got}, want {want}")
    return bad


# Each mutant: (name, old source text, replacement). The text MUST occur in subject_rows, or the
# mutation did not happen and the harness fails -- a mutant that changed nothing proves nothing.
_MUTANTS = [
    ("namespace ignored (match on name only)",
     '"exists": key in live}', '"exists": ("*", key[1]) in live}'),
    ("empty SA list treated as satisfied",
     '"exists": key in live}', '"exists": (key in live) or not live}'),
    ("any SA accepted (not the named one)",
     '"exists": key in live}', '"exists": bool(live)}'),
    ("everything reported as existing",
     '"exists": key in live}', '"exists": True}'),
    ("everything reported as dangling",
     '"exists": key in live}', '"exists": False}'),
    ("subject namespace default dropped (uses empty string)",
     'key = (sub.get("namespace") or ns, sub.get("name"))',
     'key = (sub.get("namespace") or "", sub.get("name"))'),
    ("subject namespace always overridden by binding ns",
     'key = (sub.get("namespace") or ns, sub.get("name"))',
     'key = (ns, sub.get("name"))'),
    ("non-ServiceAccount subjects no longer skipped",
     'if sub.get("kind") != "ServiceAccount":\n                continue',
     'if False:\n                continue'),
    ("binding-name filter dropped",
     'if not b["metadata"]["name"].endswith("-krateo-rbac"):\n            continue',
     'if False:\n            continue'),
]


def self_test():
    import inspect
    fails = 0

    def say(ok, msg):
        nonlocal fails
        print(("  PASS  " if ok else "  FAIL  ") + msg)
        if not ok:
            fails += 1

    print("SELF-TEST (no cluster access)")
    print("arm 1: the real comparison against planted inputs")
    for label, bs, sas, want in _planted_cases():
        got = [(r["binding"], r["sa"], r["exists"]) for r in subject_rows(bs, sas)]
        say(got == want, f"{label}")
    print("arm 2: the per-sample control runs through the same function")
    sas = [_sa("ns1", "real-sa")]
    c = _control(sas)
    say(c["negativeCorrectlyFlagged"] is True, "fabricated subject is flagged")
    say(c["positiveWronglyFlagged"] is False, "live subject is NOT flagged")
    say(c["discriminates"] is True, "control reports discriminates=True")
    say(_control([])["discriminates"] is False, "control with no ServiceAccounts does NOT claim to discriminate")
    print("arm 2b: subject-name capture, transitions and the informational heuristic")
    rows = subject_rows([_b("a", "x-krateo-rbac", _s("res-v1-2-3", "a"))], [_sa("a", "res-v1-2-3"), _sa("a", "res-v1-10-0")])
    lc = lagging_candidates(rows, [_sa("a", "res-v1-2-3"), _sa("a", "res-v1-10-0")])
    say(len(lc) == 1 and lc[0]["higherSiblings"] == ["res-v1-10-0"], "numeric (not lexical) version ordering: v1-10-0 > v1-2-3")
    say(lagging_candidates(rows, [_sa("a", "res-v1-2-3"), _sa("b", "res-v9-0-0"), _sa("a", "other-v9-0-0")]) == [],
        "other namespace / other prefix are not siblings")
    say(lagging_candidates(subject_rows([_b("a", "x-krateo-rbac", _s("cdc-pool-pages", "a"))], [_sa("a", "cdc-pool-pages")]),
                           [_sa("a", "cdc-pool-pages")]) == [], "unversioned pool SA is never a candidate")
    t = transitions([{"at": "t0", "subjectsByBinding": {"a/x": ["a/old"]}},
                     {"at": "t1", "subjectsByBinding": {"a/x": ["a/old"]}},
                     {"at": "t2", "subjectsByBinding": {"a/x": ["a/new"]}}])
    say(t == [("a/x", "t1", "t2", ["a/old"], ["a/new"])], "a rename old->new is reported with the bracketing sample times")
    say(transitions([{"at": "t0", "subjectsByBinding": {"a/x": ["a/s"]}}, {"at": "t1", "subjectsByBinding": {"a/x": ["a/s"]}}]) == [],
        "no change -> no transition")
    print("arm 2c: tool-version stamp")
    say(tool_warning([{"tool": "sha256:aa"}, {"tool": "sha256:aa"}]) is None, "one tool value across records -> no warning")
    w2 = tool_warning([{"tool": "sha256:aa"}, {"tool": "sha256:bb"}])
    say(w2 is not None and "MISMATCH" in w2, "two tool values -> warning fires")
    w3 = tool_warning([{"at": "t0"}, {"at": "t1"}])
    say(w3 is not None and "NO record carries" in w3, "field absent everywhere -> warning (absent is NOT matching)")
    say(tool_warning([{"tool": "sha256:aa"}, {"at": "t"}]) is not None, "one stamped + one unstamped -> warning")
    say(content_id(b"abc") == content_id(b"abc") and content_id(b"abc") != content_id(b"abd"),
        "content id is stable for equal bytes and changes on a one-byte edit")
    say(TOOL_ID == content_id(open(os.path.abspath(__file__), "rb").read()), "TOOL_ID is the hash of this very file")
    print("arm 3: mutation testing -- every mutant must FAIL the planted suite")
    src = inspect.getsource(subject_rows)
    say(_run_suite(subject_rows) == [], "unmutated function passes the suite (baseline for the mutants)")
    for name, old, new in _MUTANTS:
        if src.count(old) < 1:
            say(False, f"mutant [{name}]: target text not found in subject_rows -- mutation did not apply")
            continue
        ns = {}
        exec(src.replace(old, new), ns)
        failures = _run_suite(ns["subject_rows"])
        say(len(failures) > 0, f"mutant [{name}] CAUGHT by {len(failures)} planted case(s)" if failures
            else f"mutant [{name}] SURVIVED")
    # the control must also notice a broken comparison, not just the suite
    ns = {}
    exec(src.replace('"exists": key in live}', '"exists": True}'), ns)
    saved = globals()["subject_rows"]
    globals()["subject_rows"] = ns["subject_rows"]
    try:
        say(_control(sas)["discriminates"] is False, "control FAILS to discriminate when the comparison is broken")
    finally:
        globals()["subject_rows"] = saved
    print(f"{'SELF-TEST FAILED: %d check(s)' % fails if fails else 'SELF-TEST PASSED'}")
    return 1 if fails else 0


def baseline(ctx, out):
    os.makedirs(out, exist_ok=True)
    s = _sample(ctx)
    if not s["control"]["discriminates"]:
        print("::error::the existence test does not discriminate: a fabricated ServiceAccount was "
              "not flagged, or a live one was. A zero from this detector would be meaningless.")
        sys.exit(1)
    if s["liveServiceAccounts"] == 0:
        print("::error::0 ServiceAccounts read -- a failed read, not a cluster with none.")
        sys.exit(1)
    if s["bindings"] == 0:
        print("::error::0 *-krateo-rbac RoleBindings found. That is not a clean baseline, it is a "
              "failed read -- a cluster running compositions always has some.")
        sys.exit(1)
    with open(os.path.join(out, "baseline.json"), "w") as f:
        json.dump(s, f, indent=2)
    print(f"  baseline: {s['bindings']} *-krateo-rbac bindings, {s['subjects']} SA subjects, "
          f"{len(s['dangling'])} DANGLING, against {s['liveServiceAccounts']} live ServiceAccounts "
          f"(corpus: {s['roleBindingsScanned']} RoleBindings scanned, all namespaces; "
          f"the October measurement saw 64 bindings, so compare counts, not just verdicts)")
    for d in s["dangling"][:10]:
        print(f"    dangling: {d['binding']} -> {d['sa']}")
    return 0


def watch(ctx, out, seconds, interval):
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "rbac-timeline.jsonl")
    base = os.path.join(out, "baseline.json")
    if not os.path.exists(base):
        print("::error::no baseline.json -- run the baseline phase BEFORE the roll. A window that "
              "has already closed leaves no trace in the live objects.")
        sys.exit(1)
    deadline = time.time() + seconds
    n = 0
    print(f"  watching for {seconds}s at {interval}s intervals -> {path}")
    with open(path, "a") as f:
        while time.time() < deadline:
            try:
                s = _sample(ctx)
                f.write(json.dumps(s) + "\n"); f.flush(); n += 1
            except Exception as e:
                f.write(json.dumps({"at": datetime.datetime.now(datetime.timezone.utc)
                                    .isoformat().replace("+00:00", "Z"), "tool": TOOL_ID,
                                    "error": str(e)[:200]}) + "\n")
                f.flush()
            time.sleep(interval)
    print(f"  {n} sample(s)")
    return 0


def report(out):
    path = os.path.join(out, "rbac-timeline.jsonl")
    if not os.path.exists(path):
        print("::error::no rbac-timeline.jsonl -- run the watch phase"); return 1
    rows = [json.loads(l) for l in open(path)]

    def t(x):
        """Defined up here on purpose: both the zero branch and the window branch use it, and the
        first draft defined it only after the zero branch -- which raised UnboundLocalError on
        exactly the path that matters most, the one that reports a clean result."""
        try:
            return datetime.datetime.fromisoformat(x.replace("Z", "+00:00"))
        except Exception:
            return None
    ok = [r for r in rows if "error" not in r]
    print("STALE-RBAC WINDOW (core-provider#166)")
    bpath = os.path.join(out, "baseline.json")
    recs = rows + ([json.load(open(bpath))] if os.path.exists(bpath) else [])
    w = tool_warning(recs)
    print(f"  tool: {tool_ids(recs)}   (this report was run by {TOOL_ID})")
    if w:
        print(w)
    else:
        print("  tool stamp: all samples and the baseline were written by one tool version")
    print()
    print(f"  samples: {len(rows)} ({len(rows)-len(ok)} failed reads)")
    if not ok:
        print("  nothing measured."); return 1
    nondisc = [r for r in ok if not (r.get("control") or {}).get("discriminates")]
    if nondisc:
        print(f"  *** {len(nondisc)} of {len(ok)} samples had a NON-DISCRIMINATING existence test "
              f"(first {nondisc[0]['at']}). Those samples prove nothing; a zero from them is not a "
              f"clean result. Withholding the verdict. ***")
        return 1
    print(f"  control: the existence test discriminated on all {len(ok)} samples")
    bad = [r for r in ok if r["dangling"]]
    print(f"  samples with a DANGLING subject: {len(bad)} of {len(ok)}")
    print("  PREDICATE: 'dangling' = a *-krateo-rbac RoleBinding naming a ServiceAccount that is absent")
    print("  from `get serviceaccounts -A` AT THAT SAMPLE'S INSTANT. This does NOT test that a binding")
    print("  names the CORRECT ServiceAccount: a binding still naming a live, retired-but-not-yet-")
    print("  deleted SA is NOT dangling. A clean result here is consistent with #166 working AND not.")
    tr = transitions(ok)
    print(f"  SUBJECT TRANSITIONS observed between consecutive samples: {len(tr)}")
    for b, t0, t1, before, after in tr[:60]:
        print(f"    {b}: {before} -> {after}   (between {t0} and {t1})")
    lag = [r for r in ok if r.get("laggingCandidates")]
    print(f"  informational: samples where a binding named a SA with a higher-versioned live sibling: "
          f"{len(lag)} of {len(ok)} (naming heuristic, not a verdict)")
    seenl = {}
    for r in lag:
        for c in r["laggingCandidates"]:
            seenl.setdefault((c["binding"], c["sa"], tuple(c["higherSiblings"])), []).append(r["at"])
    for (b, sa, hs), ats in list(seenl.items())[:30]:
        print(f"    {b} -> {sa} while {list(hs)} exist: {len(ats)} sample(s), {ats[0]} .. {ats[-1]}")
    if not bad:
        print("  NO DANGLING SUBJECT SEEN AT ANY SAMPLED INSTANT (see the PREDICATE above; this is not a")
        print("  statement that no stale window existed).")
        print()
        print("  READ THIS AS A BOUND, NOT AS AN ABSENCE. There is a dangling window in the normal")
        print("  path BY CONSTRUCTION, and this detector cannot resolve it. core-provider's")
        print("  retireController (compositiondefinitions/retire.go) calls deploy.Undeploy -- which")
        print("  deletes the retired controller AND its ServiceAccount -- and only THEN")
        print("  deploy.ResubjectDerivedRBAC. Two sequential API round-trips, so expect sub-second.")
        gaps = []
        for i in range(len(ok) - 1):
            x, y = t(ok[i]["at"]), t(ok[i + 1]["at"])
            if x and y:
                gaps.append((y - x).total_seconds())
        gaps.sort()
        med = gaps[len(gaps) // 2] if gaps else None
        shown = ("%.1fs" % med) if med is not None else "unknown"
        print("  The MEASURED median gap between samples here was " + shown + ", so a sub-second")
        print("  window is missed essentially always. A zero therefore means \"shorter than that")
        print("  gap\", never \"no window\".")
        print()
        print("  WHAT A ZERO DOES RULE OUT: a LONG window. Two cases would produce one --")
        print("    (a) a gate-out, where no Observe runs the repair at all. That was unbounded")
        print("        before #166 and is the case this measurement exists for; it needs a")
        print("        WITHHELD component, so a roll that withdrew no CR exercises nothing. That is")
        print("        exactly why the 0.3.434 attempt measured zero and proved nothing.")
        print("    (b) ResubjectDerivedRBAC FAILING after Undeploy has already removed the SA.")
        print("        TRACED by core-provider at kp/main and largely CLOSED: retireController")
        print("        returns the error, Update propagates it, the definition requeues with")
        print("        backoff, and on the retry Undeploy finds the objects already gone and the")
        print("        re-subject runs again. So it is BOUNDED BY THE RECONCILE BACKOFF, not")
        print("        unbounded. One step is inference rather than traced: that the recorded old")
        print("        version survives the failed pass. #457 helps incidentally -- VersionInfo")
        print("        mirrors the served versions, which now linger >= 5m, so the branch stays")
        print("        reachable that long.")
        print("  So (a) is effectively the ONLY long-window case left: the cdc's own Observe")
        print("  re-subjects its binding (#167), which means a long window needs the composition CR")
        print("  to be ABSENT -- i.e. withheld by the dependency gate.")
        print("  If no gate-out occurred in this window, report #166 as STILL OUTSTANDING -- not as")
        print("  a pass.")
        return 0
    first, last = bad[0]["at"], bad[-1]["at"]
    dur = (t(last) - t(first)).total_seconds() if t(first) and t(last) else None
    print(f"  WINDOW OBSERVED: {first} .. {last}"
          + (f"  ({dur:.0f}s, plus up to one interval either side)" if dur is not None else ""))
    seen = {}
    for r in bad:
        for d in r["dangling"]:
            seen.setdefault((d["binding"], d["sa"]), 0)
            seen[(d["binding"], d["sa"])] += 1
    for (b, sa), c in sorted(seen.items(), key=lambda x: -x[1]):
        print(f"    {b} -> {sa}   in {c} sample(s)")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", nargs="?", choices=["baseline", "watch", "report"])
    ap.add_argument("--self-test", action="store_true", help="no cluster access; exit 1 on failure")
    ap.add_argument("--context")
    ap.add_argument("--out")
    ap.add_argument("--seconds", type=int, default=900)
    ap.add_argument("--interval", type=int, default=10)
    a = ap.parse_args()
    if a.self_test:
        sys.exit(self_test())
    if not a.phase or not a.out:
        print("::error::phase and --out are required (or use --self-test)"); sys.exit(2)
    if a.phase in ("baseline", "watch") and not a.context:
        print("::error::--context is required for that phase"); sys.exit(2)
    if a.phase == "baseline": sys.exit(baseline(a.context, a.out))
    if a.phase == "watch": sys.exit(watch(a.context, a.out, a.seconds, a.interval))
    sys.exit(report(a.out))


if __name__ == "__main__":
    main()
