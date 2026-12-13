#!/usr/bin/env python3
"""CI guard: run the platformImages jq programs against real pod fixtures.

helm-unittest can prove the RESTAction and the CompositionDefinition RENDER; it cannot prove that the
jq programs inside them compute the right thing (sorted, deduplicated, init containers included,
missingImageID counted per pod, unattributed reported, truncation counted). This renders the two
programs EXACTLY as the chart defines them (inst.platformImagesPodFilter, inst.platformImagesAggregate)
and runs them with jq.

SELF-TEST FIRST. Every case is run against a deliberately broken variant of the program that it must
catch; if a mutant still passes, the case could not have failed and the script exits non-zero.

Needs: helm, jq, PyYAML. `helm template` is used only to render the two defines through a probe
template in a temporary copy of the chart (dependencies stripped: the defines need none), so lookup
being disabled is irrelevant here.
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
CHART = ROOT / "chart"
LABEL = "app.kubernetes.io/name"
MAX = 3

PROBE = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
    '  filter: {{ include "inst.platformImagesPodFilter" (list 0 "%s") | toJson }}\n'
    '  agg: {{ include "inst.platformImagesAggregate" %d | toJson }}\n' % (LABEL, MAX)
)


def render_programs():
    with tempfile.TemporaryDirectory() as td:
        dst = pathlib.Path(td) / "chart"
        shutil.copytree(CHART, dst)
        meta = yaml.safe_load((dst / "Chart.yaml").read_text())
        meta.pop("dependencies", None)
        meta["version"] = "0.0.0"
        (dst / "Chart.yaml").write_text(yaml.safe_dump(meta))
        (dst / "templates" / "zz-probe.yaml").write_text(PROBE)
        out = subprocess.run(
            ["helm", "template", "x", str(dst), "--kube-version", "1.36.0",
             "--show-only", "templates/zz-probe.yaml"],
            capture_output=True, text=True)
        if out.returncode != 0:
            sys.exit("::error::helm template failed rendering the probe:\n" + out.stderr)
    data = yaml.safe_load(out.stdout)["data"]
    pod_filter, agg = data["filter"], data["agg"]
    if not pod_filter or not agg:
        sys.exit("::error::a program rendered empty")
    if not agg.startswith("${") or not agg.rstrip().endswith("}"):
        sys.exit("::error::aggregate is not wrapped as ${ ... }")
    agg = agg.strip()[2:-1]
    return pod_filter, agg


def jq(program, doc):
    r = subprocess.run(["jq", "-c", program], input=json.dumps(doc), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("jq failed: " + r.stderr)
    return json.loads(r.stdout)


def d(n):
    return "sha256:" + format(n, "x").rjust(64, "0")


def cs(name, n=None, init=False):
    e = {"name": name, "imageID": "" if n is None else "ghcr.io/x/%s@%s" % (name, d(n))}
    return e


def pod(statuses=(), init=(), labelled=True, phase="Running", deleting=False):
    p = {"metadata": {"labels": {LABEL: "x"} if labelled else {}},
         "status": {"phase": phase, "containerStatuses": list(statuses),
                    "initContainerStatuses": list(init)}}
    if deleting:
        p["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    return p


def reduce_ns(pod_filter, pods):
    return jq(pod_filter, {"ns_0": {"items": pods}})


def aggregate(agg, results, errors=0):
    api = {"ns_%d" % i: r for i, r in enumerate(results)}
    for i in range(errors):
        api["nserr_%d" % i] = {"message": "forbidden"}
    return jq(agg, {"api": api})


def cases(pod_filter, agg):
    """name -> bool. Each must be True on the real programs."""
    out = {}
    # init containers are read, not only containerStatuses
    r = reduce_ns(pod_filter, [pod([cs("a", 1)], init=[cs("i", 2)])])
    out["init_container_digest_included"] = sorted(x["d"] for x in r["ids"]) == [d(1), d(2)]
    # sorted + deduplicated across pods AND namespaces
    r1 = reduce_ns(pod_filter, [pod([cs("a", 9)]), pod([cs("a", 9), cs("b", 3)])])
    r2 = reduce_ns(pod_filter, [pod([cs("c", 3), cs("d", 5)])])
    res = aggregate(agg, [r1, r2])
    out["digests_sorted"] = res["digests"] == [d(3), d(5), d(9)]
    out["digests_deduplicated"] = len(res["digests"]) == len(set(res["digests"])) == 3
    # missingImageID counts PODS having any container without a digest, not containers
    r = reduce_ns(pod_filter, [
        pod([cs("a", 1), cs("b", None), cs("c", None)]),   # two bad containers, ONE pod
        pod([cs("a", 2)], init=[cs("i", None)]),            # bad init container
        pod([]),                                             # no statuses yet
        pod([cs("a", 4)]),                                   # fine
    ])
    out["missing_counts_pods"] = r["missing"] == 3 and r["pods"] == 4
    # an imageID that carries no sha256 digest counts as missing
    r = reduce_ns(pod_filter, [pod([{"name": "a", "imageID": "docker://sometag"}])])
    out["non_digest_imageid_is_missing"] = r["missing"] == 1 and r["ids"] == []
    # terminating and terminal pods are not running
    r = reduce_ns(pod_filter, [pod([cs("a", 1)], deleting=True), pod([cs("a", 2)], phase="Succeeded"),
                               pod([cs("a", 3)], phase="Failed"), pod([cs("a", 4)])])
    out["only_live_pods"] = r["pods"] == 1 and [x["d"] for x in r["ids"]] == [d(4)]
    # unattributed: seen ONLY on unlabelled pods; a digest also on a labelled pod is attributed
    r = reduce_ns(pod_filter, [pod([cs("a", 1)], labelled=False), pod([cs("a", 2)], labelled=False),
                               pod([cs("a", 2)], labelled=True),
                               pod([cs("a", 3)])])
    res = aggregate(agg, [r])
    out["unattributed_reported"] = res["unattributed"] == 1 and len(res["digests"]) == 3
    # truncation is bounded AND reported
    r = reduce_ns(pod_filter, [pod([cs("a", n)]) for n in (7, 1, 5, 3, 9)])
    res = aggregate(agg, [r])
    out["bounded_and_truncation_counted"] = (res["digests"] == [d(1), d(3), d(5)]
                                             and res["truncated"] == 2)
    # an unreadable namespace is counted, never silently absent
    res = aggregate(agg, [reduce_ns(pod_filter, [pod([cs("a", 1)])])], errors=2)
    out["unread_namespaces_counted"] = res["unreadNamespaces"] == 2
    # nothing configured/readable: zeros, not null
    res = aggregate(agg, [])
    out["empty_is_zeros"] = (res["digests"] == [] and res["pods"] == 0 and res["missingImageID"] == 0
                             and res["unattributed"] == 0)
    return out


# (mutation of the pod filter or of the aggregate, the case that MUST turn red)
MUTANTS = [
    ("filter", lambda s: s.replace("(.status.containerStatuses // []) + (.status.initContainerStatuses // [])",
                                   "(.status.containerStatuses // [])"), "init_container_digest_included"),
    ("agg", lambda s: s.replace("| group_by(.d) | map({ d: .[0].d, a: (map(.a) | any) })", ""),
     "digests_deduplicated"),
    ("agg", lambda s: s.replace("| .[:3]", ""), "bounded_and_truncation_counted"),
    ("filter", lambda s: s.replace("(.d | any(. == null))", "false"), "missing_counts_pods"),
    ("filter", lambda s: s.replace('.metadata.deletionTimestamp == null', 'true'), "only_live_pods"),
    ("agg", lambda s: s.replace("select(.a | not)", "select(.a)"), "unattributed_reported"),
    ("agg", lambda s: s.replace('startswith("nserr_")', 'startswith("zzz")'), "unread_namespaces_counted"),
]


def main():
    pod_filter, agg = render_programs()
    real = cases(pod_filter, agg)
    failed = [k for k, v in real.items() if not v]
    for k, v in real.items():
        print(("ok   " if v else "FAIL ") + k)
    if failed:
        sys.exit("::error::cases failing on the real programs: %s" % failed)
    bad = []
    for kind, mut, case in MUTANTS:
        pf, ag = (mut(pod_filter), agg) if kind == "filter" else (pod_filter, mut(agg))
        if (pf, ag) == (pod_filter, agg):
            bad.append("mutation did not change the program (case %s): the self-test is vacuous" % case)
            continue
        try:
            got = cases(pf, ag)
        except Exception:
            continue   # the mutant broke the program outright: caught
        if got.get(case):
            bad.append("mutant survived: case %s still passes against a broken program" % case)
    # sort_by on its own is redundant with group_by in jq, so it is asserted, not mutated:
    if " | sort_by(.d)" not in agg:
        bad.append("the aggregate no longer states sort_by(.d) explicitly")
    if bad:
        sys.exit("::error::self-test failed:\n  " + "\n  ".join(bad))
    print("self-test: every case failed against its mutant (%d mutants)" %
          len(MUTANTS))


if __name__ == "__main__":
    main()
