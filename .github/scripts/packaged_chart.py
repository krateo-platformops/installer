"""What release-oci does to the chart before `helm package`, done to a COPY, for the gates that measure or test the package.

The release workflow says what happens (.github/workflows/release-oci.yaml): `values_schema_strip` names the JSON keys that go out
of values.schema.json, `template_comments_strip` empties Helm's template comments. Both are READ from there, so a gate cannot drift
from what ships. The scripts are the ones the release runs, vendored at the commit that workflow pins.
"""
import hashlib
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RELEASE_WORKFLOW = ".github/workflows/release-oci.yaml"
SOURCE_URL = "https://github.com/krateo-platformops/installer"
SCHEMA_SCRIPT = os.path.join(HERE, "..", "actions", "values-schema-strip", "values_schema_strip.py")
COMMENTS_SCRIPT = os.path.join(HERE, "..", "actions", "template-comments-strip", "template_comments_strip.py")
COMMENTS_SHA256 = "8aeea3128ee14608cc22dc7c5b63bf91fcefcc26fb37075cc77004d5272f97ec"
COMMENTS_URL = ("https://raw.githubusercontent.com/krateo-platformops/.github/%s/"
                ".github/actions/template-comments-strip/template_comments_strip.py")


def release_inputs(path=RELEASE_WORKFLOW):
    """The inputs the release passes to the shared workflow. An unreadable file is an error, never `nothing is stripped`."""
    import yaml
    with open(path, encoding="utf-8") as fh:
        jobs = (yaml.safe_load(fh) or {}).get("jobs") or {}
    out = {}
    for job in jobs.values():
        out.update((job or {}).get("with") or {})
    if "index_channel" not in out:
        raise ValueError("%s: no job calls the shared release workflow" % path)
    return out


def comments_go(path=RELEASE_WORKFLOW):
    return release_inputs(path).get("template_comments_strip") is True


def _run(*args):
    r = subprocess.run([sys.executable, "-I", *args], capture_output=True, text=True)
    if r.returncode:
        raise ValueError("%s exited %d: %s" % (os.path.basename(args[0]), r.returncode, (r.stdout + r.stderr).strip()[:300]))
    return r.stdout.strip()


def strip_comments(chart_dir):
    """Empty the template comments of a COPY of the chart, as the release does. Returns the script's summary."""
    said = _run(os.path.abspath(COMMENTS_SCRIPT), chart_dir, SOURCE_URL)
    if " emptied " not in said:
        raise ValueError("no template comment was emptied, so this copy is not what the release packages: %s" % said)
    return said


def prepare(chart_dir):
    """Make a COPY of the chart what the release packages (versions aside). Returns one line per step that ran."""
    inputs, done = release_inputs(), []
    keys = str(inputs.get("values_schema_strip") or "").strip()
    if keys:
        done.append(_run(os.path.abspath(SCHEMA_SCRIPT), os.path.join(chart_dir, "values.schema.json"), keys))
    if inputs.get("template_comments_strip") is True:
        done.append(strip_comments(chart_dir))
    return done


def comments_script_problems(upstream_ref=None, script=COMMENTS_SCRIPT):
    """Reasons the vendored comment script cannot be trusted; [] = it is the file the release runs. With a ref, also compared there."""
    with open(script, "rb") as fh:
        data = fh.read()
    probs = []
    if hashlib.sha256(data).hexdigest() != COMMENTS_SHA256:
        probs.append("the vendored template_comments_strip.py is not the recorded one: edited here, or fetched again without the new sha")
    if upstream_ref:
        import urllib.request
        if not re.fullmatch(r"[0-9a-f]{40}", upstream_ref):
            return probs + ["the release workflow is not pinned to a commit"]
        try:
            with urllib.request.urlopen(COMMENTS_URL % upstream_ref, timeout=30) as r:
                if r.read() != data:
                    probs.append("the vendored template_comments_strip.py differs from the one at %s" % upstream_ref)
        except OSError as exc:
            probs.append("could not fetch template_comments_strip.py at %s: %s" % (upstream_ref, exc))
    return probs


def self_test():
    """A small made-up chart goes through the release's own scripts; each arm fails if the thing it names stops working."""
    import json
    import tempfile
    bad = []

    def arm(name, ok):
        print("  %-4s %s" % ("ok" if ok else "FAIL", name))
        if not ok:
            bad.append(name)

    def refuses(fn, *args):
        try:
            fn(*args)
        except ValueError:
            return True
        return False

    with tempfile.TemporaryDirectory() as tmp:
        chart = os.path.join(tmp, "chart")
        os.makedirs(os.path.join(chart, "templates"))
        with open(os.path.join(chart, "values.schema.json"), "w", encoding="utf-8") as fh:
            json.dump({"type": "object", "description": "words", "properties": {"a": {"type": "string", "description": "words"}}}, fh)
        template = os.path.join(chart, "templates", "a.yaml")
        with open(template, "w", encoding="utf-8") as fh:
            fh.write("{{- /* secret words */ -}}\n# a line that stays\nkind: A\n")
        with open(os.path.join(chart, "templates", "b.yaml"), "w", encoding="utf-8") as fh:
            fh.write("kind: B\n")
        steps = prepare(chart)
        with open(template, encoding="utf-8") as fh:
            text = fh.read()
        with open(os.path.join(chart, "values.schema.json"), encoding="utf-8") as fh:
            schema = fh.read()
        arm("the release workflow is read, and both steps run", len(steps) == 2 and comments_go())
        arm("the comment's words are gone, its trim marks stay", "secret words" not in text and "{{- /**/ -}}" in text)
        arm("a # line stays", "# a line that stays\nkind: A\n" in text)
        arm("the schema's descriptions are gone, its types stay", "words" not in schema and '"string"' in schema)
        os.remove(template)
        arm("a chart without a template comment is refused", refuses(strip_comments, chart))
        other = os.path.join(tmp, "other.yaml")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write("jobs: {a: {with: {template_comments_strip: true}}}\n")
        arm("a workflow that doesn't call the release is refused", refuses(release_inputs, other))
        edited = os.path.join(tmp, "edited.py")
        with open(COMMENTS_SCRIPT, "rb") as src, open(edited, "wb") as dst:
            dst.write(src.read() + b"\n")
        arm("the vendored script is the recorded one", comments_script_problems() == [])
        arm("an edited copy of it is found", len(comments_script_problems(script=edited)) == 1)
    print("packaged_chart self-test: %s" % ("%d arm(s) FAILED" % len(bad) if bad else "all arms pass"))
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:] != ["--self-test"]:
        sys.exit("usage: packaged_chart.py --self-test")
    sys.exit(self_test())
