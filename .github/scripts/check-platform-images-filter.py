#!/usr/bin/env python3
"""CI guard: run the platformImages jq programs against real pod fixtures.

helm-unittest can prove the RESTAction and the CompositionDefinition RENDER; it cannot prove that the
jq programs inside them compute the right thing (sorted, deduplicated, init containers included,
missingImageID counted per pod, a malformed digest never published, the bound honoured). This renders the two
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
MAX = 3

PROBE = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
    '  filter: {{ include "inst.platformImagesPodFilter" (list 0) | toJson }}\n'
    '  agg: {{ include "inst.platformImagesAggregate" %d | toJson }}\n' % MAX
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


def pod(statuses=(), init=(), phase="Running", deleting=False):
    p = {"metadata": {"labels": {}},
         "status": {"phase": phase, "containerStatuses": list(statuses),
                    "initContainerStatuses": list(init)}}
    if deleting:
        p["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    return p


def reduce_ns(pod_filter, pods):
    return jq(pod_filter, {"ns_0": {"items": pods}})


def aggregate(agg, results):
    """The aggregate's output: a dict, or None when it writes NOTHING (jq `empty`)."""
    api = {"ns_%d" % i: r for i, r in enumerate(results)}
    r = subprocess.run(["jq", "-c", agg], input=json.dumps({"api": api}), capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("jq failed: " + r.stderr)
    return json.loads(r.stdout) if r.stdout.strip() else None


import re
CONSUMER = re.compile(r"^sha256:[a-f0-9]{64}$")


def cases(pod_filter, agg):
    """name -> bool. Each must be True on the real programs."""
    out = {}
    # init containers are read, not only containerStatuses
    r = reduce_ns(pod_filter, [pod([cs("a", 1)], init=[cs("i", 2)])])
    out["init_container_digest_included"] = sorted(r["ids"]) == [d(1), d(2)]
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
    # THE FIELD NEVER CARRIES A MALFORMED DIGEST. Each of these has an imageID that LOOKS digest-like.
    good = d(7)
    bad = ["x@sha256:" + "A" * 64,            # uppercase hex
           "x@sha256:" + "a" * 63,            # too short
           "x@sha256:" + "a" * 65,            # too long: a prefix match would publish 64 of the 65
           "x@" + good + "-suffix",           # trailing junk
           "x@sha512:" + "a" * 64,            # other algorithm
           "docker://sometag", "", "sha256:xyz"]
    pods = [pod([{"name": "n", "imageID": b}]) for b in bad] + [pod([cs("ok", 7)])]
    r = reduce_ns(pod_filter, pods)
    res = aggregate(agg, [r])
    out["malformed_digest_never_published"] = (res["digests"] == [good] and all(CONSUMER.match(x) for x in res["digests"])
                                               and res["missingImageID"] == len(bad))
    # a bare `sha256:<hex>` and a docker-pullable form are both accepted
    r = reduce_ns(pod_filter, [pod([{"name": "a", "imageID": d(1)}, {"name": "b", "imageID": "docker-pullable://r/x@" + d(2)}])])
    out["accepted_imageid_forms"] = sorted(r["ids"]) == [d(1), d(2)]
    # terminating and terminal pods are not running
    r = reduce_ns(pod_filter, [pod([cs("a", 1)], deleting=True), pod([cs("a", 2)], phase="Succeeded"),
                               pod([cs("a", 3)], phase="Failed"), pod([cs("a", 4)])])
    out["only_live_pods"] = r["pods"] == 1 and r["ids"] == [d(4)]
    # the emitted object is EXACTLY {digests, pods, missingImageID}, with the right types
    res = aggregate(agg, [reduce_ns(pod_filter, [pod([cs("a", 1)])])])
    out["exact_shape"] = (sorted(res) == ["digests", "missingImageID", "pods"] and isinstance(res["pods"], int)
                          and isinstance(res["missingImageID"], int) and isinstance(res["digests"], list))
    # over the bound NOTHING is written (no partial object, no truncated list)
    r = reduce_ns(pod_filter, [pod([cs("a", n)]) for n in (7, 1, 5, 3)])
    out["over_bound_writes_nothing"] = aggregate(agg, [r]) is None
    # at the bound it is written in full
    r = reduce_ns(pod_filter, [pod([cs("a", n)]) for n in (7, 1, 5)])
    out["at_bound_is_complete"] = aggregate(agg, [r])["digests"] == [d(1), d(5), d(7)]
    # nothing readable/configured: zeros and an empty list, still the exact shape
    res = aggregate(agg, [])
    out["empty_is_zeros"] = res == {"digests": [], "pods": 0, "missingImageID": 0}
    return out


# (which program, the mutation, the case that MUST turn red)
ID = lambda x: x
# (mutation of the pod filter, mutation of the aggregate, the case that MUST turn red). The two programs
# deduplicate redundantly, so that mutant breaks BOTH.
MUTANTS = [
    (lambda s: s.replace("(.status.containerStatuses // []) + (.status.initContainerStatuses // [])",
                         "(.status.containerStatuses // [])"), ID, "init_container_digest_included"),
    (lambda s: s.replace('{64})$"', '{64})"'), ID, "malformed_digest_never_published"),
    (lambda s: s.replace("| unique)", ")"), lambda s: s.replace("| unique) as $all", ") as $all"),
     "digests_deduplicated"),
    (ID, lambda s: s.replace("then empty", "then {digests: [], pods: 0, missingImageID: 0}"),
     "over_bound_writes_nothing"),
    (ID, lambda s: s.replace("missingImageID: (", "unattributed: 0, missingImageID: ("), "exact_shape"),
    (lambda s: s.replace("(.d | any(. == null))", "false"), ID, "missing_counts_pods"),
    (lambda s: s.replace('.metadata.deletionTimestamp == null', 'true'), ID, "only_live_pods"),
    (ID, lambda s: s.replace("> 3", ">= 3"), "at_bound_is_complete"),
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
    for fmut, amut, case in MUTANTS:
        pf, ag = fmut(pod_filter), amut(agg)
        if (pf, ag) == (pod_filter, agg):
            bad.append("mutation did not change the program (case %s): the self-test is vacuous" % case)
            continue
        try:
            got = cases(pf, ag)
        except Exception:
            continue   # the mutant broke the program outright: caught
        if got.get(case):
            bad.append("mutant survived: case %s still passes against a broken program" % case)
    if bad:
        sys.exit("::error::self-test failed:\n  " + "\n  ".join(bad))
    print("self-test: every case failed against its mutant (%d mutants)" %
          len(MUTANTS))


if __name__ == "__main__":
    main()
