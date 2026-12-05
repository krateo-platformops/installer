#!/usr/bin/env python3
"""Removes the listed keys from a JSON Schema file, in place, without touching what is not schema.

    python3 -I values_schema_strip.py <path> <comma-separated-keys>

CONSUMED BY OTHER REPOSITORIES. release-oci.yaml runs it for its `values_schema_strip` input, and krateo-platformops/installer
vendors this file (fetched at a pinned commit of this repository, with a drift check) so that its size budget measures
the schema exactly as it is shipped. A change here changes what every one of them packages or measures: treat the
traversal, the output text and the exit codes as an interface, and change them only on purpose.

The traversal is DERIVED from JSON Schema semantics, not chosen:

  NAMES  The value of `properties`, `patternProperties`, `$defs`, `definitions` and `dependentSchemas` is a map whose
         KEYS ARE NAMES (of a values property, a pattern, a definition), and whose values are schemas. A name is never
         removed, even when it equals a listed key: a values property called `description` is kept, because dropping it
         would leave `required` naming a property that no longer exists and break every values file that sets it.
         The values under those names are schemas again, so the walk resumes there with the keys meaning keywords.
  DATA   The value of `default`, `const`, `enum` and `examples` is INSTANCE DATA, a value the schema describes and not
         part of the schema. It is returned untouched, so a `description` inside a default stays.
  Every other key is a keyword, removed when listed, at every depth, including inside arrays (`items`, `oneOf`, ...).

Writes the file back with json.dumps(indent=2, ensure_ascii=False) and a trailing newline, re-parses what it wrote as a
self-check, and prints one summary line (occurrences removed, before and after bytes).

Exit 0 on success. Exit 1 on a file that cannot be read or is not JSON, printing `::error::values_schema_strip: cannot
read <path> as JSON: <why>. Nothing is packaged or pushed.` and leaving the file as it was. Exit 2, usage, on the wrong
number of arguments (the inline statement this replaces had no defined behaviour there).
"""
import json, sys

NAMES = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
DATA = {"default", "const", "enum", "examples"}


def strip(node, keys, counter, is_names=False):
    """A copy of `node` without the listed keys; counter[0] counts the removals."""
    if isinstance(node, list):
        return [strip(x, keys, counter) for x in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if not is_names and k in keys:
            counter[0] += 1
            continue
        out[k] = v if (not is_names and k in DATA) else strip(v, keys, counter, not is_names and k in NAMES)
    return out


def main(argv):
    if len(argv) != 3:
        print("usage: values_schema_strip.py <path> <comma-separated-keys>", file=sys.stderr)
        return 2
    path, keys = argv[1], {k.strip() for k in argv[2].split(",") if k.strip()}
    counter = [0]
    try:
        raw = open(path, encoding="utf-8").read()
        new = strip(json.loads(raw), keys, counter)
    except (OSError, ValueError) as e:
        print("::error::values_schema_strip: cannot read %s as JSON: %s. Nothing is packaged or pushed." % (path, e))
        return 1
    text = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
    json.loads(text)
    open(path, "w", encoding="utf-8").write(text)
    print("values_schema_strip: %s removed %d occurrence(s) of [%s]: %d -> %d bytes" % (path, counter[0], ", ".join(sorted(keys)), len(raw.encode("utf-8")), len(text.encode("utf-8"))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
