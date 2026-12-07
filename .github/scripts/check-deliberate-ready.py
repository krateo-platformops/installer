#!/usr/bin/env python3
"""hack/roll-snapshot.py's DELIBERATE_READY must equal plumbing's exported `deliberate` table.

WHY. DELIBERATE_READY is the set of Ready verdicts that mean "this is on purpose, do not wait on it
and do not report it". It is a hand-copied duplicate of the `deliberate` table that
krateo-platformops/plumbing exports at conditions/ready-reasons-tables.json. The copy was verified
byte-identical once; plumbing then released twice (v1.134.0, v1.135.0) and the two agreed only
because somebody had looked. A duplicate that nothing compares is a duplicate that drifts, and the
drift is silent: a reason that becomes deliberate upstream but stays out of the tuple is reported as
a stuck composition on every roll.

WHY THE TUPLE IS NOT FETCHED INSTEAD. roll-snapshot.py must stay dependency-free: it runs during a
roll under `python3 -I`, on whatever machine holds it -- no PyYAML, no network, no `gh`. So the
literal stays and THIS gate (stdlib only, like the tool) compares it against upstream.

THE UPSTREAM POINT IS A TAG, NEVER main. The file carries no self-version by design: the tag is the
version and `tablesDigest` lets a reader assert the bytes. Both are pinned below. Moving the pin is
a visible two-line edit (PLUMBING_TAG and PLUMBING_DIGEST), reviewed like any other pin.

WHAT IS ASSERTED, in this order, each one a REFUSAL (exit 2) rather than a skip:
  1. the file at the pinned tag is fetchable, parses, and has schemaVersion 1 and both tables;
  2. tablesDigest recomputed from the bytes just read (sha256 of the compact JSON of
     {"terminal","deliberate"}) equals the file's own tablesDigest -- a truncated or corrupted
     fetch cannot pass;
  3. that digest equals PLUMBING_DIGEST -- a tag moved upstream after it was pinned cannot pass;
  4. DELIBERATE_READY, read from roll-snapshot.py by ast (never imported), equals the `deliberate`
     array as "<status>/<reason>" pairs. On a mismatch both sets are printed, naming which side
     holds what (exit 1).

`terminal` is digest-covered but NOT compared: roll-snapshot.py encodes no terminal-ness.

    python3 .github/scripts/check-deliberate-ready.py                          check at the pin
    python3 .github/scripts/check-deliberate-ready.py --tag T --digest sha256:..   probe another tag
    python3 .github/scripts/check-deliberate-ready.py --self-test              offline falsifiers
"""
import ast
import hashlib
import json
import subprocess
import sys

UPSTREAM_REPO = "krateo-platformops/plumbing"
UPSTREAM_PATH = "conditions/ready-reasons-tables.json"
# THE PIN. Change both together; the digest is read from the file at the tag, not from memory.
PLUMBING_TAG = "v1.135.0"
PLUMBING_DIGEST = "sha256:051c4ccba18f30b7e14c17f20c10ea7c8f1e76ab36463459cbd168f81045926e"
ROLL_SNAPSHOT = "hack/roll-snapshot.py"
CONST = "DELIBERATE_READY"


def tool_set(src):
    """DELIBERATE_READY from the tool's source, via ast. (set_of_pairs, error)."""
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return None, "%s does not parse: %s" % (ROLL_SNAPSHOT, e)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == CONST for t in node.targets):
            try:
                val = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                return None, "%s is not a literal in %s" % (CONST, ROLL_SNAPSHOT)
            if not isinstance(val, (tuple, list)) or not all(isinstance(x, str) and x.count("/") == 1 for x in val):
                return None, "%s is not a tuple of '<status>/<reason>' strings" % CONST
            if len(set(val)) != len(val):
                return None, "%s has duplicate entries: %s" % (CONST, sorted(val))
            if not val:
                return None, "%s is EMPTY" % CONST
            return set(val), None
    return None, "%s not found in %s" % (CONST, ROLL_SNAPSHOT)


def compact_digest(terminal, deliberate):
    body = json.dumps({"terminal": terminal, "deliberate": deliberate},
                      separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def upstream_set(raw, pinned_digest):
    """Validate the fetched bytes and return (set_of_pairs, error). Every defect is an error."""
    try:
        doc = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        return None, "upstream file is not parseable JSON: %s" % e
    if not isinstance(doc, dict):
        return None, "upstream file is not a JSON object"
    for k in ("schemaVersion", "tablesDigest", "terminal", "deliberate"):
        if k not in doc:
            return None, "upstream file lacks required key %r (keys: %s)" % (k, sorted(doc))
    if doc["schemaVersion"] != 1:
        return None, "upstream schemaVersion is %r, this gate understands 1" % (doc["schemaVersion"],)
    term, delib = doc["terminal"], doc["deliberate"]
    if not isinstance(term, list) or not term or not isinstance(delib, list) or not delib:
        return None, "upstream terminal/deliberate is not a non-empty list"
    got = compact_digest(term, delib)
    if got != doc["tablesDigest"]:
        return None, ("DIGEST MISMATCH: the file claims tablesDigest %s but its own bytes hash to %s "
                      "-- corrupted, truncated, or the digest covers something else"
                      % (doc["tablesDigest"], got))
    if got != pinned_digest:
        return None, ("PIN MISMATCH: the file at the pinned tag has digest %s, the pin says %s "
                      "-- the tag moved or the pin was edited without the digest" % (got, pinned_digest))
    pairs = set()
    for r in delib:
        if not (isinstance(r, dict) and isinstance(r.get("reason"), str) and isinstance(r.get("status"), str)
                and r["reason"] and r["status"]):
            return None, "malformed deliberate row: %r" % (r,)
        pairs.add("%s/%s" % (r["status"], r["reason"]))
    if len(pairs) != len(delib):
        return None, "upstream deliberate table has duplicate rows"
    return pairs, None


def compare(mine, up, tag):
    if mine == up:
        return []
    out = ["%s (%s) differs from %s %s at %s." % (CONST, ROLL_SNAPSHOT, UPSTREAM_REPO, UPSTREAM_PATH, tag),
           "  roll-snapshot.py has : %s" % sorted(mine),
           "  plumbing %s has: %s" % (tag, sorted(up))]
    if mine - up:
        out.append("  ONLY in roll-snapshot.py (not deliberate upstream): %s" % sorted(mine - up))
    if up - mine:
        out.append("  ONLY in plumbing (missing from roll-snapshot.py): %s" % sorted(up - mine))
    return out


def fetch(tag):
    r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                        "repos/%s/contents/%s?ref=refs/tags/%s" % (UPSTREAM_REPO, UPSTREAM_PATH, tag)],
                       capture_output=True, text=True, timeout=180)
    if r.returncode or not r.stdout.strip():
        return None, "could not fetch %s:%s @ refs/tags/%s -- %s" % (
            UPSTREAM_REPO, UPSTREAM_PATH, tag, (r.stderr or r.stdout).strip()[:200] or "empty response")
    return r.stdout, None


def run(src, raw, tag, digest):
    """(exit code, lines). 2 = refusal, 1 = drift, 0 = agree."""
    mine, err = tool_set(src)
    if err:
        return 2, ["REFUSED: " + err]
    up, err = upstream_set(raw, digest)
    if err:
        return 2, ["REFUSED: " + err]
    bad = compare(mine, up, tag)
    if bad:
        return 1, bad
    return 0, ["OK: %s equals plumbing %s deliberate (%d pair(s): %s), digest %s"
               % (CONST, tag, len(up), sorted(up), digest)]


def _fixture():
    term = [{"reason": "A", "needsFalse": True}, {"reason": "B", "needsFalse": False}]
    delib = [{"reason": "ReconcilePaused", "status": "Unknown"}, {"reason": "TerminalByDesign", "status": "False"}]
    d = compact_digest(term, delib)
    doc = {"schemaVersion": 1, "source": {"module": "m", "package": "p"}, "tablesDigest": d,
           "terminal": term, "deliberate": delib}
    return doc, d


def self_test():
    doc, d = _fixture()
    raw = json.dumps(doc, indent=2)
    src = 'X = 1\nDELIBERATE_READY = ("Unknown/ReconcilePaused",\n   "False/TerminalByDesign")\n'
    cases = []

    def case(label, src_, raw_, digest_, want):
        code, lines = run(src_, raw_, "vT", digest_)
        cases.append((label, code == want, code, lines))

    def mut(f):
        x = json.loads(raw)
        f(x)
        return json.dumps(x)
    case("agreement passes", src, raw, d, 0)
    case("corrupt tool entry (status flipped) is DRIFT", src.replace("Unknown/ReconcilePaused", "False/ReconcilePaused"), raw, d, 1)
    case("tool missing one entry is DRIFT", src.replace('\n   "False/TerminalByDesign")', ")"), raw, d, 1)
    case("tool has an extra entry is DRIFT", src.replace('"False/TerminalByDesign"', '"False/TerminalByDesign", "Unknown/Extra"'), raw, d, 1)
    case("altered deliberate byte: own digest catches it", src, mut(lambda x: x["deliberate"][0].update(reason="ReconcilePausex")), d, 2)
    case("altered terminal byte: own digest catches it", src, mut(lambda x: x["terminal"][0].update(needsFalse=False)), d, 2)
    case("truncated file is refused", src, raw[: len(raw) // 2], d, 2)
    case("missing key is refused", src, mut(lambda x: x.pop("deliberate")), d, 2)
    case("missing tablesDigest is refused", src, mut(lambda x: x.pop("tablesDigest")), d, 2)
    case("schemaVersion 2 is refused", src, mut(lambda x: x.update(schemaVersion=2)), d, 2)
    case("empty deliberate is refused", src, mut(lambda x: x.update(deliberate=[])), d, 2)
    case("pin digest differing from a self-consistent file is refused", src, raw, "sha256:" + "0" * 64, 2)
    case("DELIBERATE_READY absent from tool is refused", "Y = 1\n", raw, d, 2)
    case("DELIBERATE_READY empty is refused", "DELIBERATE_READY = ()\n", raw, d, 2)
    case("DELIBERATE_READY not a literal is refused", "DELIBERATE_READY = tuple(f())\n", raw, d, 2)
    case("tool source that does not parse is refused", "DELIBERATE_READY = (\n", raw, d, 2)
    fails = 0
    for label, ok, code, lines in cases:
        print("  %s %s (exit %d)" % ("ok  " if ok else "FAIL", label, code))
        fails += not ok
    print("check-deliberate-ready self-test: %d case(s), %d failure(s)" % (len(cases), fails))
    return 1 if fails else 0


def main(argv):
    if "--self-test" in argv:
        return self_test()
    tag, digest = PLUMBING_TAG, PLUMBING_DIGEST
    if "--tag" in argv:
        i = argv.index("--tag")
        tag = argv[i + 1] if i + 1 < len(argv) else ""
        if "--digest" not in argv:
            print("::error::check-deliberate-ready: --tag requires --digest (a probe at another tag "
                  "must name the digest it expects)")
            return 2
        j = argv.index("--digest")
        digest = argv[j + 1] if j + 1 < len(argv) else ""
    if not tag or not digest:
        print("::error::check-deliberate-ready: empty tag or digest")
        return 2
    try:
        src = open(ROLL_SNAPSHOT, encoding="utf-8").read()
    except OSError as e:
        print("::error::check-deliberate-ready: REFUSED: cannot read %s: %s" % (ROLL_SNAPSHOT, e))
        return 2
    raw, err = fetch(tag)
    if err:
        # FAIL, never skip: an unreachable source reads exactly like a clean comparison.
        print("::error::check-deliberate-ready: REFUSED: " + err)
        return 2
    code, lines = run(src, raw, tag, digest)
    for l in lines:
        print(("::error::check-deliberate-ready: " + l) if code and not l.startswith("  ") else l)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
