#!/usr/bin/env python3
"""CI guard for chart/files/allowed-component-removals.yaml, the opt-out of the appended-entry guard.

THREE JOBS, because the file has three ways to rot:

1. MALFORMED. The shipped file is validated here with the same rules chart/templates/
   appended-entry-guard.yaml applies at render. A malformed file must FAIL, never be skipped (the
   convention of .github/pin-ci-waivers.yaml). The template is the authority at render time; this
   is the same check one step earlier, with a message a PR author can act on.

2. STALE. An entry is reported (::warning::, not a failure) when it can no longer matter: its name is
   a PINNED component (the guard only ever protects APPENDED entries, so the entry matches nothing),
   or it is already in retired-components.yaml (the removal has landed). Delete such entries.

3. THE CASES THAT NEED A DIFFERENT CHART FILE. helm-unittest cannot swap a chart file per test, so the
   allow-list case (5) and the malformed-file case (6) live in chart/tests/allow-file-variants/<v>/
   as {allowed-component-removals.yaml, suite_test.yaml}. Each variant runs on a scratch COPY of the
   chart with that file dropped in. Every run must execute a NON-ZERO number of tests, all passing:
   '0 passed, 0 total' reads as success and is the trap this runner exists to avoid.

`helm template` DISABLES lookup, so the guard can only be exercised through helm-unittest. FAILS,
never skips, when the plugin is absent.
"""
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

CHART = pathlib.Path("chart")
VARIANTS = CHART / "tests" / "allow-file-variants"
MIN_VARIANTS = 9  # raise when variants are added; never lower
PR_RE = re.compile(r"^https://github\.com/[^/ ]+/[^/ ]+/pull/[0-9]+$")


def validate(path):
    """Return (problems, entries)."""
    try:
        doc = yaml.safe_load(path.read_text())
    except Exception as e:  # noqa: BLE001
        return ["not parseable YAML: %s" % e], []
    if not isinstance(doc, dict) or set(doc) != {"removals"}:
        return ["must be a mapping with exactly one key, `removals`"], []
    if not isinstance(doc["removals"], list):
        return ["`removals` must be a list (use `removals: []` for none)"], []
    problems, seen = [], set()
    for i, e in enumerate(doc["removals"]):
        if not isinstance(e, dict):
            problems.append("removals[%d] is not a mapping" % i)
            continue
        extra = set(e) - {"name", "reason", "pr"}
        if extra:
            problems.append("removals[%d] has unknown key(s) %s" % (i, sorted(extra)))
        for k in ("name", "reason", "pr"):
            if not isinstance(e.get(k), str) or not e[k].strip():
                problems.append("removals[%d].%s must be a non-empty string" % (i, k))
        if isinstance(e.get("pr"), str) and not PR_RE.match(e["pr"]):
            problems.append("removals[%d].pr must be https://github.com/<org>/<repo>/pull/<n>" % i)
        if e.get("name") in seen:
            problems.append("%r is listed twice" % e.get("name"))
        seen.add(e.get("name"))
    return problems, doc["removals"]


def run_unittest(variant_file, suite, work):
    dest = work / "chart"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(CHART, dest)
    cy = dest / "Chart.yaml"
    cy.write_text(re.sub(r"^version: CHART_VERSION$", "version: 0.0.0", cy.read_text(), flags=re.M))
    if variant_file is not None:
        shutil.copy(variant_file, dest / "files" / "allowed-component-removals.yaml")
    rel = str(suite.relative_to(CHART))
    r = subprocess.run(["helm", "unittest", "-f", rel, "chart"], cwd=str(work),
                       capture_output=True, text=True)
    out = (r.stdout or "") + (r.stderr or "")
    m = re.search(r"Tests:\s+(?:(\d+) failed, )?(?:(\d+) errored, )?(\d+) passed, (\d+) total", out)
    return r.returncode, out, m


def main():
    if not (CHART / "Chart.yaml").is_file():
        print("::error::run from the repo root")
        return 1
    rc = 0

    shipped = CHART / "files" / "allowed-component-removals.yaml"
    problems, entries = validate(shipped)
    for p in problems:
        print("::error file=%s::malformed: %s" % (shipped, p))
        rc = 1
    pins = {c["name"] for c in yaml.safe_load((CHART / "files" / "component-pins.min.yaml").read_text())["components"]}
    retired = set(yaml.safe_load((CHART / "files" / "retired-components.yaml").read_text()).get("retired") or [])
    for e in entries if not problems else []:
        if e["name"] in pins:
            print("::warning file=%s::STALE: %r is a PINNED component, never an appended entry, so this "
                  "entry matches nothing. Delete it." % (shipped, e["name"]))
        elif e["name"] in retired:
            print("::warning file=%s::STALE: %r is already in retired-components.yaml, so the removal "
                  "has landed. Delete it." % (shipped, e["name"]))
    print("shipped allow file: %d entr%s, %s" % (len(entries), "y" if len(entries) == 1 else "ies",
                                                  "malformed" if problems else "well-formed"))

    have = subprocess.run(["helm", "plugin", "list"], capture_output=True, text=True)
    if "unittest" not in (have.stdout or ""):
        print("::error::helm-unittest is not installed, so the guard CANNOT be exercised (helm template "
              "disables lookup). FAILING rather than skipping.")
        return 1

    variants = sorted(p for p in VARIANTS.iterdir() if p.is_dir()) if VARIANTS.is_dir() else []
    if len(variants) < MIN_VARIANTS:
        print("::error::expected at least %d variant(s) in %s, found %d" % (MIN_VARIANTS, VARIANTS, len(variants)))
        return 1

    work = pathlib.Path(tempfile.mkdtemp(prefix="allow-variants-"))
    try:
        # The main suite runs against the SHIPPED file: it must execute and pass.
        total_all = 0
        jobs = [("shipped", None, CHART / "tests" / "appended_entry_guard_test.yaml")]
        for v in variants:
            jobs.append((v.name, v / "allowed-component-removals.yaml", v / "suite_test.yaml"))
        for name, f, suite in jobs:
            code, out, m = run_unittest(f, suite, work)
            if not m:
                print("::error::%s: could not read a test count from helm-unittest output:\n%s" % (name, out))
                rc = 1
                continue
            failed, errored = int(m.group(1) or 0), int(m.group(2) or 0)
            passed, total = int(m.group(3)), int(m.group(4))
            total_all += total
            if total == 0 or failed or errored or passed != total or code != 0:
                print("::error::%s: %d passed / %d total (%d failed, %d errored)\n%s"
                      % (name, passed, total, failed, errored, out))
                rc = 1
            else:
                print("  ok  %-28s %d/%d" % (name, passed, total))
        print("check-allowed-component-removals: %s -- %d test(s) across %d run(s)"
              % ("OK" if rc == 0 else "FAILED", total_all, len(jobs)))
        return rc
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
