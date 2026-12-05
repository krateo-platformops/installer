#!/usr/bin/env python3
"""Report the strings in a pin's CRDs that will trip the sandbox capture's credential scan.

WHY THIS EXISTS. installer 0.3.692 pinned external-secrets, whose 25 CRDs carry a PEM example in a
schema `description` and an `external-secrets.io/component` label. The sandbox capture's credential
scan matched both, and marketing's run 12 STOPPED AT STEP 4 on two false positives -- a run spent
on a change of mine that nobody had looked at from their side.

The scan is right to stop: it cannot tell a placeholder in documentation from a leaked key. So the
fix is not to loosen it but to tell them BEFORE the roll WHICH FINDINGS a pin introduces -- by
object, path and pattern -- so they can pin an allowlist in a reviewed PR before the run instead of
discovering it at step 4.

SCOPE, AND IT IS A HARD LINE: this tool reports LOCATIONS AND PATTERNS. It emits no sha256. The
allowlist's digests come from dryrun.py's own hit lines, never from a reimplementation -- see
report()'s docstring for the version of this tool that got that wrong and why it mattered.

COVERAGE, STATED BECAUSE IT IS INCOMPLETE AND THAT HAS ALREADY COST A RUN:
    COVERED      the CREDENTIAL scan -- capture/dryrun.py PATTERNS and KEY_HINT
    NOT COVERED  the REDACTION scanner -- capture/redaction/, whose pemBlock
                 refuses PEM armour whose label is a private or secret key,
                 reached through scan.mjs decodedForms() for every string and
                 its decoded forms
Marketing's run 12 stopped at step 4 on the credential scan, and run 13 stopped at step 4 on the
REDACTION scanner -- the SAME external-secrets SecretStore description, a different rule. This tool
reported "nothing the scan would flag" for run 13's charts, which was true of the scanner it models
and silent about the one it does not.

WHY THE SECOND ARM IS NOT BUILT. Marketing's own advice was right: "call that function, don't model
it" -- modelling a security scanner from a description is how the first arm got KEY_HINT's scope
wrong. But calling it means importing and EXECUTING JavaScript from a cloned external repository,
which this environment refuses and should: downloaded repositories are untrusted data. Modelling it
in Python anyway would repeat the exact mistake the first arm already made once. So the arm is
absent and SAID to be absent, here and in every report. A tool honest about covering one scanner is
more useful than one that implies it covers two. Diego's call, 2026-11-21.

PATTERNS AND KEY_HINT ARE COPIED VERBATIM from agentiko-sandbox capture/dryrun.py. They are
duplicated rather than imported because that repo is another session's and is not a dependency of
this one -- so `--verify-patterns` re-reads the source file when it is available locally and refuses
if they have drifted. Never edit them to make an output nicer.

Usage:
  crd-scan-preview.py --chart <oci-ref> --old <ver> --new <ver>   what a pin ADDS
  crd-scan-preview.py --chart <oci-ref> --new <ver>               everything at that version
  crd-scan-preview.py --live --context <ctx> --group <apigroup>   what is on a cluster now
  crd-scan-preview.py --verify-patterns [path]                    check against the real source
  crd-scan-preview.py --self-test                                 offline, no cluster, no network

EXIT CODES: 0 a verdict was given (findings or none), 2 NO verdict could be given. Findings are
reported, never a nonzero exit: this tool says WHICH findings a pin adds; it does not gate.

FAILS CLOSED. "I could not check" must never read as "fine" -- that is the defect class this tool
already shipped once. An empty corpus (a pull that yielded no CustomResourceDefinition, a live
cluster or --group with none), a failed or missing `helm` / `kubectl`, a timeout, output that is not
JSON, and a CRD-bearing file that does not parse are ALL exit 2 with the cause named, and none of
them prints "nothing THE CREDENTIAL SCAN would flag". That sentence is printed only after at least
one CRD was actually read, and every chart arm says how many.

THE EMPTY-CORPUS DEFECT (fixed in PR #1333, main 042d70f). On an empty corpus this tool exited 0
and printed "nothing THE CREDENTIAL SCAN would flag" having scanned nothing. #1333 merged on "56 of
56 checks green" and NO workflow referenced this file, so the green count could not see that the
fix was unread by any check. `--self-test` is that check's stand-in: it covers the new-chart, --old
and --live paths, each with a falsifier (a non-empty clean corpus is exit 0, so the refusal is not
"always refuse"). It is NOT wired into a workflow -- run it before merging a change here. Measured
when this was written: with ONLY the two empty-corpus guards neutered in a scratch copy, exactly
cases 1, 2, 2b, 3, 3b fail (exit 0 and the clean sentence) and every falsifier still passes.
"""
import argparse, io, json, os, re, subprocess, sys, tempfile, glob

# --- verbatim from agentiko-sandbox capture/dryrun.py ---
PATTERNS = {
    "pem_private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "gcp_sa_json": re.compile(r'"private_key_id"\s*:'),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "github_token": re.compile(r"\b(ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    "aws_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "basic_auth_url": re.compile(r"://[^/\s:@]+:(?!\$\()[^/\s@]+@"),
    "bearer": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}"),
}
KEY_HINT = re.compile(r"(?i)(password|passwd|secret|token|apikey|api_key|private_key|client_secret)")
SANDBOX_SRC = os.path.expanduser("~/krateo/agentiko-sandbox/capture/dryrun.py")


def _source_age(path):
    """(commit, iso_date, days_old, dirty) for the checkout holding `path`, or None."""
    d = os.path.dirname(os.path.abspath(path))
    r = subprocess.run(["git", "-C", d, "log", "-1", "--format=%H %cI"],
                       capture_output=True, text=True)
    if r.returncode or not r.stdout.strip():
        return None
    sha, iso = r.stdout.split()[0], r.stdout.split()[1]
    st = subprocess.run(["git", "-C", d, "status", "--porcelain"], capture_output=True, text=True)
    import datetime
    try:
        when = datetime.datetime.fromisoformat(iso)
        days = (datetime.datetime.now(when.tzinfo) - when).total_seconds() / 86400.0
    except Exception:
        days = None
    return (sha[:12], iso, days, bool(st.stdout.strip()))


def verify_patterns(path, max_age_days=2.0, expect_sha=None):
    """Refuse if our copy has drifted -- AND refuse to call a STALE source a verification.

    WHY THE AGE CHECK EXISTS. This function used to print "patterns match against <path>" whenever
    the file parsed, and on 2026-11-21 it printed exactly that against a clone whose HEAD was eight
    days old: certificates.mjs and pemBlock had zero commits in any ref there, and the sandbox run
    it was supposed to mirror was on a different commit entirely. "Match" meant "match a snapshot
    from 2026-11-13". A verification against a stale source is not a verification, and this one read
    identically to one that had worked -- the third check in a single day that returned the
    reassuring answer regardless of the world."""
    if not os.path.exists(path):
        print("  CANNOT VERIFY: %s not present. The patterns below are this file's own copy and may"
              " have drifted. Treat the report as covering ONE scanner." % path)
        return 0
    age = _source_age(path)
    if age is None:
        print("  CANNOT VERIFY: %s is not in a git checkout, so its currency cannot be established."
              % path)
        return 0
    sha, iso, days, dirty = age
    print("  source checkout: %s  %s%s" % (sha, iso, "  (DIRTY)" if dirty else ""))
    if expect_sha:
        # AN AGE LIMIT IS A PROXY; A NAMED COMMIT IS THE THING. Marketing offered to give me the
        # sandbox main SHA their run actually uses, which beats "recent enough" -- a clone can be
        # two hours old and still be a different branch, and 2026-11-21 produced exactly that: a
        # checkout 7.8 days stale that was also not the clone their runs use.
        if not sha.startswith(expect_sha[:len(sha)]) and not expect_sha.startswith(sha):
            print("  WRONG COMMIT: source is at %s, expected %s." % (sha, expect_sha))
            print("  A match against the wrong commit is not a verification. Treat this report as")
            print("  covering ONE scanner and say so.")
            return 1
        print("  commit matches the expected %s" % expect_sha[:12])
        if dirty:
            print("  but the checkout is DIRTY, so its files are not that commit's. Refusing.")
            return 1
    elif days is not None and days > max_age_days:
        print("  STALE SOURCE: that checkout is %.1f days old (limit %.1f). A 'match' against it"
              % (days, max_age_days))
        print("  would mean 'matches a snapshot', not 'matches the scanner that runs'. Fetch it, or")
        print("  treat this report as covering ONE scanner and say so.")
        return 1
    s = io.open(path, encoding="utf-8").read()
    bad = 0
    for name, rx in PATTERNS.items():
        if ('"%s"' % name) not in s:
            print("  DRIFT: pattern %r is not in the source any more" % name); bad = 1
    src_names = set(re.findall(r'^\s*"([a-z0-9_]+)":\s*re\.compile', s, re.M))
    for n in sorted(src_names - set(PATTERNS)):
        print("  DRIFT: the source has pattern %r and we do not" % n); bad = 1
    for name, rx in PATTERNS.items():
        if rx.pattern not in s:
            print("  DRIFT: %r regex text differs from the source" % name); bad = 1
    if KEY_HINT.pattern not in s:
        print("  DRIFT: KEY_HINT differs from the source"); bad = 1
    print("  patterns %s against %s" % ("DRIFTED" if bad else "match", path))
    return bad


def crds_from_dir(root, unreadable=None):
    """Every CustomResourceDefinition under `root`. A file that does not parse is NOT silently
    skipped: if its text names CustomResourceDefinition it may be hiding CRDs, so it is appended to
    `unreadable` (when given) for load_crds() to refuse on. EXEMPT: a file containing `{{` is a Helm
    template, which is NOT supposed to parse as plain YAML -- measured on the pinned third-party
    charts, 57 CRD-naming files (external-secrets 25, kyverno 22, cert-manager 6, clickhouse-operator
    2, cloudnative-pg 1, trust-manager 1) are templated, so refusing them would refuse the normal
    shape of a CRD chart. A file that never names the kind cannot be a CRD we are missing."""
    import yaml  # OUTSIDE the try: a missing PyYAML must be loud, not "0 CRDs read"
    out = []
    for f in glob.glob(os.path.join(root, "**", "*.yaml"), recursive=True):
        text = None
        try:
            text = io.open(f, encoding="utf-8").read()
            docs = list(yaml.safe_load_all(text))
        except Exception as e:
            if unreadable is not None and (text is None or ("CustomResourceDefinition" in text and "{{" not in text)):
                unreadable.append("%s (%s)" % (os.path.relpath(f, root), type(e).__name__))
            continue
        for d in docs:
            if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition":
                out.append(d)
    return out


def findings(crd):
    """Every (path, pattern, matched_string) in one CRD that the scan would flag."""
    name = crd["metadata"]["name"]
    hits = []

    def walk(node, path):
        """Mirrors capture/dryrun.py scan() EXACTLY, including its path format.

        THE CONDITION THAT MATTERS IS `isinstance(v, str) and v`. My first version applied KEY_HINT
        to every dict key and produced a flood: every schema PROPERTY NAME containing "secret"
        (secretKey, secretStoreRef, externalSecretSpec, ...) looked like a finding. The real scan
        only flags a hint-shaped key whose VALUE IS A NON-EMPTY STRING, i.e. an actual key/value
        pair such as a label or an annotation -- never a schema node, whose value is a dict.
        That is why external-secrets produced exactly 25 KEY lines (one label per CRD) and not
        hundreds. Copying the regexes without their scope is not copying the check."""
        if isinstance(node, dict):
            for k, v in node.items():
                p = "%s.%s" % (path, k)
                if KEY_HINT.search(str(k)) and isinstance(v, str) and v:
                    # the VALUE alone: that is what the capture's KEY line digests
                    hits.append((name, p, "KEY_HINT", v))
                walk(v, p)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, "%s[%d]" % (path, i))
        elif isinstance(node, str):
            for pname, rx in PATTERNS.items():
                for m in rx.finditer(node):
                    hits.append((name, path, pname, m.group(0)))

    walk(crd, "")
    return hits


def load_crds(root, what):
    """crds_from_dir(), refusing an EMPTY corpus. A pull that succeeded and yielded no
    CustomResourceDefinition read NOTHING, and `report([])` would then print "nothing THE
    CREDENTIAL SCAN would flag" -- a clean verdict from a scan that scanned nothing. Returns
    (crds, None) or (None, message)."""
    unreadable = []
    crds = crds_from_dir(root, unreadable)
    if unreadable:
        return None, ("%s: %d file(s) could not be parsed and name CustomResourceDefinition, so CRDs "
                      "may have gone UNSCANNED: %s. Refusing rather than report on the rest."
                      % (what, len(unreadable), ", ".join(sorted(unreadable)[:5])))
    if not crds:
        return None, ("%s: pulled OK but it holds 0 CustomResourceDefinition objects, so NOTHING was "
                      "scanned and a clean report would be a verdict on nothing. Wrong chart, or CRDs "
                      "in a layout this tool does not read." % what)
    return crds, None


def pull(chart, version, dest):
    try:
        r = subprocess.run(["helm", "pull", chart, "--version", version, "-d", dest, "--untar"],
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return False, "could not run helm: %s: %s" % (type(e).__name__, e)
    return r.returncode == 0, (r.stderr or r.stdout).strip() or "helm exited %d" % r.returncode


def report(rows, header):
    """Locations and patterns ONLY. THIS TOOL DELIBERATELY EMITS NO sha256.

    It used to, and the digests were WRONG for the only purpose anyone would use them for.
    The capture's allowlist pins, per hit line:
        a PATTERN hit -> sha256 of the WHOLE matched string
        a KEY hit     -> sha256 of the VALUE (for external-secrets, "controller")
    I was hashing the matched SUBSTRING ("-----BEGIN PRIVATE KEY-----") and, for key hits, the
    string "key=value". Those digests look exactly like allowlist digests and would never match,
    so an allowlist built from them would silently fail to suppress anything -- and the failure
    would show up as another step-4 stop, which is the thing this tool exists to prevent.

    A number that looks like an allowlist digest but is not one is worse than no number. The
    division of labour marketing asked for: this tool says WHICH findings a pin adds, by object,
    path and pattern. The digests always come from dryrun.py's own output, never from a
    reimplementation of it."""
    print("  %s" % header)
    print("    COVERS the credential scan (dryrun.py PATTERNS + KEY_HINT) ONLY.")
    print("    Does NOT cover the redaction scanner (capture/redaction/, pemBlock).")
    if not rows:
        print("    nothing THE CREDENTIAL SCAN would flag")
        return
    seen = set()
    for obj, path, pat, s in sorted(rows):
        key = (obj, path, pat, s)
        if key in seen:
            continue
        seen.add(key)
        shown = s if len(s) <= 72 else s[:69] + "..."
        print("    object : %s" % obj)
        print("    path   : %s" % path)
        print("    pattern: %s" % pat)
        print("    %s: %r" % ("value  " if pat == "KEY_HINT" else "matched", shown))
        print()
    print("    %d finding(s) -- locations only; digests come from dryrun.py" % len(seen))


# ---------------------------------------------------------------------------------------------
def self_test():
    """Offline. No cluster, no network, no real helm or kubectl.

    HOW. main() runs IN PROCESS against FAKE `helm` and `kubectl` executables in a temp dir that is
    the ONLY entry on PATH, so the real ones are unreachable by construction (asserted in case 0,
    not assumed) and "a missing binary" is simply an empty PATH. The fake helm copies a fixture
    directory per requested --version into the --untar destination; the fake kubectl prints a file
    and exits with a chosen status. stdout is captured and judged: exit status, and the report's
    own lines parsed back into (object, pattern) pairs -- never a substring count.

    EVERY ARM HAS A FALSIFIER. A refusal case alone passes a tool that ALWAYS refuses, so each
    refusal is paired with a healthy run of the same path that must NOT refuse and a run that must
    report something. The empty-corpus cases are the reason this exists; they FAIL with the guards
    removed (exit 0 and "nothing THE CREDENTIAL SCAN would flag"). Re-prove that after any edit here.

    FIXTURES ARE REBUILT PER CALL (written to disk, re-parsed by the tool), so no case can pass
    because two sides alias the same object."""
    import contextlib, copy, shutil, subprocess as sp
    import yaml
    cases = {"n": 0, "f": 0, "bad": 0}

    def ok(label, cond, falsifier=False):
        cases["n"] += 1
        cases["f"] += 1 if falsifier else 0
        cases["bad"] += 0 if cond else 1
        print("%s  %s%s" % ("  ok  " if cond else "FAIL  ", "[falsifier] " if falsifier else "", label))

    PEM = "-----BEGIN PRIVATE KEY-----\nMIIB"

    def crd(name, pem=False, label=False, group="example.io"):
        d = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
             "metadata": {"name": name, "labels": {}}, "spec": {"group": group, "names": {"kind": "K"},
             "versions": [{"name": "v1", "schema": {"openAPIV3Schema": {"type": "object", "properties": {
                 # a schema PROPERTY NAME with a hint word and a dict value must NOT be flagged
                 "secretKey": {"type": "string", "description": PEM if pem else "plain text"}}}}}]}}
        if label:
            d["metadata"]["labels"]["example.io/secret-token"] = "ctrl"
        return d

    def yml(*crds):
        return "---\n".join(yaml.safe_dump(copy.deepcopy(c)) for c in crds)

    def pairs(out):
        """(object, pattern) per finding, parsed from the report's own lines."""
        objs = [l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("    object :")]
        pats = [l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("    pattern:")]
        return sorted(zip(objs, pats))

    HELM = ('#!/bin/sh\n[ "$1" = pull ] || { echo "fake helm: unexpected $1" >&2; exit 64; }\n'
            'ver=; dest=\nwhile [ $# -gt 0 ]; do case "$1" in --version) ver=$2; shift;; -d) dest=$2; shift;; '
            'esac; shift; done\nsrc="$FAKE_HELM_ROOT/$ver"\n'
            '[ -d "$src" ] || { echo "Error: chart version $ver not found" >&2; exit 1; }\n'
            '/bin/mkdir -p "$dest/chart" && /bin/cp -R "$src/." "$dest/chart/"\n')
    KUBECTL = ('#!/bin/sh\necho "$@" > "$FAKE_KUBECTL_ARGS"\n/bin/cat "$FAKE_KUBECTL_OUT"\n'
               '[ -n "$FAKE_KUBECTL_ERR" ] && echo "$FAKE_KUBECTL_ERR" >&2\nexit ${FAKE_KUBECTL_RC:-0}\n')

    def run(argv, charts=None, kube=None, kube_rc=0, kube_err="", have_helm=True, have_kubectl=True):
        """charts: {version: {filename: text}} ; kube: raw stdout text for `kubectl get crd`."""
        with tempfile.TemporaryDirectory() as td:
            bindir = os.path.join(td, "bin"); os.mkdir(bindir)
            for name, body, have in (("helm", HELM, have_helm), ("kubectl", KUBECTL, have_kubectl)):
                if have:
                    p = os.path.join(bindir, name)
                    io.open(p, "w").write(body); os.chmod(p, 0o755)
            root = os.path.join(td, "charts")
            for ver, files in (charts or {}).items():
                os.makedirs(os.path.join(root, ver))
                for fn, text in files.items():
                    io.open(os.path.join(root, ver, fn), "w").write(text)
            kout = os.path.join(td, "kube.out"); io.open(kout, "w").write(kube or "")
            kargs = os.path.join(td, "kube.args")
            env = {"PATH": bindir, "FAKE_HELM_ROOT": root, "FAKE_KUBECTL_OUT": kout,
                   "FAKE_KUBECTL_ARGS": kargs, "FAKE_KUBECTL_RC": str(kube_rc),
                   "FAKE_KUBECTL_ERR": kube_err}
            saved = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = main(["crd-scan-preview.py"] + argv)
            finally:
                for k, v in saved.items():
                    if v is None: os.environ.pop(k, None)
                    else: os.environ[k] = v
            args = io.open(kargs).read() if os.path.exists(kargs) else None
            return rc, buf.getvalue(), args

    CHART = ["--chart", "oci://x/c"]
    NOTHING = "nothing THE CREDENTIAL SCAN would flag"
    JK = lambda *c: json.dumps({"items": [copy.deepcopy(x) for x in c]})
    CLEAN2 = {"a.yaml": yml(crd("a.example.io")), "b.yaml": yml(crd("b.example.io"))}
    PEMFILE = {"a.yaml": yml(crd("a.example.io"), crd("p.example.io", pem=True, label=True))}

    # 0. the harness itself: the fakes are what resolve, and a real helm is unreachable
    with tempfile.TemporaryDirectory() as td:
        io.open(os.path.join(td, "helm"), "w").write("x"); os.chmod(os.path.join(td, "helm"), 0o755)
        ok("0 harness: with PATH = the fake dir, `helm` resolves INSIDE it and nowhere else",
           shutil.which("helm", path=td) == os.path.join(td, "helm") and shutil.which("kubectl", path=td) is None)
    rc, out, _ = run(CHART + ["--new", "1"], charts={"1": CLEAN2})
    ok("0b harness: the fake helm really delivers CRDs (a healthy pull reaches the scan)",
       rc == 0 and "2 CRD object(s) scanned" in out)

    # 1. THE REGRESSION: an empty corpus is exit 2, on every path
    for label, files in (("a chart with no files at all", {}),
                         ("a chart whose YAML holds no CRD (a ConfigMap)", {"cm.yaml": "kind: ConfigMap\nmetadata: {name: x}\n"})):
        rc, out, _ = run(CHART + ["--new", "1"], charts={"1": files})
        ok("1 NEW-CHART path, %s: exit 2, says 0 CRDs, does NOT say clean" % label,
           rc == 2 and "0 CustomResourceDefinition" in out and NOTHING not in out)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": CLEAN2, "2": {}})
    ok("2 --old path, NEW side empty: exit 2, no clean verdict", rc == 2 and NOTHING not in out and "oci://x/c 2" in out and "0 CustomResourceDefinition" in out)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": {}, "2": CLEAN2})
    ok("2b --old path, OLD side empty (a different branch of main): exit 2, no clean verdict",
       rc == 2 and NOTHING not in out and "0 CustomResourceDefinition" in out)
    rc, out, _ = run(["--live", "--context", "c"], kube=JK())
    ok("3 --live path, cluster with no CRDs: exit 2, no clean verdict", rc == 2 and NOTHING not in out and "0 CRD" in out)
    rc, out, _ = run(["--live", "--context", "c", "--group", "nope.io"], kube=JK(crd("a.example.io")))
    ok("3b --live path, --group matching none of a NON-empty cluster: exit 2 (the filter emptied it)",
       rc == 2 and NOTHING not in out and "nope.io" in out)

    # 1-3 FALSIFIERS: the same paths on a NON-empty clean corpus are exit 0 and DO say clean
    rc, out, _ = run(CHART + ["--new", "1"], charts={"1": CLEAN2})
    ok("F1 new-chart, 2 clean CRDs: exit 0 and says clean (so the refusal is not 'always refuse')",
       rc == 0 and NOTHING in out and pairs(out) == [], falsifier=True)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": CLEAN2, "2": CLEAN2})
    ok("F2 --old, both sides non-empty and clean: exit 0 and says clean", rc == 0 and NOTHING in out, falsifier=True)
    rc, out, _ = run(["--live", "--context", "c"], kube=JK(crd("a.example.io"), crd("b.example.io")))
    ok("F3 --live, 2 clean CRDs: exit 0 and says clean", rc == 0 and NOTHING in out, falsifier=True)
    rc, out, _ = run(["--live", "--context", "c", "--group", "g.io"],
                     kube=JK(crd("a.example.io", group="g.io"), crd("b.example.io")))
    ok("F3b --live --group g.io: exit 0 (the group HAS a CRD, among others)", rc == 0 and NOTHING in out, falsifier=True)

    # 4. a non-empty corpus WITH findings: the contract is REPORT, exit 0, never a gate
    rc, out, _ = run(CHART + ["--new", "1"], charts={"1": PEMFILE})
    ok("4 new-chart with a PEM description and a hint-named label: exit 0 (a report, not a gate), "
       "exactly {pem_private_key, KEY_HINT} on p.example.io and NOTHING on a.example.io",
       rc == 0 and NOTHING not in out and
       pairs(out) == [("p.example.io", "KEY_HINT"), ("p.example.io", "pem_private_key")]
       and "2 finding(s)" in out, falsifier=True)
    ok("4b the schema PROPERTY NAMED secretKey (dict value) is not flagged -- only a hint-named key "
       "with a non-empty STRING value is (the first version flooded)",
       not any(h[2] == "KEY_HINT" and "secretKey" in h[1] for h in findings(crd("z", pem=True))), falsifier=True)
    rc, out, _ = run(["--live", "--context", "c"], kube=JK(crd("a.example.io"), crd("p.example.io", pem=True)))
    ok("4c --live with a finding: exit 0, reports p.example.io pem_private_key",
       rc == 0 and pairs(out) == [("p.example.io", "pem_private_key")], falsifier=True)

    # 5. --old delta: ADDED / REMOVED / identical
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": CLEAN2, "2": PEMFILE})
    added, _, removed = out.partition("findings REMOVED")
    ok("5 --old delta, a pin that ADDS a finding: it is under ADDED (exact pairs), nothing REMOVED",
       rc == 0 and pairs(added) == [("p.example.io", "KEY_HINT"), ("p.example.io", "pem_private_key")]
       and removed == "", falsifier=True)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": PEMFILE, "2": CLEAN2})
    added, _, removed = out.partition("findings REMOVED")
    ok("5b the reverse: ADDED is empty (clean), the two findings are under REMOVED",
       rc == 0 and NOTHING in added and pairs(removed) == [("p.example.io", "KEY_HINT"), ("p.example.io", "pem_private_key")],
       falsifier=True)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": PEMFILE, "2": PEMFILE})
    ok("5c an IDENTICAL pair reports NOTHING added and no REMOVED section, though the finding exists "
       "(so 5/5b are not 'print every finding')", rc == 0 and NOTHING in out and "REMOVED" not in out
       and pairs(out) == [], falsifier=True)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"], charts={"1": {"a.yaml": yml(crd("a.example.io"))}, "2": PEMFILE})
    ok("5d a finding on a CRD that exists ONLY in the new chart is ADDED (matched by content, not position)",
       rc == 0 and ("p.example.io", "pem_private_key") in pairs(out), falsifier=True)

    # 6. the CRD count in the header, asserted as a NUMBER, on every arm
    rc, out, _ = run(CHART + ["--new", "1"],
                     charts={"1": {"a.yaml": yml(crd("a"), crd("b"), crd("c"))}})
    ok("6 new-chart header says exactly 3 CRD object(s)", "(3 CRD object(s) scanned)" in out, falsifier=True)
    rc, out, _ = run(CHART + ["--old", "1", "--new", "2"],
                     charts={"1": {"a.yaml": yml(crd("a"))}, "2": {"a.yaml": yml(crd("a"), crd("b"), crd("c"))}})
    ok("6b --old header says exactly 3 new + 1 old (the two sides are not swapped)",
       "(3 new + 1 old CRD object(s) scanned)" in out, falsifier=True)
    rc, out, _ = run(["--live", "--context", "c"], kube=JK(crd("a"), crd("b"), crd("c", group="g.io")))
    ok("6c --live header says exactly 3 object(s)", "LIVE CRDs: 3 object(s) scanned" in out, falsifier=True)
    rc, out, _ = run(["--live", "--context", "c", "--group", "g.io"], kube=JK(crd("a"), crd("b"), crd("c", group="g.io")))
    ok("6d --live --group header counts the FILTERED set (1), not the cluster (3)",
       "in g.io: 1 object(s) scanned" in out, falsifier=True)

    # 7. FAIL CLOSED: could not check is never fine, and the cause is named
    rc, out, _ = run(CHART + ["--new", "9"], charts={"1": CLEAN2})
    ok("7 helm fails (version not found): exit 2, names the chart, version and helm's own message",
       rc == 2 and "oci://x/c 9" in out and "not found" in out and NOTHING not in out)
    rc, out, _ = run(CHART + ["--new", "1"], charts={"1": CLEAN2}, have_helm=False)
    ok("7b helm not installed: exit 2, says it could not RUN helm (no traceback)",
       rc == 2 and "could not run helm" in out and NOTHING not in out)
    rc, out, _ = run(CHART + ["--old", "9", "--new", "1"], charts={"1": CLEAN2})
    ok("7c the OLD pull fails: exit 2, names the OLD version", rc == 2 and "oci://x/c 9" in out and NOTHING not in out)
    rc, out, _ = run(CHART + ["--new", "1"],
                     charts={"1": dict(CLEAN2, **{"broken.yaml": "kind: CustomResourceDefinition\nmetadata: [unclosed\n"})})
    ok("7d a file that NAMES CustomResourceDefinition and does not parse: exit 2, names the file "
       "(it is not silently skipped, leaving 'clean' for the 2 CRDs that did parse)",
       rc == 2 and "broken.yaml" in out and "UNSCANNED" in out and NOTHING not in out)
    rc, out, _ = run(CHART + ["--new", "1"],
                     charts={"1": dict(CLEAN2, **{"tpl.yaml": "{{- if .Values.x }}\nkind: ConfigMap\n{{- end }}\n"})})
    ok("7e FALSIFIER: an unparseable file that never names the CRD kind does NOT refuse",
       rc == 0 and "2 CRD object(s) scanned" in out, falsifier=True)
    rc, out, _ = run(CHART + ["--new", "1"],
                     charts={"1": dict(CLEAN2, **{"t.yaml": "{{- if .Values.installCRDs }}\nkind: CustomResourceDefinition\nspec: {a: [\n{{- end }}\n"})})
    ok("7e2 FALSIFIER: a Helm-TEMPLATED file that names the kind and does not parse does NOT refuse "
       "(templated CRDs are the normal shape of a third-party chart)",
       rc == 0 and "2 CRD object(s) scanned" in out and NOTHING in out, falsifier=True)
    rc, out, _ = run(CHART + ["--new", "1"],
                     charts={"1": dict(CLEAN2, **{"b.yaml": "kind: CustomResourceDefinition\nspec: {a: [\n"})})
    ok("7e3 a genuinely broken NON-template file that names the kind still refuses, naming the file",
       rc == 2 and "b.yaml" in out and NOTHING not in out)
    rc, out, args = run(["--live", "--context", "ctx-7"], kube="", kube_rc=1, kube_err="Unable to connect to the server")
    ok("7f kubectl fails: exit 2, relays kubectl's message, and the --context REALLY reached kubectl",
       rc == 2 and "Unable to connect" in out and args is not None and "--context ctx-7" in args)
    rc, out, _ = run(["--live", "--context", "c"], kube="", have_kubectl=False)
    ok("7g kubectl not installed: exit 2, 'could not run kubectl' (no traceback)", rc == 2 and "could not run kubectl" in out)
    for label, body in (("not JSON", "<html>502</html>"), ("JSON with no `items`", "{}"), ("`items` is not a list", '{"items": 3}'),
                        ("empty stdout", "")):
        rc, out, _ = run(["--live", "--context", "c"], kube=body)
        ok("7h kubectl output %s: exit 2, 'not a CRD list', no clean verdict" % label,
           rc == 2 and "not a CRD list" in out and NOTHING not in out)
    rc, out, args = run(["--live", "--context", "c"], kube=JK(crd("a")))
    ok("7i FALSIFIER: the same kubectl stub with a valid CRD list is exit 0", rc == 0 and args is not None, falsifier=True)

    # 8. no-op / malformed invocations say nothing clean
    for argv, label in (([], "no arguments"), (CHART, "--chart without --new"), (["--new", "1"], "--new without --chart"),
                        (["--live"], "--live without --context")):
        rc, out, _ = run(argv, charts={"1": CLEAN2})
        ok("8 %s: exit 2, no clean verdict" % label, rc == 2 and NOTHING not in out)

    # 9. findings(): every PATTERN fires on its own sample; benign text fires none
    SAMPLES = {"pem_private_key": "-----BEGIN RSA PRIVATE KEY-----", "gcp_sa_json": '"private_key_id": "x"',
               # Built by join, like the ghp_/AKIA samples below, so NO jwt-shaped literal
               # appears in this source: the repo's own gitleaks scan flags one (rule `jwt`)
               # and allowlisting the path would blind that scanner to a REAL token added here
               # later. The runtime value is identical, so the PATTERNS["jwt"] arm still fires.
               "jwt": ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3",
                                "SflKxwRJSMeKKF2QT4fw"]),
               "github_token": "ghp_" + "a" * 24, "aws_key": "AKIA" + "A" * 16,
               "basic_auth_url": "https://user:pass@host/x", "bearer": "Bearer " + "a" * 24}
    ok("9 the sample table covers EXACTLY the PATTERNS keys (a new pattern forces a new sample)",
       set(SAMPLES) == set(PATTERNS))
    miss = [n for n, smp in SAMPLES.items() if (n not in [h[2] for h in findings(
        {"metadata": {"name": "z"}, "d": smp})])]
    ok("9b every pattern fires on its sample (misses: %s)" % (miss or "none"), not miss)
    benign = ["plain text", "https://host/path", "a bearer of news", "ghp_short", "AKIAshort", "$(user):$(pw)"]
    ok("9c FALSIFIER: benign strings fire no pattern",
       all(findings({"metadata": {"name": "z"}, "d": b}) == [] for b in benign), falsifier=True)
    ok("9d KEY_HINT needs a non-empty STRING value: '' and a dict value are not findings, 'x' is",
       [h[3] for h in findings({"metadata": {"name": "z"}, "labels": {"secret-a": "", "secret-b": {"k": 1}, "secret-c": "x"}})] == ["x"])

    # 10. --verify-patterns, against a throwaway git checkout of a generated source
    def src_text(drop=None, extra=None):
        lines = ["PATTERNS = {"]
        for n, rx in PATTERNS.items():
            if n != drop:
                lines.append('    "%s": re.compile(r"%s"),' % (n, rx.pattern))
        if extra:
            lines.append('    "%s": re.compile(r"zzz"),' % extra)
        lines += ["}", 'KEY_HINT = re.compile(r"%s")' % KEY_HINT.pattern]
        return "\n".join(lines) + "\n"

    def checkout(text, date=None):
        d = tempfile.mkdtemp(dir=td10)
        genv = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
                    GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        if date:
            genv["GIT_COMMITTER_DATE"] = genv["GIT_AUTHOR_DATE"] = date
        p = os.path.join(d, "dryrun.py")
        io.open(p, "w").write(text)
        for c in (["init", "-q"], ["add", "dryrun.py"], ["commit", "-q", "-m", "x"]):
            sp.run(["git", "-C", d] + c, env=genv, check=True, capture_output=True)
        return p

    def verify(*a, **k):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = verify_patterns(*a, **k)
        return rc, buf.getvalue()

    with tempfile.TemporaryDirectory() as td10:
        rc, out = verify(checkout(src_text()))
        ok("10 a fresh source with identical patterns: rc 0, 'match'", rc == 0 and "match" in out and "DRIFT" not in out, falsifier=True)
        rc, out = verify(checkout(src_text(drop="jwt")))
        ok("10b the source LOST a pattern we still carry: rc 1, DRIFT naming it", rc == 1 and "'jwt'" in out)
        rc, out = verify(checkout(src_text(extra="new_rule")))
        ok("10c the source GAINED a pattern we lack: rc 1, DRIFT naming it", rc == 1 and "new_rule" in out)
        rc, out = verify(checkout(src_text().replace("password", "passw0rd")))
        ok("10d KEY_HINT differs: rc 1, DRIFT", rc == 1 and "KEY_HINT differs" in out)
        rc, out = verify(checkout(src_text(), date="2020-01-01T00:00:00+0000"))
        ok("10e a matching but STALE (years-old) source: rc 1, 'STALE SOURCE' -- a match against a snapshot is not a verification",
           rc == 1 and "STALE SOURCE" in out)
        p = checkout(src_text())
        rc, out = verify(p, expect_sha="0" * 12)
        ok("10f --expect-sha naming a different commit: rc 1, WRONG COMMIT", rc == 1 and "WRONG COMMIT" in out)
        sha = sp.run(["git", "-C", os.path.dirname(p), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        rc, out = verify(p, expect_sha=sha)
        ok("10g FALSIFIER: --expect-sha naming the real HEAD, clean: rc 0", rc == 0 and "matches the expected" in out, falsifier=True)
        io.open(p, "a").write("# dirty\n")
        rc, out = verify(p, expect_sha=sha)
        ok("10h the right commit but a DIRTY tree: rc 1 ('its files are not that commit's')", rc == 1 and "DIRTY" in out)
        d2 = tempfile.mkdtemp(dir=td10); q = os.path.join(d2, "dryrun.py"); io.open(q, "w").write(src_text())
        rc, out = verify(q)
        ok("10i CURRENT CONTRACT, pinned so a change is deliberate: a source not in git is 'CANNOT VERIFY' with rc 0 "
           "(the caller must read the words; this arm is advisory, unlike the chart/live arms)",
           rc == 0 and "CANNOT VERIFY" in out and "match" not in out.replace("CANNOT VERIFY", ""))
        rc, out = verify(os.path.join(td10, "absent.py"))
        ok("10j CURRENT CONTRACT: an absent source is 'CANNOT VERIFY', rc 0", rc == 0 and "CANNOT VERIFY" in out)

    good = cases["bad"] == 0
    print("self-test: %d case(s), %d falsifier(s), %d failure(s)" % (cases["n"], cases["f"], cases["bad"]))
    return 0 if good else 1


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--chart"); ap.add_argument("--old"); ap.add_argument("--new")
    ap.add_argument("--live", action="store_true"); ap.add_argument("--context"); ap.add_argument("--group")
    ap.add_argument("--self-test", action="store_true", dest="self_test")
    ap.add_argument("--verify-patterns", nargs="?", const=SANDBOX_SRC, default=None)
    ap.add_argument("--expect-sha", default=None,
                    help="the sandbox commit the scan actually runs from; refuses on any other. "
                         "Preferred over the age heuristic -- a recent clone can still be the "
                         "wrong branch.")
    a = ap.parse_args(argv[1:])

    if a.self_test:
        return self_test()

    if a.verify_patterns is not None:
        return verify_patterns(a.verify_patterns, expect_sha=a.expect_sha)

    if a.live:
        if not a.context:
            print("--live needs --context"); return 2
        cmd = ["kubectl", "--context", a.context, "--request-timeout=60s", "get", "crd", "-o", "json"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as e:
            print("  could not run kubectl: %s: %s" % (type(e).__name__, e)); return 2
        if r.returncode:
            print("  kubectl failed: %s" % (r.stderr or "")[:200]); return 2
        try:
            doc = json.loads(r.stdout)
            items = doc["items"]
            if not isinstance(items, list) or not all(isinstance(c, dict) for c in items):
                raise ValueError("`items` is not a list of objects")
        except (ValueError, KeyError, TypeError) as e:
            print("  kubectl output is not a CRD list (%s: %s): NOTHING was scanned, no verdict"
                  % (type(e).__name__, e)); return 2
        if a.group:
            items = [c for c in items if (c.get("spec") or {}).get("group") == a.group]
        if not items:
            print("  0 CRD object(s) read%s: NOTHING was scanned, so there is no clean verdict to give"
                  % (" in group %s" % a.group if a.group else "")); return 2
        rows = []
        for c in items:
            rows += findings(c)
        report(rows, "LIVE CRDs%s: %d object(s) scanned" % (" in %s" % a.group if a.group else "", len(items)))
        return 0

    if not (a.chart and a.new):
        print("need --chart and --new (and --old for a delta)"); return 2

    with tempfile.TemporaryDirectory() as td:
        ok, err = pull(a.chart, a.new, os.path.join(td, "new"))
        if not ok:
            print("  pull %s %s failed: %s" % (a.chart, a.new, err[:160])); return 2
        new_crds, err = load_crds(os.path.join(td, "new"), "%s %s" % (a.chart, a.new))
        if new_crds is None:
            print("  " + err); return 2
        new_rows = []
        for c in new_crds:
            new_rows += findings(c)
        if not a.old:
            report(new_rows, "%s %s: all findings (%d CRD object(s) scanned)"
                   % (a.chart, a.new, len(new_crds)))
            return 0
        ok, err = pull(a.chart, a.old, os.path.join(td, "old"))
        if not ok:
            print("  pull %s %s failed: %s" % (a.chart, a.old, err[:160])); return 2
        old_crds, err = load_crds(os.path.join(td, "old"), "%s %s" % (a.chart, a.old))
        if old_crds is None:
            print("  " + err); return 2
        old_rows = set()
        for c in old_crds:
            old_rows |= set(findings(c))
        added = [r for r in new_rows if r not in old_rows]
        removed = [r for r in old_rows if r not in set(new_rows)]
        report(added, "%s %s -> %s: findings ADDED (these need allowlisting) (%d new + %d old CRD object(s) scanned)"
               % (a.chart, a.old, a.new, len(new_crds), len(old_crds)))
        if removed:
            print()
            report(removed, "findings REMOVED (allowlist entries that will stop matching)")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
