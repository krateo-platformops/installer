#!/usr/bin/env python3
"""Take the words out of Helm's own template comments ({{/* ... */}}) in a chart, before `helm package`.

usage: python3 -I template_comments_strip.py CHART_DIR SOURCE_URL

WHAT GOES. Only the text of a comment, in the .yaml, .yml, .tpl and .txt files under CHART_DIR/templates.
WHAT STAYS.
  - The comment itself, empty, with its trim markers ({{- and -}}): whitespace is trimmed exactly as before.
  - Its line breaks, LF or CRLF as they are: an error message names the same line as in the source.
  - Every line with #. Outside an action that is text the template writes, not a comment of Helm.
  - Anything inside an action or in plain text that only looks like a comment. The file is read the way Go's text/template
    reads it: a comment is one only directly behind the left delimiter, and a }} inside a string ends nothing.
  - Subcharts under CHART_DIR/charts: they are other people's packages.
The first line of every changed file gets one more comment, in front of what is there and without a line break, so it
writes nothing and moves no line: it says that the comments are in the source and where that is. It names no commit and no
version: chart-version-guard compares the contents of two packages, and a value that differs per run would read as a change.

Exit 0 done, 1 a file that cannot be read as a template (`::error::`, nothing is written then), 2 usage. A chart without such a
comment is no error: the summary says "no comment found", and otherwise "emptied N comment(s)". Whoever runs this over several
charts decides what it means that none of them had one; release-oci fails then.
Vendored by other repositories at a pinned commit: keep it one file, standard library only.
"""
import os
import re
import sys

COMMENT = re.compile(r"\{\{(-[ \t\r\n])?/\*((?:(?!\*/).)*)\*/([ \t\r\n]-)?\}\}", re.S)
# an action that is no comment: strings, raw strings and characters are skipped, so a }} inside them does not end it
ACTION = re.compile(r"""\{\{(?:"(?:\\.|[^"\\\n])*"|`[^`]*`|'(?:\\.|[^'\\\n])*'|[^"`'}]|\}(?!\}))*\}\}""", re.S)


def strip(text, name="template"):
    """(text without the words of its comments, number of comments emptied)."""
    out, pos, n = [], 0, 0
    while True:
        i = text.find("{{", pos)
        if i < 0:
            out.append(text[pos:])
            return "".join(out), n
        out.append(text[pos:i])
        m = COMMENT.match(text, i)
        if m:
            out.append("{{" + (m.group(1) or "") + "/*" + re.sub(r"[^\r\n]", "", m.group(2)) + "*/" + (m.group(3) or "") + "}}")
            n += 1
        else:
            if re.match(r"\{\{(-[ \t\r\n])?/\*", text[i:i + 8]):
                raise ValueError("%s: a comment that does not end in */}} or */ -}}" % name)
            m = ACTION.match(text, i)
            if not m:
                raise ValueError("%s: an action without an end" % name)
            out.append(m.group(0))
        pos = m.end()


def main(argv):
    if len(argv) != 3 or "*/" in argv[2] or re.search(r"\s", argv[2]):
        sys.stderr.write(__doc__)
        return 2
    root = os.path.join(argv[1], "templates")
    note = ("{{/* Packaged without the text of its comments. With them: templates/ in %s at the commit that Chart.yaml names "
            "in org.opencontainers.image.revision */}}" % argv[2])
    changed, comments, before, after = [], 0, 0, 0
    try:
        for base, _, names in sorted(os.walk(root)):
            for name in sorted(names):
                path = os.path.join(base, name)
                if not name.endswith((".yaml", ".yml", ".tpl", ".txt")):
                    continue
                with open(path, encoding="utf-8", newline="") as fh:
                    text = fh.read()
                new, n = strip(text, path)
                if n:
                    new = note + new
                    changed.append((path, new))
                    comments, before, after = comments + n, before + len(text.encode()), after + len(new.encode())
    except (OSError, ValueError) as exc:
        print("::error::template_comments_strip: %s" % exc)
        return 1
    if not changed:
        print("template_comments_strip: %s no comment found, nothing changed" % root)
        return 0
    for path, new in changed:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
    print("template_comments_strip: %s emptied %d comment(s) in %d file(s): %d -> %d bytes"
          % (root, comments, len(changed), before, after))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
