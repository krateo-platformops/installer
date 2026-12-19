#!/usr/bin/env python3
"""CI guard: a FEATURE FLAG MUST BE SYMMETRIC -- turning it OFF has to undo what turning it ON wrote.

THE DEFECT THIS CLOSES. chart/templates/compositions.yaml writes a leaf onto a component's spec with
inst.forcePath when a feature is on, and the comment on the off side said "Off => never written".
Never-written is NOT removed: the component CRs reach the cluster through a 3-way JSON merge patch,
where an omitted key is deleted only if the previous release manifest carried it. So a leaf written
while the feature was on can outlive the feature indefinitely. Measured on krateo-057: the
IncidentAgent still carried repoSearch.graph.enabled=true with features.repoGraph false and the
server side correctly absent, and nothing expressible in values could clear it.

THE RULE. Every inst.forcePath that sits under a FEATURE GUARD must instead be an inst.forceOrClear,
whose OFF arm writes an EXPLICIT null (RFC 7386: the only thing that deletes unconditionally). A
feature-guarded forcePath with no OFF arm is a one-way flag, and this script refuses it.

WHAT COUNTS AS A FEATURE GUARD. An enclosing `if` / `else if` / `with` / `range` whose condition
mentions `inst.featureEnabled ... "<name>"`, `.Values.features.<name>`, or a VARIABLE that was
itself assigned from one of those (`$tlsOn := eq (include "inst.featureEnabled" ...) "true"`). The
`else` branch of such an `if` counts too: a forcePath there is feature-dependent as well.

THE ONE EXEMPTION, DERIVED FROM THE PINS AND NOT TYPED HERE. A forcePath inside `eq $c.name "<comp>"`
whose only feature guard is the component's OWN pin `feature` (and the pin has no `alsoFeatures`) is
component-scoped: when that feature goes off the component is withdrawn, so there is no surviving CR
to hold a stranded leaf. Writing a null there would only act on a component that is still DRAINING,
which for trust-manager would widen its RBAC to a ClusterRole -- worse than the defect. The exemption
is recomputed from chart/files/component-pins.yaml on every run, so a pin that gains `alsoFeatures`
loses it automatically.

WHAT IT DOES NOT SEE, stated so a green tick is not over-read:
  * guards that reach the forcePath through a variable it cannot trace to a feature (e.g. `$voice`
    from exposure.voice, `$isLB` from exposure.type). Those are listed under "non-feature guards"
    in the output so they are visible, not silently accepted. They are the same defect class for
    exposure.* switches and are NOT covered by this rule.
  * whether the OFF arm is REACHABLE. That is the unit tests' job
    (chart/tests/feature_flags_symmetric_test.yaml asserts exists + equal-null for each site).
  * inst.fillPath / inst.agreePath: fill-if-absent writes defer to an operator's value on purpose,
    so nulling them would be wrong rather than symmetric.

`--self-test` plants every fault shape and a clean case in memory and FAILS if the detector gets any
of them wrong. CI runs it FIRST: a scan that passes because the detector stopped detecting would
print the same OK as a clean repo.

Exit status: 0 clean, 1 violations or a wrong self-test, 2 the scan saw too little to mean anything.
"""
import glob
import pathlib
import re
import sys

import yaml

TEMPLATES = "chart/templates"
PINS = "chart/files/component-pins.yaml"
# Floors, set one BELOW today's counts (forcePath/forceOrClear sites in compositions.yaml on
# 2026-12-02: 31 and 8). A scan that finds almost nothing must FAIL, not print OK.
MIN_SITES = 25
MIN_CLEAR_SITES = 6

FEATURE_RES = [
    re.compile(r'featureEnabled"?\s+\(list\s+\$\w+\s+"(\w+)"\)'),
    re.compile(r'\.Values\.features\.(\w+)'),
    re.compile(r'\bindex\s+\$?\w*\.?Values\.features\s+"(\w+)"'),
]
NAME_RE = re.compile(r'eq\s+\$c\.name\s+"([^"]+)"')
VAR_ASSIGN_RE = re.compile(r'^(\$\w+)\s*:?=\s*(.*)$', re.S)
VAR_USE_RE = re.compile(r'\$\w+')
EXEMPT_DEFINES = ("inst.forcePath", "inst.forceOrClear")

# KNOWN ONE-WAY LEAVES, left alone ON PURPOSE and listed here so they are VISIBLE rather than silently
# accepted. Keyed by a string that appears in the call. An entry that no longer matches a site fails
# the scan ("stale"), so this list can only shrink, never rot.
#   The frontend voice URLs sit under features.agentGateway only because the voice block was written
#   inside that conditional; the switch that really drives them is exposure.voice, which is not a
#   feature. krateo-057 carries BOTH URLs on the live frontend CR with exposure.voice UNSET, so a null
#   arm would DELETE them on the next reconcile and silently turn dictation off there. Whether voice
#   should be cleared when the gateway goes off is a decision for the cluster owner, not a side effect
#   of this change.
KNOWN_ONE_WAY = {
    '"AUTOPILOT_VOICE_TRANSCRIBE_URL"': "exposure.voice leaf under features.agentGateway; 057 holds it "
                                        "with voice unset, a null would turn dictation off there",
    '"AUTOPILOT_VOICE_TTS_URL"': "exposure.voice leaf under features.agentGateway; 057 holds it with "
                                 "voice unset, a null would turn speak-back off there",
}


def lex(text):
    """Yield (lineno, action_text) for every non-comment Go-template action. Comments are skipped
    whole, because they discuss `inst.forcePath` and `if` in prose and must never count as code."""
    i, n = 0, len(text)
    while True:
        j = text.find("{{", i)
        if j < 0:
            return
        k = j + 2
        if text.startswith("-", k) and k + 1 < n and text[k + 1] in " \t\r\n":
            k += 1
        body_start = k
        stripped = text[body_start:].lstrip()
        if stripped.startswith("/*"):
            e = text.find("*/", body_start)
            if e < 0:
                return
            e2 = text.find("}}", e)
            if e2 < 0:
                return
            i = e2 + 2
            continue
        # find the closing }} outside "..." and `...` literals
        q = None
        m = body_start
        while m < n:
            ch = text[m]
            if q:
                if ch == "\\" and q == '"':
                    m += 2
                    continue
                if ch == q:
                    q = None
            elif ch in "\"`":
                q = ch
            elif text.startswith("}}", m):
                break
            m += 1
        action = text[body_start:m].strip()
        if action.endswith("-"):
            action = action[:-1].rstrip()
        yield text.count("\n", 0, j) + 1, action
        i = m + 2


def features_in(cond, tainted):
    found = set()
    for rx in FEATURE_RES:
        found.update(rx.findall(cond))
    for v in VAR_USE_RE.findall(cond):
        found.update(tainted.get(v, ()))
    return found


def scan(text, pins, label="<text>", known=None):
    """Return (problems, sites, exempt, other_guarded). Each is a list; sites counts calls.
    `known` maps a call substring to the reason that site is deliberately left one-way; matched
    keys are recorded in other_guarded as ("known", where, key, reason)."""
    known = KNOWN_ONE_WAY if known is None else known
    problems, sites, exempt, other = [], [], [], []
    tainted = {}
    stack = []  # frames: dict(kind, conds[list of str], define)
    for lineno, act in lex(text):
        head = act.split(None, 1)[0] if act else ""
        rest = act[len(head):].strip()
        if head in ("if", "range", "with", "block"):
            stack.append({"kind": head, "conds": [rest], "define": None})
            continue
        if head == "define":
            m = re.match(r'"([^"]+)"', rest)
            stack.append({"kind": "define", "conds": [], "define": m.group(1) if m else ""})
            continue
        if head == "else":
            if stack:
                # `else if X` / `else with X` adds a condition; plain `else` keeps the existing ones
                # (the negated branch is feature-dependent on the same guard).
                m = re.match(r'(?:if|with)\s+(.*)$', rest, re.S)
                if m:
                    stack[-1]["conds"].append(m.group(1))
            continue
        if head == "end":
            if stack:
                stack.pop()
            continue
        # variable assignment: track feature taint
        am = VAR_ASSIGN_RE.match(act)
        if am and not act.startswith("$_"):
            fs = features_in(am.group(2), tainted)
            if fs:
                tainted[am.group(1)] = fs
            elif am.group(1) in tainted and ":=" in act:
                tainted.pop(am.group(1), None)
        is_force = 'include "inst.forcePath"' in act or 'template "inst.forcePath"' in act
        is_clear = 'include "inst.forceOrClear"' in act or 'template "inst.forceOrClear"' in act
        if not (is_force or is_clear):
            continue
        if any(f["define"] in EXEMPT_DEFINES for f in stack):
            continue
        guards, names = set(), set()
        for f in stack:
            for c in f["conds"]:
                guards |= features_in(c, tainted)
                names.update(NAME_RE.findall(c))
        sites.append((lineno, "clear" if is_clear else "force"))
        where = "%s:%d" % (label, lineno)
        if is_clear:
            m = re.search(r'"on"\s+(\S+)', act)
            if not m:
                problems.append("%s inst.forceOrClear has no \"on\" argument, so it can never take its "
                                "OFF arm. Pass the feature condition as \"on\"." % where)
            elif m.group(1).rstrip(")") in ("true", "false", "nil"):
                problems.append("%s inst.forceOrClear has the literal \"on\" %s, so one arm is dead and "
                                "the flag is one-way again. Pass the feature condition." %
                                (where, m.group(1).rstrip(")")))
            continue
        if not guards:
            continue
        # component-scoped exemption, computed from the pins
        scoped = False
        for nm in names:
            p = pins.get(nm)
            if p and not p.get("alsoFeatures") and guards == {p.get("feature")}:
                scoped = True
        if scoped:
            exempt.append((where, sorted(guards), sorted(names)))
            continue
        hit = [k for k in known if k in act]
        if hit:
            other.append(("known", where, hit[0], known[hit[0]]))
            continue
        problems.append(
            "%s bare inst.forcePath under feature guard %s. Turning the feature OFF would only STOP "
            "writing this leaf, and a merge patch PRESERVES an omitted key, so the value written "
            "while it was on would outlive the feature. Replace it with inst.forceOrClear and pass "
            "the feature condition as \"on\" (OFF then writes an explicit null). If the component is "
            "withdrawn together with this feature, name it with `eq $c.name \"<comp>\"` so the "
            "exemption can be derived from its pin." % (where, sorted(guards)))
    return problems, sites, exempt, other


def load_pins(path=PINS):
    d = yaml.safe_load(open(path))
    cs = d["components"] if isinstance(d, dict) and "components" in d else d
    return {c["name"]: c for c in cs if isinstance(c, dict) and "name" in c}


SELF_PINS = {
    "own": {"name": "own", "feature": "fx"},
    "shared": {"name": "shared", "feature": "fx", "alsoFeatures": ["fy"]},
}
FP = '{{- include "inst.forcePath" (dict "target" $spec "path" (list "a") "value" true) }}'
FC = '{{- include "inst.forceOrClear" (dict "target" $spec "path" (list "a") "value" true "on" %s) }}'


def self_test():
    cases = [
        ("bare forcePath under featureEnabled", True,
         '{{- if eq (include "inst.featureEnabled" (list $top "fx")) "true" }}' + FP + "{{- end }}"),
        ("bare forcePath under .Values.features.X", True,
         "{{- if $top.Values.features.fx }}" + FP + "{{- end }}"),
        ("bare forcePath under a TAINTED variable", True,
         '{{- $on := eq (include "inst.featureEnabled" (list $top "fx")) "true" }}'
         "{{- if $on }}" + FP + "{{- end }}"),
        ("bare forcePath in the ELSE of a feature if", True,
         "{{- if $top.Values.features.fx }}{{- else }}" + FP + "{{- end }}"),
        ("bare forcePath nested two deep under a feature", True,
         "{{- if $top.Values.features.fx }}{{- range $c := $x }}{{- if $c.n }}" + FP +
         "{{- end }}{{- end }}{{- end }}"),
        ("forceOrClear with the literal on true", True, FC % "true"),
        ("forceOrClear with no on argument", True,
         '{{- include "inst.forceOrClear" (dict "target" $spec "path" (list "a") "value" true) }}'),
        ("component-scoped to a pin whose ALSO features exist", True,
         '{{- if $top.Values.features.fx }}{{- if eq $c.name "shared" }}' + FP + "{{- end }}{{- end }}"),
        ("forceOrClear with a feature condition", False, FC % "$top.Values.features.fx"),
        ("unguarded forcePath", False, FP),
        ("forcePath under a NON-feature guard only", False, "{{- if $isLB }}" + FP + "{{- end }}"),
        ("component-scoped to its OWN feature (exempt)", False,
         '{{- if $top.Values.features.fx }}{{- if eq $c.name "own" }}' + FP + "{{- end }}{{- end }}"),
        ("forcePath on a KNOWN one-way leaf is reported, not flagged", False,
         '{{- if $top.Values.features.fx }}{{- include "inst.forcePath" (dict "target" $spec "path" '
         '(list "KNOWNLEAF") "value" 1) }}{{- end }}'),
        ("forcePath mentioned only inside a comment", False,
         "{{- /* inst.forcePath under {{ if features.fx }} is discussed here */ -}}"),
    ]
    wrong = 0
    for label, should_flag, text in cases:
        problems, sites, exempt, _ = scan(text, SELF_PINS, "<planted>", known={'"KNOWNLEAF"': "planted"})
        flagged = bool(problems)
        ok = flagged == should_flag
        print("  %-52s %s%s" % (label, "FLAGGED" if flagged else "passed",
                                "" if ok else "   <- WRONG, expected %s" %
                                ("FLAGGED" if should_flag else "passed")))
        if not ok:
            wrong += 1
    if wrong:
        print("::error::check-feature-symmetry --self-test: %d case(s) behaved wrongly. The detector "
              "is not trustworthy, so a clean scan means nothing." % wrong)
        return 1
    print("check-feature-symmetry --self-test: OK -- the detector flags every one-way shape and "
          "passes the symmetric and exempt ones.")
    return 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-feature-symmetry.py", allow_abbrev=False,
                                 description="feature-symmetry gate. With no arguments, scans the chart's templates.")
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--templates", metavar="DIR", help="scan DIR instead of the chart templates")
    return ap.parse_args(argv)


def main(argv):
    args = _parse_args(argv)
    if args.self_test:
        return self_test()
    tdir = TEMPLATES
    if args.templates is not None:
        tdir = args.templates
    files = sorted(glob.glob(tdir + "/*.yaml") + glob.glob(tdir + "/*.tpl"))
    if not files or not pathlib.Path(PINS).is_file():
        print("::error::check-feature-symmetry: no templates under %s or no %s -- run from the repo "
              "root. FAILING CLOSED: a scan that sees nothing prints the same OK as a clean repo."
              % (tdir, PINS))
        return 2
    pins = load_pins()
    problems, sites, exempt, known_hit = [], [], [], []
    for f in files:
        p, s, e, o = scan(pathlib.Path(f).read_text(), pins, f)
        problems += p
        sites += s
        exempt += e
        known_hit += o
    clear = sum(1 for _, k in sites if k == "clear")
    print("check-feature-symmetry: %d forcePath/forceOrClear site(s) in %d file(s); %d symmetric "
          "(inst.forceOrClear); %d exempt as component-scoped" %
          (len(sites), len(files), clear, len(exempt)))
    for where, g, names in exempt:
        print("  exempt  %s  guard=%s  component=%s  (withdrawn together with its own feature)" %
              (where, ",".join(g), ",".join(names)))
    for _, where, key, why in known_hit:
        print("  KNOWN ONE-WAY (not fixed, on purpose)  %s  %s  -- %s" % (where, key, why))
    stale = [k for k in KNOWN_ONE_WAY if not any(h[2] == k for h in known_hit)]
    for k in stale:
        problems.append("KNOWN_ONE_WAY entry %s matches no site any more. Delete it from "
                        "check-feature-symmetry.py: the list may only shrink." % k)
    for p in problems:
        print("::error::" + p)
    if len(sites) < MIN_SITES or clear < MIN_CLEAR_SITES:
        print("::error::check-feature-symmetry saw %d site(s) / %d symmetric, expected at least %d / "
              "%d. Either the lexer broke or sites were deleted -- FAILING CLOSED."
              % (len(sites), clear, MIN_SITES, MIN_CLEAR_SITES))
        return 2
    if problems:
        print("check-feature-symmetry: %d one-way feature flag(s)." % len(problems))
        return 1
    print("check-feature-symmetry: OK -- every feature-guarded write has an explicit-null OFF arm.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
