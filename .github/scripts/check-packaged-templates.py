#!/usr/bin/env python3
"""CI guard: the templates in the published package are the templates in this repository, without the words of their comments.

The release empties Helm's own comments ({{/* ... */}}) before it packages the chart (`template_comments_strip` in
release-oci.yaml). They were 348 kB of 597 kB of templates and count towards the size of helm's release Secret.

  1. The release's own script runs on a copy of the chart. Source and copy are then read by Go's template parser
     (hack/compare-templates): equal trees write the same bytes for every values file and every cluster.
  2. No line with # and no other text may be missing: that is part of 1, because such a line is text in the tree.
  3. --self-test plants lost trim markers, a lost # line and a changed action in the copy; each has to be found.

The unit suites run on the packaged form as well (check-chart-unittests.py). usage: check-packaged-templates.py [--self-test]
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import packaged_chart  # noqa: E402

TOOL = "hack/compare-templates"


def compare(binary, packaged):
    r = subprocess.run([binary, "chart/templates", os.path.join(packaged, "templates")], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def edit(chart, pattern, new, every):
    """Change the first match in the chart's templates, or every match; the last changed file's name, or None."""
    changed = None
    for base, _, names in sorted(os.walk(os.path.join(chart, "templates"))):
        for name in sorted(names):
            p = os.path.join(base, name)
            with open(p, encoding="utf-8", newline="") as fh:
                text = fh.read()
            out, n = re.subn(pattern, new, text, count=0 if every else 1)
            if n:
                with open(p, "w", encoding="utf-8", newline="") as fh:
                    fh.write(out)
                changed = name
                if not every:
                    return changed
    return changed


# (what, pattern, replacement, everywhere?). One marker alone can be without effect: behind an action that ends in -}} the line break
# is trimmed already. So the first takes the left markers of all comments. The right ones have no effect in this chart today (what
# follows begins with {{-); the shared script's own suite covers them.
FAULTS = (
    ("the left trim markers of the comments are lost", r"\{\{- /\*(\n*)\*/", r"{{/*\1*/", True),
    ("a # line is lost", r"\n[ ]*# [^\n{]+(?=\n)", "\n", False),
    ("a condition is changed", r"\{\{- if ", "{{- if not ", False),
)


def main(argv):
    if not packaged_chart.comments_go():
        print("::error::check-packaged-templates: release-oci.yaml does not set template_comments_strip, so there is nothing to compare")
        return 1
    tmp = tempfile.mkdtemp(prefix="packaged-templates-")
    try:
        binary = os.path.join(tmp, "compare-templates")
        r = subprocess.run(["go", "build", "-o", binary, "."], cwd=TOOL, capture_output=True, text=True)
        if r.returncode:
            print("::error::check-packaged-templates: %s does not build: %s" % (TOOL, r.stderr.strip()[:500]))
            return 2
        good = os.path.join(tmp, "chart")
        shutil.copytree("chart", good)
        print(packaged_chart.strip_comments(good))
        rc, out = compare(binary, good)
        print(out)
        if rc:
            print("::error::check-packaged-templates: the packaged templates are not the ones in this repository")
            return 1
        left = 0
        for base, _, names in os.walk(os.path.join(good, "templates")):
            for name in names:
                with open(os.path.join(base, name), encoding="utf-8") as fh:
                    left += len(re.findall(r"(?m)^\{\{-? ?/\*[^\n]*\w", fh.read().split("\n", 1)[-1]))
        if left:
            print("::error::check-packaged-templates: %d comment(s) still have words" % left)
            return 1
        if "--self-test" in argv:
            missed = 0
            for i, (label, pattern, new, every) in enumerate(FAULTS):
                c = os.path.join(tmp, "fault%d" % i, "chart")
                shutil.copytree(good, c)
                name = edit(c, pattern, new, every)
                rc, out = compare(binary, c)
                ok = name is not None and rc == 1 and "::error::" in out
                missed += not ok
                print("  %s planted: %s (%s)" % ("ok  " if ok else "FAIL", label, name))
            if missed:
                print("::error::check-packaged-templates: %d planted fault(s) not found" % missed)
                return 1
        print("check-packaged-templates: OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
