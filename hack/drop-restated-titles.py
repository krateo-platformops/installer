#!/usr/bin/env python3
"""Drop every `title` that only restates the name of the property it sits on from chart/values.schema.json.

WHY. The shipped schema has a byte budget (check-schema-size-budget.py). A `title` equal to its key's name adds
nothing a form cannot derive from the key (a form that labels a field with `title || key` shows the key). Removing
them frees bytes without touching validation.

RESTATES (one definition, used by this tool and by check-schema-no-silent-revert.py): a property named `name` has a
title that restates it when both are equal after lowercasing and dropping everything that is not a letter or a
digit, and that is not empty. `logLevel` / "Log level" restates; `logLevel` / "Verbosity" does not.

SCOPE. Only the `title` of a value inside a `properties` map. Never: inside default, const, enum or examples (that is
instance data); a `title` of a schema that is not a property value (the root, items, $defs, patternProperties); a
property that is itself NAMED `title`; a title that is not a string.

BYTES. The file is not a json.dumps round trip (a few short arrays are written on one line), so the file is edited as
TEXT: only the member `"title": "..."` and its comma are cut, on its own line or inline. Every other byte stays. After
the edit the tool re-parses the result and refuses unless it equals the original with the same titles dropped from the
parsed tree, and re-runs itself on the result and refuses unless nothing more would go (idempotent).

Usage: python3 -I hack/drop-restated-titles.py [--check] [FILE]     (default chart/values.schema.json)
  --check  write nothing; exit 1 when a restated title is still there.
Exit 0 done / nothing to do / clean, 1 --check found some, 2 the file could not be read or the self-check failed.
"""
import json
import sys

DATA = {"default", "const", "enum", "examples"}
WS = " \t\r\n"


def norm(s):
    return "".join(c for c in s.lower() if c.isalnum())


def restates(name, title):
    """THE definition. `name` is a property name, `title` the value of its schema's `title`."""
    return (isinstance(name, str) and isinstance(title, str) and name != "title"
            and norm(name) != "" and norm(name) == norm(title))


def drop_in_tree(node, in_data=False, is_props=False):
    """A copy of the parsed schema without the restated titles (the reference the text edit is checked against)."""
    if isinstance(node, list):
        return [drop_in_tree(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if is_props:
            if isinstance(v, dict) and "title" in v and restates(k, v["title"]):
                v = {kk: vv for kk, vv in v.items() if kk != "title"}
            out[k] = drop_in_tree(v)
        elif k in DATA:
            out[k] = v
        else:
            out[k] = drop_in_tree(v, False, k == "properties")
    return out


# ----------------------------------------------------------------------------------------------- text parser
class Bad(Exception):
    pass


class P:
    """A JSON reader that keeps the byte offsets of every object member: (key, key_start, value_start, value_end)."""

    def __init__(self, text):
        self.t, self.i = text, 0

    def ws(self):
        while self.i < len(self.t) and self.t[self.i] in WS:
            self.i += 1

    def value(self):
        self.ws()
        t, i = self.t, self.i
        if i >= len(t):
            raise Bad("unexpected end")
        c = t[i]
        if c == "{":
            self.i += 1
            members, py = [], {}
            self.ws()
            if t[self.i] == "}":
                self.i += 1
                return {"span": (i, self.i), "members": members, "py": py, "kind": "obj"}
            while True:
                self.ws()
                ks = self.i
                key = self.string()
                self.ws()
                if t[self.i] != ":":
                    raise Bad("expected : at %d" % self.i)
                self.i += 1
                v = self.value()
                members.append({"key": key, "ks": ks, "node": v})
                py[key] = v["py"]
                self.ws()
                if t[self.i] == ",":
                    self.i += 1
                    continue
                if t[self.i] == "}":
                    self.i += 1
                    return {"span": (i, self.i), "members": members, "py": py, "kind": "obj"}
                raise Bad("expected , or } at %d" % self.i)
        if c == "[":
            self.i += 1
            items, py = [], []
            self.ws()
            if t[self.i] == "]":
                self.i += 1
                return {"span": (i, self.i), "items": items, "py": py, "kind": "arr"}
            while True:
                v = self.value()
                items.append(v)
                py.append(v["py"])
                self.ws()
                if t[self.i] == ",":
                    self.i += 1
                    continue
                if t[self.i] == "]":
                    self.i += 1
                    return {"span": (i, self.i), "items": items, "py": py, "kind": "arr"}
                raise Bad("expected , or ] at %d" % self.i)
        if c == '"':
            s = self.string()
            return {"span": (i, self.i), "py": s, "kind": "str"}
        j = i
        while j < len(t) and t[j] not in ",]} \t\r\n":
            j += 1
        self.i = j
        return {"span": (i, j), "py": json.loads(t[i:j]), "kind": "lit"}

    def string(self):
        t, i = self.t, self.i
        if t[i] != '"':
            raise Bad("expected string at %d" % i)
        j = i + 1
        while t[j] != '"':
            j += 2 if t[j] == "\\" else 1
        self.i = j + 1
        return json.loads(t[i:j + 1])


def collect(node, is_props, cuts):
    """Append (object node, member index) for every restated title."""
    if node["kind"] == "arr":
        for x in node["items"]:
            collect(x, False, cuts)
    elif node["kind"] == "obj":
        for idx, m in enumerate(node["members"]):
            v = m["node"]
            if is_props:
                if v["kind"] == "obj":
                    for j, mm in enumerate(v["members"]):
                        if mm["key"] == "title" and mm["node"]["kind"] == "str" and restates(m["key"], mm["node"]["py"]):
                            cuts.append((v, j))
                collect(v, False, cuts)
            elif m["key"] in DATA:
                continue
            else:
                collect(v, m["key"] == "properties", cuts)


def cut_range(text, obj, j):
    """(start, end) of the text to delete for member j of obj, comma included, whole line when it has one to itself."""
    ms = obj["members"]
    m = ms[j]
    start, end = m["ks"], m["node"]["span"][1]
    last = j == len(ms) - 1
    if len(ms) == 1:
        raise Bad("a schema whose only member is `title` at %d" % start)
    ls = text.rfind("\n", 0, start) + 1
    own_before = text[ls:start].strip() == ""
    if not last:
        k = end
        while text[k] in WS:
            k += 1
        assert text[k] == ","
        k += 1
        le = text.find("\n", k)
        own_after = le != -1 and text[k:le].strip() == ""
        if own_before and own_after:
            return ls, le + 1
        while text[k] in " \t":
            k += 1
        return start, k
    prev_end = ms[j - 1]["node"]["span"][1]  # cut from the end of the previous value: removes `,` and the member
    le = text.find("\n", end)
    own_after = le != -1 and text[end:le].strip() == ""
    if own_before and own_after:
        # drop the line and the comma that ended the previous member
        k = prev_end
        while text[k] in WS:
            k += 1
        assert text[k] == ","
        return (k, k + 1), (ls, le + 1)
    return prev_end, end


def drop(text):
    root = P(text).value()
    cuts = []
    collect(root, False, cuts)
    spans = []
    for obj, j in cuts:
        r = cut_range(text, obj, j)
        if isinstance(r[0], tuple):
            spans.extend(r)
        else:
            spans.append(r)
    spans.sort(reverse=True)
    for a, b in spans:
        text = text[:a] + text[b:]
    return text, len(cuts)


def main(argv):
    check = "--check" in argv
    args = [a for a in argv if not a.startswith("--")]
    path = args[0] if args else "chart/values.schema.json"
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        before = json.loads(text)
        new, n = drop(text)
    except (OSError, ValueError, Bad, IndexError, AssertionError) as e:
        print("::error::drop-restated-titles: cannot process %s: %s" % (path, e))
        return 2
    if check:
        print("drop-restated-titles: %d restated title(s) in %s" % (n, path))
        return 1 if n else 0
    try:
        ok = json.loads(new) == drop_in_tree(before)
        again = drop(new)[1]
    except (ValueError, Bad, IndexError, AssertionError) as e:
        print("::error::drop-restated-titles: the edited text does not parse: %s. Nothing written." % e)
        return 2
    if not ok or again != 0:
        print("::error::drop-restated-titles: self-check failed (equal=%s, second pass would remove %d). Nothing written."
              % (ok, again))
        return 2
    if n:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(new)
    print("drop-restated-titles: removed %d restated title(s) from %s: %d -> %d bytes"
          % (n, path, len(text.encode()), len(new.encode())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
