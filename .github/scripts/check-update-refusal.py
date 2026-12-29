#!/usr/bin/env python3
"""Run chart/files/update-refusal.sh, the text the post-upgrade Job writes when the API server refuses its write.

It also holds how the note is written: through the version the definition reports, never without a version.

The server's messages can quote the refused value, so the note must take field paths and the kind of refusal only.
QUOTED_VALUE below is a placeholder; it is in the messages fed in and must be in nothing that comes out. Exit 1 on any failure.
"""
import os
import re
import subprocess
import sys
import tempfile

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "chart", "files", "update-refusal.sh")
QUOTED_VALUE = "purple-giraffe-lantern"
HEAD = "the API server refused the change: "
TAIL = "; correct the values, then upgrade again"
LOG = "see the log of Job installer-self-instance in krateo-system"

# (name, stderr of kubectl, expected reason; None = not a refusal, to be tried again)
CASES = [
    ("several errors, one quoting the value", 'The Installer "installer" is invalid: \n'
     f'* spec.exposure.type: Invalid value: "{QUOTED_VALUE}": spec.exposure.type in body must be one of\n'
     f'* spec.exposure.type: Unsupported value: "{QUOTED_VALUE}": supported values: "NodePort"\n'
     "* <nil>: Invalid value: null: some validation rules were not checked\n",
     "spec.exposure.type: invalid value; spec.exposure.type: unsupported value"),
    ("one error on one line", f'The Installer "installer" is invalid: spec.componentValues.authn.replicas: Invalid value: "{QUOTED_VALUE}": must be integer\n',
     "spec.componentValues.authn.replicas: invalid value"),
    ("unknown field", 'Error from server (BadRequest): strict decoding error: unknown field "spec.componentValues.x"\n',
     "spec.componentValues.x: unknown field"),
    ("a value that looks like an error line", f'The Installer "installer" is invalid: spec.a: Invalid value: "\\nspec.{QUOTED_VALUE}: Required value": bad\n',
     "spec.a: invalid value"),
    ("webhook denial quoting the value", f'Error from server: admission webhook "x.example.test" denied the request: the name {QUOTED_VALUE} is taken\n', LOG),
    ("forbidden", 'Error from server (Forbidden): installers.composition.krateo.io "installer" is forbidden: User cannot patch\n', LOG),
    ("conflict", 'Error from server (Conflict): Operation cannot be fulfilled on installers "installer": the object has been modified\n', None),
    ("no connection", "The connection to the server 10.0.0.1:443 was refused - did you specify the right host or port?\n", None),
    ("version not served yet, 404", "Error from server (NotFound): the server could not find the requested resource\n", None),
    ("version not served yet, no matches", 'error: resource mapping not found: no matches for kind "Installer" in version "composition.krateo.io/v0-0-1"\n', None),
    ("webhook unreachable", 'Error from server (InternalError): Internal error occurred: failed calling webhook "x": context deadline exceeded\n', None),
    ("retried error quoting a value", f'Error from server (InternalError): cannot store "{QUOTED_VALUE}" now\n', None),
    ("server timeout", "Error from server (Timeout): the server was unable to return a response in the time allotted\n", None),
]


SERVED = "composition.krateo.io/v0-3-2"


def run(stderr, fails=None, prelude="", reported=SERVED, served="v0-3-2", call="write refused\n"):
    """Drive write() with a command that fails with `stderr` (every time, or `fails` times and then succeeds);
    kubectl is a stub: the definition reports `reported`, the CRD serves `served` ("unreadable": the read fails), and
    annotate records the resource it is called with and the note. Returns exit code, stdout, note, stderr."""
    with tempfile.TemporaryDirectory() as d:
        msg, note = os.path.join(d, "msg"), os.path.join(d, "note")
        with open(msg, "w") as f:
            f.write(stderr)
        script = ('set -e\nNS=krateo-system NOTE=krateo.io/update-unfinished VER=9.9.9\n'
                  'say() { echo "installer $VER: $*"; }\n'
                  'kubectl() { case "$1 $2" in\n'
                  '  "get compositiondefinitions.core.krateo.io") [ "$REPORTED" != unreadable ] || return 1; printf %s "$REPORTED" ;;\n'
                  '  "get crd") [ "$SERVES" != unreadable ] || return 1; printf "%s\\n" v0-3-11 $SERVES ;;\n'
                  '  annotate*) for a; do last=$a; done; printf %s "$last" > "$NOTEFILE"; printf %s "$2" > "$NOTEFILE.resource" ;;\n'
                  '  *) echo "unexpected: kubectl $*" >&2; return 1 ;;\n'
                  'esac; }\n'
                  '. "$LIB"\n'
                  + prelude +
                  # `calls`, not `n`: shell variables are global and write() counts its attempts in n
                  'calls=0\n'
                  'refused() { calls=$((calls + 1)); if [ -n "$FAILS" ] && [ $calls -gt "$FAILS" ]; then return 0; fi; cat "$MSG" >&2; return 1; }\n'
                  + call)
        p = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                           env=dict(os.environ, LIB=os.path.abspath(LIB), MSG=msg, NOTEFILE=note, REPORTED=reported, SERVES=served, TRIES="3", PAUSE="0",
                                    FAILS="" if fails is None else str(fails)))
        written = open(note).read() if os.path.exists(note) else ""
        if written and open(note + ".resource").read() != "installers.%s.composition.krateo.io" % served:
            written = "WRITTEN THROUGH ANOTHER RESOURCE: " + open(note + ".resource").read()
        return p.returncode, p.stdout, written, p.stderr


# Messages that name no field, so they are printed, blanked. Each carries the placeholder in another shape.
BLANKED = [
    ("quoted", f'The request is invalid: the value "{QUOTED_VALUE}" is not allowed\n'),
    ("single quotes and backticks", f"Error from server (BadRequest): bad '{QUOTED_VALUE}' and `{QUOTED_VALUE}`\n"),
    ("unquoted after Invalid value:, with a colon in it", f'The request is invalid: patch: Invalid value: purple:giraffe-lantern: no\n'),
    ("inside a map", f'Error from server (BadRequest): cannot decode map[entry:{QUOTED_VALUE} other:{{a: {QUOTED_VALUE}}}] here\n'),
    ("inside a body over two lines", f'Error from server (BadRequest): error when patching:\n{{"spec":{{"p":\n"{QUOTED_VALUE}"}}}}\nto: here\n'),
    ("a quoted string over two lines", f'Error from server (BadRequest): bad "first\n{QUOTED_VALUE}" end\n'),
    ("with an escaped quote", f'Error from server (BadRequest): bad "a\\"{QUOTED_VALUE}" end\n'),
    ("a quote that never closes", f'Error from server (BadRequest): cut off "{QUOTED_VALUE}\n'),
    ("a bracket that never closes", f'Error from server (BadRequest): cut off [{QUOTED_VALUE}\n'),
    ("a webhook's free text", f'Error from server: admission webhook "x.example.test" denied the request: the name {QUOTED_VALUE} is taken\n'),
]


def blanking():
    bad = 0
    parts = (QUOTED_VALUE, "purple", "giraffe", "lantern")
    for name, stderr in BLANKED:
        rc, out, note, err = run(stderr)
        lines = out.strip().splitlines()
        ok = (rc == 42 and not err and not any(x in out + note for x in parts)
              and len(lines) == 2 and lines[0].startswith("installer 9.9.9: server: ") and "<removed>" in lines[0]
              and len(lines[0].split(": ", 3)[-1]) <= 300 and lines[-1].endswith(HEAD + LOG + TAIL))
        # CONTROL: the same case with the blanking switched off must show the value, or this proves nothing
        _, raw, _, _ = run(stderr, prelude='blank() { cat "$1"; }\n')
        control = any(x in raw for x in parts)
        bad += not (ok and control)
        print("%s blanked: %s%s" % ("ok  " if ok and control else "FAIL", name,
                                    "" if ok and control else " control=%s out=%r err=%r" % (control, out, err)))
    return bad


VERBS = {"annotate", "label", "patch", "edit", "replace", "delete", "scale"}
VALUE_FLAGS = {"-n", "--namespace", "--context", "--type", "-p", "--patch", "--patch-file", "-o", "-f", "-l", "--timeout", "--request-timeout"}


def unversioned_writes(text):
    """kubectl writes whose resource is a composition named without its version: `installers.composition.krateo.io` or plain
    `installer`. Reading that way is harmless. Not seen: a name held in a variable, other plurals
    without their group, a flag outside VALUE_FLAGS that takes a value."""
    out = []
    for m in re.finditer(r"kubectl\b([^\n|;&`]*)", re.sub(r"\\\n\s*", " ", text)):
        words, verb, skip = m.group(1).split(), None, False
        for w in words:
            if skip:
                skip = False
            elif w.startswith("-"):
                skip = w in VALUE_FLAGS
            elif verb is None:
                if w not in VERBS:
                    break
                verb = w
            else:
                if re.fullmatch(r"[a-z0-9-]+\.composition\.krateo\.io|installers?", w.strip("\"'").split("/")[0]):
                    out.append("kubectl" + m.group(1).rstrip())
                break
    return out


def versions():
    bad = 0
    refusal = CASES[0][1]
    for name, kw, written in [
            ("the reported version is served: written through it", {}, True),
            ("the reported version is not served: no note", {"served": "v0-3-1"}, False),
            ("no version reported yet: no note", {"reported": ""}, False),
            ("another group reported: no note", {"reported": "example.test/v0-3-2"}, False),
            ("the caller names the version, the report lags: written through the caller's",
             {"reported": "composition.krateo.io/v0-3-1", "prelude": "NOTE_VERSION=v0-3-2\n"}, True),
            ("the definition cannot be read: no note", {"reported": "unreadable"}, False)]:
        rc, out, note, _ = run(refusal, **kw)
        ok = rc == 42 and bool(note) == written and "ANOTHER" not in note and out.strip().endswith(TAIL)
        bad += not ok
        print("%s note: %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else " rc=%s note=%r out=%r" % (rc, note, out)))
    # step 1 of the Job calls note() by itself under `set -e`: not readable ends the pod (the Job tries again), absent does not
    for name, kw, want in [
            ("written", {}, (0, True)),
            ("not served: goes on without a note", {"served": "v0-3-1"}, (0, False)),
            ("the definition cannot be read: tried again", {"reported": "unreadable"}, (1, False)),
            ("the CRD cannot be read: tried again, not taken for 'not served'", {"served": "unreadable"}, (1, False))]:
        rc, out, note, _ = run("", call='note "$NOTE=x"\necho went on\n', **kw)
        ok = (rc, bool(note)) == want and "ANOTHER" not in note and ("went on" in out) == (rc == 0)
        bad += not ok
        print("%s note in step 1: %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else " rc=%s note=%r out=%r" % (rc, note, out)))
    root = os.path.join(os.path.dirname(os.path.abspath(LIB)), "..", "..")
    found, seen = [], 0
    for top in ("chart/files", "chart/templates", "docs", "examples"):
        for d, _, files in os.walk(os.path.join(root, top)):
            for f in files:
                with open(os.path.join(d, f), encoding="utf-8", errors="replace") as h:
                    text = h.read()
                seen += "composition.krateo.io" in text
                found += ["%s: %s" % (f, x) for x in unversioned_writes(text)]
    # CONTROL: the pattern must find a write without a version in each spelling, and none that names a version
    control = (all(unversioned_writes(x) for x in (
                   "kubectl annotate installers.composition.krateo.io installer", "kubectl patch installer installer -n x",
                   "kubectl -n x patch --type merge installers/installer",
                   "kubectl annotate \\\n  installers.composition.krateo.io installer", 'kubectl label "installers.composition.krateo.io" installer'))
               and not any(unversioned_writes(x) for x in (
                   'kubectl annotate "installers.$v.composition.krateo.io" installer', "kubectl get installer installer -o json",
                   "kubectl delete compositiondefinitions.core.krateo.io installer",
                   "kubectl patch installers.v0-3-2.composition.krateo.io installer", "kubectl delete job installer-self-instance")))
    ok = not found and control and seen >= 3
    bad += not ok
    print("%s no write to a composition without a version in chart, docs and examples (%d files name the group)%s"
          % ("ok  " if ok else "FAIL", seen, "" if ok else " control=%s found=%s" % (control, found)))
    return bad


def main():
    bad = 0
    assert any(QUOTED_VALUE in c[1] for c in CASES), "no case feeds the value in: the check would prove nothing"
    for name, stderr, want in CASES:
        rc, out, note, err = run(stderr)
        if want is None:
            # tried again in the same pod, three times here, then handed to the Job's own retry
            ok = (rc == 1 and not note and out.count("trying again") == 2 and out.count("9.9.9: server: ") == 3
                  and QUOTED_VALUE not in out + err)
        else:
            text = HEAD + want + TAIL
            lines = out.strip().splitlines()
            ok = (rc == 42 and note == "krateo.io/update-unfinished=9.9.9: " + text
                  and bool(lines) and lines[-1] == "installer 9.9.9: " + text and QUOTED_VALUE not in out + note
                  # a named field: the server's message is dropped; in doubt: it is shown, blanked
                  and not err and (out.count("9.9.9: server: ") == (1 if want == LOG else 0)))
        bad += not ok
        print("%s %s%s" % ("ok  " if ok else "FAIL", name,
                           "" if ok else " rc=%s note=%r out=%r err=%r" % (rc, note, out, err)))
    long = "".join('* spec.%s.f%d: Required value\n' % ("x" * 60 + ".y" * 1 + "." + "z" * 60, i) for i in range(5))
    rc, out, note, _ = run('The Installer "installer" is invalid: \n' + long)
    reason = note.split("refused the change: ")[-1].split("; correct")[0]
    ok = rc == 42 and 0 < len(reason) <= 200
    bad += not ok
    print("%s a long reason is cut at 200 characters (%d)" % ("ok  " if ok else "FAIL", len(reason)))
    unserved = ("Error from server (ServiceUnavailable): Resource kind composition.krateo.io/v0-0-1, Kind=Installer not "
                "found. There can be a delay between when CustomResourceDefinitions are created and when they are available.\n")
    rc, out, note, _ = run(unserved, fails=2)
    ok = rc == 0 and not note and out.count("trying again") == 2
    bad += not ok
    print("%s a version just created and not available yet: tried again, then written" % ("ok  " if ok else "FAIL"))
    bad += blanking()
    bad += versions()
    print("check-update-refusal: %s" % ("OK -- %d cases" % (len(CASES) + 13 + len(BLANKED)) if not bad else "%d FAILURE(S)" % bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
