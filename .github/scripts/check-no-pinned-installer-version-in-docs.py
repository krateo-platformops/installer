#!/usr/bin/env python3
"""CI guard: no doc or example may pin a CONCRETE version of the installer chart.

THE DEFECT. Nine places told the reader `helm install ... --version 0.3.20` (and 0.3.11, 0.3.12)
while the released chart was 0.3.806. A literal version in prose is a copy that nothing updates: the
reader who pastes it gets a WORKING install of an ancient chart, with no error to say so. A peer
following a kind runbook nearly did exactly that.

WHAT THIS ASSERTS. In README.md, docs/ and examples/ (text files), no logical shell command -- lines
joined across trailing backslashes -- that names the INSTALLER chart carries `--version <digits>`
(or `--version=<digits>`, `--version v<digits>`). A placeholder (`<CHART_VERSION>`, `<new-version>`)
is fine: pasted as-is it fails loudly, which is the point.

"NAMES THE INSTALLER CHART" means either `.../charts/installer` (not `installer-crd` etc.; the
name must END there) or a `helm install|upgrade|show|pull|template [-flags] installer` with the
release/chart name `installer`. Other charts keep their versions: they are out of scope on purpose,
so this does not create false positives.

NOT "docs equal the current version". That would force an edit of every file on every release.
The rule is the absence of a literal, so it never needs updating.

EXEMPTIONS. EXEMPT_PATHS is an explicit list of exact repo-relative paths, never a pattern. It is
EMPTY: docs/release.md was examined and is not an exception (its `helm show chart` is the verify
step for the tag just pushed, so it takes the placeholder like the rest).

FAIL-CLOSED. Fewer than MIN_FILES files scanned, or fewer than MIN_COMMANDS installer commands
seen, means the walk went stale, not that the docs shrank. The self-test plants the defect in
memory and in a temp tree and fails if it is not caught.
"""
import argparse
import pathlib
import re
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCAN = ["README.md", "docs", "examples"]
SUFFIXES = {".md", ".txt", ".yaml", ".yml", ".sh"}
EXEMPT_PATHS = []  # exact repo-relative paths only, each with a reason; never a glob
MIN_FILES = 20
MIN_COMMANDS = 5

CHART_REF = re.compile(r"charts/installer(?![\w./-])|charts/installer:(?=\d)")
HELM_NAME = re.compile(r"\bhelm\s+(?:install|upgrade|show\s+\w+|pull|template)(?:\s+-\S+)*\s+installer(?![\w./-])")
VERSION = re.compile(r"--version(?:=|\s+)v?\d")
TAGREF = re.compile(r"charts/installer:v?\d")


def logical_commands(text):
    """Yield (first_lineno, joined_text), joining lines that end in a backslash."""
    buf, start = [], 0
    for i, line in enumerate(text.split("\n"), 1):
        if not buf:
            start = i
        s = line.rstrip()
        if s.endswith("\\"):
            buf.append(s[:-1])
            continue
        buf.append(s)
        yield start, " ".join(buf)
        buf = []
    if buf:
        yield start, " ".join(buf)


def scan_text(text):
    """Return (problems[(lineno, text)], installer_commands_seen). Pure."""
    problems, seen = [], 0
    for ln, cmd in logical_commands(text):
        if not (CHART_REF.search(cmd) or HELM_NAME.search(cmd)):
            continue
        seen += 1
        if VERSION.search(cmd) or TAGREF.search(cmd):
            problems.append((ln, cmd.strip()))
    return problems, seen


def files(root):
    for s in SCAN:
        p = root / s
        if p.is_file():
            yield p
        elif p.is_dir():
            for q in sorted(p.rglob("*")):
                if q.is_file() and q.suffix in SUFFIXES:
                    yield q


def run(root):
    n_files = n_cmds = 0
    bad = []
    for f in files(root):
        rel = f.relative_to(root).as_posix()
        n_files += 1
        if rel in EXEMPT_PATHS:
            continue
        probs, seen = scan_text(f.read_text(errors="replace"))
        n_cmds += seen
        bad += ["%s:%d: %s" % (rel, ln, c[:160]) for ln, c in probs]
    if n_files < MIN_FILES or n_cmds < MIN_COMMANDS:
        print("FAIL-CLOSED: scanned %d files (min %d), %d installer commands (min %d)"
              % (n_files, MIN_FILES, n_cmds, MIN_COMMANDS))
        return 1
    for b in bad:
        print("PINNED INSTALLER VERSION  " + b)
    print("scanned %d files, %d installer commands, %d pinned version(s)" % (n_files, n_cmds, len(bad)))
    if bad:
        print("Use a placeholder such as --version <CHART_VERSION>: a literal goes stale and installs the wrong chart silently.")
    return 1 if bad else 0


def self_test():
    bad = 0

    def case(label, text, want):
        nonlocal bad
        got = len(scan_text(text)[0])
        ok = got == want
        bad += 0 if ok else 1
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", label, "" if ok else "   <-- got %d" % got))

    I = "oci://ghcr.io/krateo-platformops/charts/installer"
    case("the original defect (continuation lines, 0.3.20) FIRES",
         "helm install installer \\\n  %s \\\n  --version 0.3.20 \\\n  --ns x\n" % I, 1)
    case("single line --version 0.3.806 FIRES", "helm show chart %s --version 0.3.806\n" % I, 1)
    case("--version=0.3.1 FIRES", "helm pull %s --version=0.3.1\n" % I, 1)
    case("--version v0.3.1 FIRES", "helm pull %s --version v0.3.1\n" % I, 1)
    case("a tag reference charts/installer:0.3.20 FIRES", "helm pull %s:0.3.20\n" % I, 1)
    case("release-name form (no oci ref) FIRES", "helm upgrade -i installer ./chart --version 0.3.5\n", 1)
    case("the placeholder <CHART_VERSION> passes", "helm install installer \\\n  %s \\\n  --version <CHART_VERSION> \\\n  -n x\n" % I, 0)
    case("the placeholder <new-version> passes", "helm upgrade installer %s --version <new-version>\n" % I, 0)
    case("no --version at all passes", "helm install installer %s -n x\n" % I, 0)
    case("another chart's version passes (no false positive)",
         "helm install kagent oci://ghcr.io/krateo-platformops/charts/kagent --version 0.7.1\n", 0)
    case("installer-crd is a different chart and passes",
         "helm install x oci://ghcr.io/krateo-platformops/charts/installer-crd --version 1.2.3\n", 0)
    case("a --version in a DIFFERENT command after a blank line is not attributed",
         "helm install installer %s -n x\n\nhelm install other o/c --version 1.2.3\n" % I, 0)
    case("prose mentioning a version without --version passes", "installer 0.3.455 pins core-provider 2.13.30\n", 0)
    case("the continuation join is exercised: version on 4th line is still found",
         "helm install installer \\\n a \\\n b \\\n --version 0.3.1\n", 1)

    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / "docs").mkdir(); (d / "examples").mkdir()
        for i in range(MIN_FILES):
            (d / "docs" / ("f%d.md" % i)).write_text("helm install installer %s -n x\n" % I)
        ok = run(d) == 0
        bad += 0 if ok else 1
        print("  %-4s a clean tree above the floors passes through run()" % ("ok" if ok else "FAIL"))
        (d / "examples" / "planted.md").write_text("helm install installer %s --version 0.3.20\n" % I)
        ok = run(d) == 1
        bad += 0 if ok else 1
        print("  %-4s the same tree with ONE planted --version 0.3.20 FAILS through run()" % ("ok" if ok else "FAIL"))
        (d / "examples" / "planted.md").unlink()
        for f in list((d / "docs").glob("f*.md"))[5:]:
            f.unlink()
        ok = run(d) == 1
        bad += 0 if ok else 1
        print("  %-4s a tiny tree trips the fail-closed floor" % ("ok" if ok else "FAIL"))
    ok = EXEMPT_PATHS == [] or all("*" not in p and "?" not in p for p in EXEMPT_PATHS)
    bad += 0 if ok else 1
    print("  %-4s exemptions are exact paths, never patterns" % ("ok" if ok else "FAIL"))
    if (ROOT / "docs").is_dir():
        ok = run(ROOT) == 0
        bad += 0 if ok else 1
        print("  %-4s the REAL tree passes" % ("ok" if ok else "FAIL"))
    print("self-test: %d failure(s)" % bad)
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=pathlib.Path, default=ROOT)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    sys.exit(self_test() if a.self_test else run(a.root))
