#!/usr/bin/env python3
"""Put a release tag's "For whoever updates:" and "Way back:" text on top of the GitHub Release.

People who update read the release page, not the tag object, and the generated notes carry neither
paragraph. This takes them from the annotated tag message and writes them above the generated text,
between two markers of its own, so that a second run replaces the block instead of adding another.

    release-tag-text.py TAG_MESSAGE_FILE CURRENT_BODY_FILE NEW_BODY_FILE
    release-tag-text.py --self-test

Exit 1: the tag message does not carry both paragraphs (or the body's block is broken). Nothing is
written then.
"""

import re
import sys

START = "<!-- krateo-tag-text -->"
END = "<!-- /krateo-tag-text -->"
HEADERS = ("For whoever updates:", "Way back:")
# Where a paragraph ends: the other header, a generated block (PINS-CHANGED, CHART-DEPS-CHANGED)
# or a tag signature. Blank lines do not end it: several tags say "For whoever updates" in more
# than one paragraph.
STOP = re.compile(r"^(?:[A-Z]+(?:-[A-Z]+)*-CHANGED:|-----BEGIN )")


class Refused(Exception):
    pass


def paragraphs(message):
    lines = message.replace("\r\n", "\n").split("\n")
    found = []
    for header in HEADERS:
        starts = [i for i, line in enumerate(lines) if line.startswith(header)]
        if len(starts) != 1:
            raise Refused('the tag message needs exactly one line beginning "%s", it has %d' % (header, len(starts)))
        block = [lines[starts[0]]]
        for line in lines[starts[0] + 1 :]:
            if line.startswith(HEADERS) or STOP.match(line):
                break
            block.append(line)
        text = "\n".join(block).strip()
        if not text[len(header) :].strip():
            raise Refused('"%s" has no text in the tag message' % header)
        found.append(text)
    return found


def as_markdown(text):
    """The tag is plain text and the release page is markdown: outside `code`, keep "<name>" from
    vanishing as HTML, "a.*" from turning italic and "@word" from notifying somebody."""
    parts = re.split(r"(`[^`\n]*`)", text)
    for i in range(0, len(parts), 2):
        parts[i] = parts[i].replace("<", "&lt;").replace("*", "\\*")
        parts[i] = re.sub(r"(?<![\w.`])@([A-Za-z0-9][\w/-]*)", r"`@\1`", parts[i])
    return "".join(parts)


def merge(message, body):
    block = "\n\n".join(as_markdown(p) for p in paragraphs(message))
    rest = body.replace("\r\n", "\n")
    if rest.count(START) != rest.count(END) or rest.count(START) > 1:
        raise Refused("the release text has a broken tag-text block; mend it by hand")
    if START in rest:
        before, after = rest.split(START, 1)
        if END not in after:
            raise Refused("the release text has a broken tag-text block; mend it by hand")
        rest = before + after.split(END, 1)[1].lstrip("\n")
    return "%s\n\n%s\n\n%s\n\n%s\n" % (START, block, END, rest.strip("\n"))


def self_test():
    message = (
        "1.2.3: title\n\nFor whoever updates: set <name> under a.*\n\nSecond paragraph, ask @someone.\n\n"
        "Way back: 1.2.2.\n\nPINS-CHANGED: 1\n  x version 1 -> 2\nCHART-DEPS-CHANGED: 0\n"
    )
    body = "<!-- krateo-release-notes -->\r\n\r\nGenerated notes.\r\n"
    once = merge(message, body)

    def refused(msg, text=body):
        try:
            merge(msg, text)
        except Refused:
            return True
        return False

    cases = {
        "the block is on top": once.startswith(START + "\n\nFor whoever updates: set &lt;name> under a.\\*"),
        "a second paragraph is kept": "Second paragraph, ask `@someone`." in once,
        "way back is there": "\n\nWay back: 1.2.2.\n\n" + END in once,
        "no title and no generated block": "title" not in once and "CHANGED" not in once,
        "the generated text stays below": once.endswith(END + "\n\n" + body.replace("\r\n", "\n")),
        "a second run changes nothing": merge(message, once) == once,
        "no For whoever updates is refused": refused(message.replace("For whoever updates:", "Note:")),
        "no Way back is refused": refused(message.replace("Way back:", "Back:")),
        "an empty Way back is refused": refused(message.replace("Way back: 1.2.2.", "Way back:")),
        "a half block in the body is refused": refused(message, START + "\nx"),
    }
    failed = [name for name, ok in cases.items() if not ok]
    for name, ok in cases.items():
        print("%s  %s" % ("ok  " if ok else "FAIL", name))
    print("%d cases, %d failed" % (len(cases), len(failed)))
    return 1 if failed else 0


def main(argv):
    if argv == ["--self-test"]:
        return self_test()
    if len(argv) != 3:
        print(__doc__)
        return 2
    message_file, body_file, out_file = argv
    with open(message_file, encoding="utf-8") as f:
        message = f.read()
    with open(body_file, encoding="utf-8") as f:
        body = f.read()
    try:
        new = merge(message, body)
    except Refused as why:
        print("::error title=Release text without the tag's paragraphs::%s" % why)
        return 1
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(new)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
