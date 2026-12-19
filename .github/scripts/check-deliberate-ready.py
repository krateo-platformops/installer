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
    python3 .github/scripts/check-deliberate-ready.py --drift [--resolve-tag T]  the ALARM: has plumbing's
                                                                               newest root tag moved the tables?
    python3 .github/scripts/check-deliberate-ready.py --self-test              offline falsifiers

TWO ARMS, TWO JOBS. The pinned arm reads a tag that never changes, so on its own it can never go red
from upstream activity: it proves the copy matches v1.135.0, not that v1.135.0 is still current. The
DRIFT arm (--drift) lists plumbing's tags, takes the newest ROOT release tag, reads its file and
compares ITS `deliberate` with DELIBERATE_READY. tablesDigest also covers `terminal`, which this repo
vendors nothing from, so the digest alone is not the signal (v1.134.0 -> v1.135.0 moved it with
`deliberate` byte-identical). Three outcomes:
  exit 1  `deliberate` differs from DELIBERATE_READY: DRIFT, re-review and edit the tuple.
  exit 0  `deliberate` equal but tablesDigest != the pin: a ::warning:: ("terminal changed, bump the
          pin, no table review"). Not red on purpose: nothing is unprotected (the pinned arm still
          asserts the copy against the pinned bytes), and a job that is red on most plumbing releases
          gets muted. The warning keeps the stale pin visible, worded unlike DRIFT.
  exit 0  `deliberate` equal and digest == the pin.
Anything that stops the arm answering -- listing failure, no root tag, fetch failure, a file that does
not validate -- is exit 2 and never reads as drift or as a pass.

THE TAG FILTER IS ANCHORED ^v<N>.<N>.<N>$. plumbing also carries nested-module tags (helm4/v0.x.y)
that do not hold this file; picking one would refuse on a missing file and read as an outage.
"""
import ast
import hashlib
import json
import re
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


def _gh(args):
    """(CompletedProcess, error). A missing `gh` or a timeout is an ERROR, never an uncaught
    traceback: Python exits 1 on one, which is the exit code that means DRIFT."""
    try:
        return subprocess.run(["gh", "api"] + args, capture_output=True, text=True, timeout=180), None
    except (OSError, subprocess.SubprocessError) as e:
        return None, "could not run gh: %s" % e


def fetch(tag):
    r, gerr = _gh(["-H", "Accept: application/vnd.github.raw",
                   "repos/%s/contents/%s?ref=refs/tags/%s" % (UPSTREAM_REPO, UPSTREAM_PATH, tag)])
    if gerr:
        return None, gerr
    if r.returncode or not r.stdout.strip():
        return None, "could not fetch %s:%s @ refs/tags/%s -- %s" % (
            UPSTREAM_REPO, UPSTREAM_PATH, tag, (r.stderr or r.stdout).strip()[:200] or "empty response")
    return r.stdout, None


ROOT_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")  # anchored: helm4/v0.1.0, -rc, +build never match


def newest_root_tag(tags):
    best = None
    for t in tags:
        m = ROOT_TAG.match(t)
        if m:
            key = tuple(int(x) for x in m.groups())
            if best is None or key > best[0]:
                best = (key, t)
    return best[1] if best else None


def list_tags():
    r, gerr = _gh(["--paginate", "repos/%s/git/matching-refs/tags/" % UPSTREAM_REPO, "--jq", ".[].ref"])
    if gerr:
        return None, gerr
    if r.returncode:
        return None, "could not list %s tags -- %s" % (UPSTREAM_REPO, (r.stderr or r.stdout).strip()[:200])
    return [x[len("refs/tags/"):] for x in r.stdout.split() if x.startswith("refs/tags/")], None


def drift(src, pinned_digest, pinned_tag, lister=list_tags, fetcher=fetch, resolved=None):
    """The alarm. (exit code, lines): 0 unchanged, 1 DRIFT, 2 refusal."""
    mine, err = tool_set(src)
    if err:
        return 2, ["REFUSED: " + err]
    tags, err = lister()
    if err:
        return 2, ["REFUSED: " + err]
    if not tags:
        return 2, ["REFUSED: %s listed ZERO tags" % UPSTREAM_REPO]
    latest = resolved or newest_root_tag(tags)  # `resolved` is a PROBE override, never used in CI
    if not latest:
        return 2, ["REFUSED: no root tag ^v<N>.<N>.<N>$ among %d tag(s) of %s" % (len(tags), UPSTREAM_REPO)]
    raw, err = fetcher(latest)
    if err:
        return 2, ["REFUSED: " + err]
    # Validated by the same code as the pinned arm, with the file's OWN digest as the expectation,
    # so a corrupted fetch is a refusal and never a spurious drift.
    try:
        own = json.loads(raw)["tablesDigest"]
    except Exception as e:  # noqa: BLE001
        return 2, ["REFUSED: latest root tag %s: file unreadable or lacks tablesDigest: %s" % (latest, e)]
    up, err = upstream_set(raw, own)
    if err:
        return 2, ["REFUSED: latest root tag %s: %s" % (latest, err)]
    # What roll-snapshot.py depends on is `deliberate` ONLY. tablesDigest also covers `terminal`,
    # which this repo vendors nothing from, so a moved digest alone is NOT a table we depend on
    # changing (v1.134.0 -> v1.135.0 moved it with `deliberate` byte-identical). Alarming on it would
    # cry wolf on most plumbing releases and get the job muted.
    if up != mine:
        return 1, ["DRIFT: plumbing %s changed `deliberate`. roll-snapshot.py has %s; plumbing %s has %s. "
                   "ONLY in roll-snapshot.py: %s; ONLY in plumbing: %s. Re-review, edit DELIBERATE_READY, "
                   "then move PLUMBING_TAG and PLUMBING_DIGEST."
                   % (latest, sorted(mine), latest, sorted(up), sorted(mine - up), sorted(up - mine))]
    if own != pinned_digest:
        # exit 0 + ::warning::, deliberately. The copy still equals the newest release's `deliberate`,
        # and the pinned arm still asserts it against the pinned bytes, so nothing is unprotected. A red
        # job here would fire on most releases and be muted. The warning annotation keeps it visible
        # and worded unlike DRIFT.
        return 0, ["::warning::check-deliberate-ready[drift]: plumbing %s moved tablesDigest (`terminal` "
                   "changed); `deliberate` is UNCHANGED and equals DELIBERATE_READY. UPSTREAM %s has %s; "
                   "THIS REPO'S PIN (%s) has %s. Bump PLUMBING_TAG and PLUMBING_DIGEST; no table review "
                   "needed." % (latest, latest, own, pinned_tag, pinned_digest)]
    return 0, ["OK: newest root tag %s (of %d tag(s) listed) carries tablesDigest %s == the pin"
               % (latest, len(tags), own)]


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
    def dcase(label, tags, files, want, text=None, pin=d):
        def lister():
            return (None, "boom") if tags is None else (tags, None)

        def fetcher(t):
            return (files[t], None) if t in files else (None, "could not fetch @ %s -- 404" % t)
        code, lines = drift(src, pin, "vOld", lister, fetcher)
        ok = code == want and (text is None or any(text in l for l in lines))
        cases.append((label, ok, code, lines))
    doc2 = json.loads(raw)
    doc2["deliberate"].append({"reason": "New", "status": "Unknown"})
    doc2["tablesDigest"] = compact_digest(doc2["terminal"], doc2["deliberate"])
    raw2 = json.dumps(doc2)
    dcase("drift: unchanged newest root tag is OK", ["v1.0.0", "v1.2.0"], {"v1.2.0": raw}, 0, "v1.2.0")
    dcase("drift: newest tag CHANGED deliberate -> DRIFT exit 1", ["v1.0.0", "v1.2.0"], {"v1.2.0": raw2}, 1,
          "changed `deliberate`")
    doc3 = json.loads(raw)
    doc3["terminal"].append({"reason": "C", "needsFalse": False})
    doc3["tablesDigest"] = compact_digest(doc3["terminal"], doc3["deliberate"])
    dcase("drift: only `terminal` changed -> exit 0 with a WARNING, worded unlike DRIFT", ["v1.2.0"],
          {"v1.2.0": json.dumps(doc3)}, 0, "::warning::")
    dcase("drift: terminal-only change must NOT say DRIFT", ["v1.2.0"], {"v1.2.0": json.dumps(doc3)}, 0, "`deliberate` is UNCHANGED")
    dcase("drift: helm4/v0.4.3 is FILTERED (not refused, not drift) and the real root tag resolves",
          ["v1.2.0", "helm4/v0.4.3"], {"v1.2.0": raw}, 0, "newest root tag v1.2.0")
    dcase("drift: helm4/v0.4.3 alone is a refusal naming no root tag", ["helm4/v0.4.3"], {}, 2, "no root tag")
    dcase("drift: numeric order (v1.10.0 beats v1.9.0)", ["v1.9.0", "v1.10.0"], {"v1.9.0": raw, "v1.10.0": raw2}, 1, "plumbing v1.10.0 changed")
    dcase("drift: nested helm4/v0.x tags ignored", ["v1.2.0", "helm4/v0.9.0"], {"v1.2.0": raw}, 0, "v1.2.0")
    dcase("drift: pre-release tags ignored", ["v1.2.0", "v1.3.0-rc1"], {"v1.2.0": raw}, 0, "v1.2.0")
    dcase("drift: listing failure is a REFUSAL, not drift", None, {}, 2, "boom")
    dcase("drift: empty listing is a refusal", [], {}, 2)
    dcase("drift: only nested tags is a refusal", ["helm4/v0.9.0"], {}, 2)
    dcase("drift: newest tag lacking the file is a refusal", ["v1.2.0", "v1.3.0"], {"v1.2.0": raw}, 2)
    dcase("drift: corrupted newest file is a refusal not drift", ["v1.2.0"], {"v1.2.0": raw.replace("ReconcilePaused", "ReconcilePausex", 1)}, 2, "DIGEST MISMATCH")
    dcase("drift: truncated newest file is a refusal", ["v1.2.0"], {"v1.2.0": raw[:50]}, 2)
    fails = 0
    for label, ok, code, lines in cases:
        print("  %s %s (exit %d)" % ("ok  " if ok else "FAIL", label, code))
        fails += not ok
    print("check-deliberate-ready self-test: %d case(s), %d failure(s)" % (len(cases), fails))
    return 1 if fails else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-deliberate-ready.py", allow_abbrev=False,
                                 description='deliberate-ready gate. With no arguments, checks the pinned plumbing tag against the snapshot.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--drift", action="store_true", help="drift mode: compare the snapshot against a digest (network unless --resolve-tag)")
    ap.add_argument("--digest", metavar="DIGEST", help="digest to compare against (a probe; required with --tag)")
    ap.add_argument("--resolve-tag", metavar="DIGEST", help="with --drift: use this as the resolved tag digest instead of fetching")
    ap.add_argument("--tag", metavar="TAG", help="probe another tag (requires --digest)")
    a = ap.parse_args(argv)
    # A flag that the chosen mode would never read must not be accepted and discarded.
    if a.resolve_tag is not None and not a.drift:
        ap.error("--resolve-tag only applies with --drift")
    if a.digest is not None and not (a.drift or a.tag is not None):
        ap.error("--digest only applies with --tag or --drift")
    return a


def main(argv):
    args = _parse_args(argv)
    if args.self_test:
        return self_test()
    tag, digest = PLUMBING_TAG, PLUMBING_DIGEST
    if args.drift:
        if args.digest is not None:  # a probe: compare against another digest (proves the alarm fires)
            digest = args.digest
        res = args.resolve_tag
        try:
            dsrc = open(ROLL_SNAPSHOT, encoding="utf-8").read()
        except OSError as e:
            print("::error::check-deliberate-ready[drift]: REFUSED: cannot read %s: %s" % (ROLL_SNAPSHOT, e))
            return 2
        code, lines = drift(dsrc, digest, tag, resolved=res)
        for l in lines:
            print(("::error::check-deliberate-ready[drift]: " + l) if code else l)
        return code
    if args.tag is not None:
        tag = args.tag
        if args.digest is None:
            print("::error::check-deliberate-ready: --tag requires --digest (a probe at another tag "
                  "must name the digest it expects)")
            return 2
        digest = args.digest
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
