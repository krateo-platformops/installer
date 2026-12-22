"""Shared by three gates: pick a price set for demo-pricing from the PULLED chart, never from a name in this repository.

demo-pricing 0.2.0 refuses a render with no `priceSet` (no default). The chart ships its sets as files/price-sets/<name>.yaml,
and its refusal names them. A gate that must render it asks the chart: the first set, in sorted order, by file name. A fixed
name here would break the day the chart renames a set, and set names do not belong in this public repository.

A values tree carries SENTINEL where the gate needs one; `resolve` replaces it once the chart directory is known.
A chart that ships no sets is an error with a message, not a silent skip: a gate that cannot choose must fail.
"""
import copy
import os

SENTINEL = "@first-price-set"


def first_price_set(chart_dir):
    d = os.path.join(str(chart_dir), "files", "price-sets")
    names = sorted(f[:-5] for f in os.listdir(d) if f.endswith(".yaml")) if os.path.isdir(d) else []
    if not names:
        raise ValueError("the chart ships no price sets under files/price-sets/ in %s, so the gate cannot choose a priceSet "
                         "for it; a chart that changed this layout needs this helper (.github/scripts/chart_price_sets.py) updated"
                         % chart_dir)
    return names[0]


def _has(node):
    if isinstance(node, dict):
        return any(_has(v) for v in node.values())
    if isinstance(node, list):
        return any(_has(v) for v in node)
    return node == SENTINEL


def _sub(node, name):
    if isinstance(node, dict):
        return {k: _sub(v, name) for k, v in node.items()}
    if isinstance(node, list):
        return [_sub(v, name) for v in node]
    return name if node == SENTINEL else node


def resolve(values, chart_dir):
    """A copy of `values` with SENTINEL replaced by the chart's first price set; `values` itself when it holds none.
    Raises ValueError when the sentinel is present and the chart ships no sets."""
    if not values or not _has(values):
        return values
    return _sub(copy.deepcopy(values), first_price_set(chart_dir))


if __name__ == "__main__":
    import sys
    import tempfile
    if sys.argv[1:] != ["--self-test"]:
        sys.exit("usage: chart_price_sets.py --self-test")
    bad = 0

    def check(label, ok):
        global bad
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))
        bad += 0 if ok else 1

    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "files", "price-sets"))
        for n in ("zz-second", "aa-first", "ignored.txt"):
            open(os.path.join(d, "files", "price-sets", n + ("" if "." in n else ".yaml")), "w").close()
        check("first set by sorted file name", first_price_set(d) == "aa-first")
        v = {"a": {"priceSet": SENTINEL}, "b": [SENTINEL, "x"]}
        r = resolve(v, d)
        check("sentinel replaced at every depth", r == {"a": {"priceSet": "aa-first"}, "b": ["aa-first", "x"]})
        check("input untouched", v["a"]["priceSet"] == SENTINEL)
        w = {"k": "v"}
        check("no sentinel -> same object, chart not read", resolve(w, "/does/not/exist") is w)
    with tempfile.TemporaryDirectory() as d:
        try:
            resolve({"priceSet": SENTINEL}, d)
            check("a chart with no sets is an error", False)
        except ValueError as e:
            check("a chart with no sets is an error naming the layout", "files/price-sets" in str(e))
    print("self-test: %d failure(s)" % bad)
    sys.exit(1 if bad else 0)
