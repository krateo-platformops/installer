#!/usr/bin/env python3
"""The way back from one chart version to an earlier one.

A live Installer CR lists every component. Going back, templates/appended-entry-guard.yaml of the OLDER
chart refuses to drop a component it does not know, unless that older chart NAMES it, in
files/allowed-component-removals.yaml or files/retired-components.yaml. A published chart cannot be
changed, so the name has to be there BEFORE the component arrives.

  way-back.py check        (CI) every component that is new since the latest published version must be
                           named by that version. Published = the highest X.Y.Z git tag.
  way-back.py path A B     the versions to go through, from published version A back to published B.
  way-back.py --self-test  runs both against a throwaway repository, with cases that must fail.

It compares component NAMES only. It says nothing about values or schema keys the older chart lacks.
"""
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

PINS = ("chart/files/component-pins.min.yaml", "chart/files/component-pins.yaml")  # .min from 0.3.640
ALLOWED = "chart/files/allowed-component-removals.yaml"
RETIRED = "chart/files/retired-components.yaml"
GUARD = "chart/templates/appended-entry-guard.yaml"
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def key(v):
    return tuple(int(x) for x in VERSION.match(v).groups())


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def published(repo):
    return sorted((t for t in git(repo, "tag").split() if VERSION.match(t)), key=key)


class Chart:
    """What one version pins, and what it lets go of. tag=None reads the working tree."""

    def __init__(self, repo, tag=None):
        if tag:
            there = set(git(repo, "ls-tree", "-r", "--name-only", tag, "--", "chart/files", GUARD).split())
            read = lambda p: git(repo, "show", "%s:%s" % (tag, p)) if p in there else None
        else:
            read = lambda p: (pathlib.Path(repo) / p).read_text() if (pathlib.Path(repo) / p).is_file() else None
        pins = next((t for t in map(read, PINS) if t is not None), None)
        if pins is None:
            raise SystemExit("way-back: %s has no component pins file" % (tag or "the working tree"))
        self.pins = {c["name"] for c in yaml.safe_load(pins)["components"]}
        allowed = (yaml.safe_load(read(ALLOWED) or "{}") or {}).get("removals") or []
        retired = (yaml.safe_load(read(RETIRED) or "{}") or {}).get("retired") or []
        self.named = {e["name"] for e in allowed} | set(retired)
        self.guarded = read(GUARD) is not None

    def refuses(self, live):
        """The names in `live` that going to this version would be refused for."""
        return live - self.pins - self.named if self.guarded else set()


def check(repo):
    tags = published(repo)
    if not tags:
        print("::error::way-back: no X.Y.Z tag found (needs a checkout with tags), so nothing was compared")
        return 1
    last = tags[-1]
    here, before = Chart(repo), Chart(repo, last)
    new = here.pins - before.pins
    missing = sorted(new - before.named)
    major, minor, patch = key(last)
    for name in missing:
        print("::error::way-back: %r is new, and the latest published version %s does not name it, so a "
              "platform could not go back to %s. FIRST publish a version (%d.%d.%d or later) that names it "
              "in %s, THEN add the pin." % (name, last, last, major, minor, patch + 1, ALLOWED))
    print("way-back: compared %d component(s) with %d in %s: %d new, %d not named"
          % (len(here.pins), len(before.pins), last, len(new), len(missing)))
    return 1 if missing else 0


def stops(repo, start, end):
    """Fewest steps from start down to end; among equals, the highest version first. None if no way."""
    between = [t for t in published(repo) if key(end) <= key(t) <= key(start)]
    charts = {t: Chart(repo, t) for t in between}
    came_from, layer = {start: None}, [start]
    while layer and end not in came_from:
        following = []
        for cur in layer:
            for t in reversed(between):
                if t not in came_from and key(t) < key(cur) and not charts[t].refuses(charts[cur].pins):
                    came_from[t] = cur
                    following.append(t)
        layer = sorted(following, key=key, reverse=True)
    if end not in came_from:
        return None, charts
    way = [end]
    while way[0] != start:
        way.insert(0, came_from[way[0]])
    return way, charts


def path(repo, start, end):
    tags = published(repo)
    for v in (start, end):
        if v not in tags:
            print("way-back: %s is not a published version (no such tag)" % v)
            return 2
    if key(end) >= key(start):
        print("way-back: %s is not earlier than %s" % (end, start))
        return 2
    way, charts = stops(repo, start, end)
    if way is None:
        print("way-back: NO WAY from %s back to %s. No version in between gets past: %s"
              % (start, end, ", ".join(sorted(charts[end].refuses(charts[start].pins))) or "a step further down"))
        return 1
    print(" → ".join(way))
    for a, b in zip(way, way[1:]):
        gone = sorted(charts[a].pins - charts[b].pins)
        note = "" if charts[b].guarded else " (%s has no guard: it removes without asking)" % b
        print("  %s → %s removes: %s%s" % (a, b, ", ".join(gone) or "nothing", note))
    return 0


def self_test():
    import contextlib
    import io

    with tempfile.TemporaryDirectory() as tmp:
        repo = pathlib.Path(tmp)
        git(repo, "init", "-q")

        def write(pins, allowed=(), retired=()):
            (repo / "chart/files").mkdir(parents=True, exist_ok=True)
            (repo / "chart/templates").mkdir(parents=True, exist_ok=True)
            (repo / PINS[0]).write_text(yaml.safe_dump({"components": [{"name": n} for n in pins]}))
            (repo / ALLOWED).write_text(yaml.safe_dump({"removals": [{"name": n} for n in allowed]}))
            (repo / RETIRED).write_text(yaml.safe_dump({"retired": list(retired)}))
            (repo / GUARD).write_text("guard\n")

        def release(tag, pins, **kw):
            write(pins, **kw)
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", tag,
                "--allow-empty")
            git(repo, "tag", tag)

        def run(fn, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = fn(repo, *args)
            return code, out.getvalue()

        bad = []

        def expect(label, got, code, text):
            if got[0] != code or text not in got[1]:
                bad.append("%s: wanted exit %d with %r, got exit %d:\n%s" % (label, code, text, got[0], got[1]))
            else:
                print("  ok  " + label)

        write(["a"])
        expect("no tags at all fails", run(check), 1, "nothing was compared")
        release("0.0.9", ["a"])
        release("0.0.10", ["a"], allowed=["x"])  # names x one release before x arrives
        write(["a", "x"])
        expect("a new component the latest version names passes", run(check), 0, "1 new, 0 not named")
        write(["a", "x", "y"])
        expect("a new component nobody names FAILS", run(check), 1, "(0.0.11 or later)")
        release("0.0.11", ["a", "x"])
        expect("direct way back refused, so a stop", run(path, "0.0.11", "0.0.9"), 0, "0.0.11 → 0.0.10 → 0.0.9")
        expect("one step needs no stop", run(path, "0.0.11", "0.0.10"), 0, "0.0.11 → 0.0.10\n")
        release("0.0.12", ["a", "x", "z"])  # z named by no earlier version
        expect("no way back is said, and fails", run(path, "0.0.12", "0.0.11"), 1, "NO WAY")
        write(["a", "x", "z", "q"], retired=["q"])
        expect("naming it only in the same change does not count", run(check), 1, "'q' is new")
        release("0.0.13", ["a"], retired=["x", "z"])
        release("0.0.14", ["a", "x", "z"])
        expect("a retired name is let go of", run(path, "0.0.14", "0.0.13"), 0, "0.0.14 → 0.0.13\n")

    for b in bad:
        print("::error::way-back self-test: " + b)
    print("way-back self-test: %s" % ("FAILED" if bad else "OK, 8 cases"))
    return 1 if bad else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    repo = pathlib.Path(__file__).resolve().parent.parent
    if argv == ["check"]:
        return check(repo)
    if len(argv) == 3 and argv[0] == "path":
        return path(repo, argv[1], argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
