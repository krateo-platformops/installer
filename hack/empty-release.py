#!/usr/bin/env python3
"""Retire a Helm release's CLAIM on its objects WITHOUT deleting them ("variant R").

WHY THIS EXISTS. `helm uninstall` deletes whatever the release's STORED MANIFEST lists, and it
IGNORES a `helm.sh/resource-policy: keep` annotation on the LIVE object (measured; and
`helm uninstall --dry-run` enumerates nothing, so it cannot be a pre-flight guard). `helm upgrade`,
by contrast, DOES honour a live keep. So the safe sequence is:

    keep    annotate every live object the stored manifest lists with resource-policy=keep
    verify  every one of them carries it, and the count is the one you expect
    empty   `helm upgrade <release> <EMPTY chart>` -> the stored manifest becomes empty
    verify  --emptied: manifest lists 0, every object still exists, same uid, same owner
    strip   remove the keep annotations THIS TOOL added

After `empty` the release holds nothing, so retiring it can harm nothing.

THIS TOOL NEVER RUNS `helm uninstall`, `helm delete`, `kubectl delete` or any other verb outside
a short allow-list (see ALLOWED). Every subprocess goes through run(), which enforces that.

    hack/empty-release.py plan   --release R --namespace NS --context CTX [--scope all|cluster|namespaced]
    hack/empty-release.py keep   --release R --namespace NS --context CTX --snapshot FILE [--expect N]
    hack/empty-release.py verify --release R --namespace NS --context CTX --expect N
    hack/empty-release.py verify --release R --namespace NS --context CTX --emptied --snapshot FILE
    hack/empty-release.py empty  --release R --namespace NS --context CTX --snapshot FILE \\
                                 --expect N --confirm GO [--dry-run-only]
    hack/empty-release.py strip  --release R --namespace NS --context CTX --snapshot FILE
    hack/empty-release.py --self-test          (needs no cluster, no helm, no kubectl)

EXIT CODES -- three failure modes that must never be confused:
    0  OK.
    1  MEASURED, AND THE MEASUREMENT SAYS NO: --expect differs from the count, an object lacks
       keep, the empty chart renders something, the stored manifest still lists objects, an
       object is gone, the manifest text is not a valid manifest.
    2  REFUSED BEFORE LOOKING: bad usage, missing/incorrect --confirm GO, snapshot for a
       different release or context.
    3  COULD NOT MEASURE: helm/kubectl missing, unreachable, RBAC, release not found, output
       unparseable as the tool's own JSON. NOTHING is concluded from it -- in particular not "0".

SNAPSHOT. `keep` writes --snapshot BEFORE it annotates anything: object identities, uids, owner
annotations, and whether each object ALREADY carried a keep (strip must not remove those). `empty`,
`verify --emptied` and `strip` need it, because after emptying the release no longer lists the
objects.

PLAN RESOLVES THE WHOLE MANIFEST FIRST, AND ONLY THEN FILTERS. An earlier version of this sequence
filtered to cluster-scoped objects before resolving and silently protected 25 of 29; the 4 it
missed were namespaced objects in another namespace. `--scope` is therefore display-only on `plan`:
it prints the total of the whole manifest and the filtered count, and keep/verify/empty have no
filter at all.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

import yaml

KEEP_KEY = "helm.sh/resource-policy"
KEEP_VAL = "keep"
OWNER_KEYS = ("meta.helm.sh/release-name", "meta.helm.sh/release-namespace")
EMPTY_CHART_VERSION = "0.0.0"
SNAPSHOT_VERSION = 1

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_NOMEASURE = 0, 1, 2, 3

# Kinds known to be cluster-scoped. This list only decides what `plan` PRINTS and whether `-n` is
# passed; keep/verify cross-check the scope against the LIVE object and fail if they disagree.
CLUSTER_SCOPED = frozenset("""
Namespace Node PersistentVolume StorageClass ClusterRole ClusterRoleBinding CustomResourceDefinition
APIService MutatingWebhookConfiguration ValidatingWebhookConfiguration ValidatingAdmissionPolicy
ValidatingAdmissionPolicyBinding MutatingAdmissionPolicy MutatingAdmissionPolicyBinding PriorityClass
IngressClass GatewayClass RuntimeClass CSIDriver CSINode VolumeAttachment CertificateSigningRequest
ClusterIssuer PodSecurityPolicy FlowSchema PriorityLevelConfiguration ClusterSecretStore
ClusterExternalSecret ClusterPolicy ClusterPolicyReport ClusterCleanupPolicy ComponentStatus
""".split())

# (argv-prefix after the binary and global flags) the tool may ever execute.
ALLOWED = {
    "helm": {("status",), ("get", "manifest"), ("template",), ("upgrade",)},
    "kubectl": {("get",), ("annotate",)},
}


class CouldNotMeasure(Exception):
    """Exit 3: the instrument failed. No conclusion may be drawn."""


class BadMeasurement(Exception):
    """Exit 1: the instrument worked and the answer is unacceptable."""


class Refused(Exception):
    """Exit 2: a guard fired before any measurement."""


# ---------------------------------------------------------------- subprocess layer

def _default_runner(argv):
    r = subprocess.run(argv, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


_runner = _default_runner
CALLS = []  # every argv ever passed to run(), for the self-test's global assertions


def _verb(argv):
    """The sub-command words of an argv we built: helm <verb> ... / kubectl --context C <verb> ..."""
    if argv[0] == "helm":
        rest = argv[1:]
    elif argv[0] == "kubectl" and len(argv) > 3 and argv[1] == "--context":
        rest = argv[3:]
    else:
        return None
    words = []
    for t in rest:
        if t.startswith("-"):
            break
        words.append(t)
        if len(words) == 2:
            break
    return tuple(words)


def run(argv):
    """(rc, stdout, stderr). Refuses any verb outside ALLOWED. NEVER builds a shell string."""
    words = _verb(argv) if argv else None
    ok = bool(words) and any(words[:len(a)] == a for a in ALLOWED.get(argv[0], ()))
    if not ok:
        raise AssertionError("refusing to run %r: verb not in the allow-list (this tool never "
                             "uninstalls or deletes)" % (argv[:4],))
    CALLS.append(list(argv))
    try:
        return _runner(argv)
    except OSError as e:
        raise CouldNotMeasure("cannot execute %s: %s" % (argv[0], e))


def _helm(ctx, ns, *args):
    return ["helm"] + list(args) + ["-n", ns, "--kube-context", ctx]


def _kubectl(ctx, *args):
    return ["kubectl", "--context", ctx] + list(args)


# ---------------------------------------------------------------- release / manifest

def release_status(ctx, ns, release):
    """{revision, status, chart} of the release. Distinguishes absent from unreadable.

    Raises CouldNotMeasure with the real cause; the message for an absent release says so.
    """
    rc, out, err = run(_helm(ctx, ns, "status", release, "-o", "json"))
    if rc != 0:
        if "release: not found" in err:
            raise CouldNotMeasure("release %s/%s NOT FOUND in context %s (helm: %s) -- this is "
                                  "'could not measure', NOT 'zero objects'"
                                  % (ns, release, ctx, err.strip()))
        raise CouldNotMeasure("`helm status` failed rc=%d: %s" % (rc, err.strip() or "(no stderr)"))
    try:
        d = json.loads(out)
        name, status, rev = d["name"], d["info"]["status"], int(d["version"])
    except (ValueError, KeyError, TypeError) as e:
        raise CouldNotMeasure("`helm status` output is not the JSON this tool reads (%s: %s)"
                              % (type(e).__name__, e))
    if name != release:
        raise BadMeasurement("helm status answered for release %r, asked for %r" % (name, release))
    return {"revision": rev, "status": status}


def _is_not_found(exc):
    return "NOT FOUND" in str(exc)


def parse_manifest(text, release_ns):
    """Multi-doc YAML -> list of object dicts, WHOLE manifest, no filtering. Raises BadMeasurement.

    Duplicate documents collapse to one object (same group/kind/namespace/name); the caller is
    told how many collapsed through the returned count.
    """
    try:
        docs = [d for d in yaml.safe_load_all(text) if d is not None]
    except yaml.YAMLError as e:
        raise BadMeasurement("stored manifest is not valid YAML: %s" % str(e).splitlines()[0])
    flat = []
    for d in docs:
        if not isinstance(d, dict):
            raise BadMeasurement("a manifest document is not a mapping (got %s)" % type(d).__name__)
        if str(d.get("kind", "")).endswith("List") and isinstance(d.get("items"), list):
            flat.extend(d["items"])
        else:
            flat.append(d)
    seen, objs, dup = set(), [], 0
    for d in flat:
        if not isinstance(d, dict):
            raise BadMeasurement("a manifest item is not a mapping (got %s)" % type(d).__name__)
        md = d.get("metadata")
        api, kind = d.get("apiVersion"), d.get("kind")
        name = md.get("name") if isinstance(md, dict) else None
        if not (isinstance(api, str) and isinstance(kind, str) and isinstance(name, str) and name):
            raise BadMeasurement("a manifest document lacks apiVersion/kind/metadata.name: %s"
                                 % json.dumps({k: d.get(k) for k in ("apiVersion", "kind")}))
        group = api.split("/")[0] if "/" in api else ""
        explicit = (md.get("namespace") or "") if kind not in CLUSTER_SCOPED else ""
        if kind in CLUSTER_SCOPED:
            scope, ns = "cluster", ""
        elif explicit:
            scope, ns = "explicit", explicit
        else:
            scope, ns = "assumed", release_ns
        o = {"apiVersion": api, "group": group, "kind": kind, "name": name,
             "explicit_ns": explicit, "ns": ns, "scope": scope}
        k = key(o)
        if k in seen:
            dup += 1
            continue
        seen.add(k)
        objs.append(o)
    return objs, dup


def key(o):
    """Identity of a manifest entry. Namespace is the MANIFEST's, so it is stable across live reads."""
    return (o["group"], o["kind"], o["explicit_ns"], o["name"])


def read_manifest(ctx, ns, release):
    rc, out, err = run(_helm(ctx, ns, "get", "manifest", release))
    if rc != 0:
        if "release: not found" in err:
            raise CouldNotMeasure("release %s/%s NOT FOUND (helm: %s)" % (ns, release, err.strip()))
        raise CouldNotMeasure("`helm get manifest` failed rc=%d: %s"
                              % (rc, err.strip() or "(no stderr)"))
    return parse_manifest(out, ns)


def kres(o):
    return "%s.%s" % (o["kind"], o["group"]) if o["group"] else o["kind"]


def label(o):
    return "%s/%s/%s" % (o["kind"], o["ns"], o["name"])


# ---------------------------------------------------------------- live objects

def live_get(ctx, release_ns, o):
    """The live object as a dict, or None when it is NotFound. Anything else -> CouldNotMeasure.

    Cross-checks kind, name and scope against what the manifest said, and records the live
    namespace into o['ns']: a wrong scope assumption fails loudly instead of silently
    annotating nothing (or the wrong thing).
    """
    argv = _kubectl(ctx, "get", kres(o), o["name"])
    if o["ns"]:
        argv += ["-n", o["ns"]]
    rc, out, err = run(argv + ["-o", "json"])
    if rc != 0:
        if "(NotFound)" in err:
            return None
        raise CouldNotMeasure("`kubectl get %s %s` failed rc=%d: %s"
                              % (kres(o), o["name"], rc, err.strip() or "(no stderr)"))
    try:
        d = json.loads(out)
        md = d["metadata"]
        kind, name = d["kind"], md["name"]
    except (ValueError, KeyError, TypeError) as e:
        raise CouldNotMeasure("`kubectl get %s %s` returned unreadable JSON (%s)"
                              % (kres(o), o["name"], e))
    if kind != o["kind"] or name != o["name"]:
        raise BadMeasurement("asked for %s/%s, kubectl returned %s/%s" % (o["kind"], o["name"], kind, name))
    live_ns = md.get("namespace") or ""
    if o["scope"] == "cluster" and live_ns:
        raise BadMeasurement("%s is listed as cluster-scoped but the live object is in namespace %r"
                             % (label(o), live_ns))
    if o["scope"] == "explicit" and live_ns != o["explicit_ns"]:
        raise BadMeasurement("%s: manifest says namespace %r, live object is in %r"
                             % (label(o), o["explicit_ns"], live_ns))
    if o["scope"] == "assumed" and live_ns not in ("", release_ns):
        raise BadMeasurement("%s: assumed namespace %r, live object is in %r" % (label(o), release_ns, live_ns))
    o["ns"] = live_ns
    return d


def annotations(d):
    return (d.get("metadata") or {}).get("annotations") or {}


def has_keep(d):
    return annotations(d).get(KEEP_KEY) == KEEP_VAL


def owner_of(d):
    a = annotations(d)
    return {k: a.get(k) for k in OWNER_KEYS}


def read_live(ctx, release_ns, objs):
    """[(obj, live-dict-or-None)], and the list of CouldNotMeasure messages. Never stops early."""
    res, errs = [], []
    for o in objs:
        try:
            res.append((o, live_get(ctx, release_ns, o)))
        except CouldNotMeasure as e:
            errs.append("%s: %s" % (label(o), e))
        except BadMeasurement as e:
            errs.append("BAD %s" % e)
    return res, errs


# ---------------------------------------------------------------- guards (named, so the self-test can mutate them)

def guard_expect(count, expect, what="stored manifest"):
    if count != expect:
        raise BadMeasurement("REFUSING: %s lists %d object(s), --expect says %d" % (what, count, expect))


def guard_all_keep(pairs):
    """Every listed object exists AND carries keep. The precondition for an upgrade that must not delete."""
    missing = [label(o) for o, d in pairs if d is None]
    nokeep = [label(o) for o, d in pairs if d is not None and not has_keep(d)]
    if missing or nokeep:
        lines = ["REFUSING: not every listed object is safe to upgrade over:"]
        lines += ["  MISSING live  %s" % x for x in missing]
        lines += ["  NO keep       %s" % x for x in nokeep]
        raise BadMeasurement("\n".join(lines))


def guard_zero_objects(objs, what):
    if objs:
        raise BadMeasurement("REFUSING: %s renders %d object(s), must render 0: %s"
                             % (what, len(objs), ", ".join(label(o) for o in objs[:10])))


# ---------------------------------------------------------------- snapshot

def write_snapshot(path, ctx, ns, release, revision, entries):
    new = {"version": SNAPSHOT_VERSION, "context": ctx, "namespace": ns, "release": release,
           "revision_before": revision, "objects": entries}
    if os.path.exists(path):
        old = read_snapshot(path, ctx, ns, release)
        ident = lambda s: sorted((tuple(e["key"]), e["uid"]) for e in s["objects"])
        if ident(old) != ident(new):
            raise Refused("snapshot %s already exists with DIFFERENT contents; refusing to overwrite "
                          "it (it is the only record of which keeps this tool added)" % path)
        return  # identical objects: keep the original, whose had_keep is the pre-tool truth
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".snapshot-")
    with os.fdopen(fd, "w") as f:
        json.dump(new, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def read_snapshot(path, ctx, ns, release):
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError) as e:
        raise Refused("cannot read snapshot %s: %s -- run `keep` first" % (path, e))
    if s.get("version") != SNAPSHOT_VERSION or not isinstance(s.get("objects"), list):
        raise Refused("snapshot %s is not a version-%d snapshot" % (path, SNAPSHOT_VERSION))
    if (s.get("context"), s.get("namespace"), s.get("release")) != (ctx, ns, release):
        raise Refused("snapshot %s is for %s/%s in context %s, not %s/%s in %s"
                      % (path, s.get("namespace"), s.get("release"), s.get("context"), ns, release, ctx))
    return s


# ---------------------------------------------------------------- commands

def cmd_plan(a):
    st = release_status(a.context, a.namespace, a.release)
    objs, dup = read_manifest(a.context, a.namespace, a.release)
    shown = [o for o in objs if a.scope == "all" or (a.scope == "cluster") == (o["scope"] == "cluster")]
    print("plan: %s/%s (context %s) revision %d status %s"
          % (a.namespace, a.release, a.context, st["revision"], st["status"]))
    for o in shown:
        star = "  *namespace not in manifest: assumed release namespace, confirmed against live by keep" \
            if o["scope"] == "assumed" else ""
        print("  %-60s %s%s" % (label(o), o["apiVersion"], star))
    print("total in WHOLE stored manifest: %d object(s)%s"
          % (len(objs), " (%d duplicate document(s) collapsed)" % dup if dup else ""))
    if a.scope != "all":
        print("shown after --scope %s filter (display only): %d" % (a.scope, len(shown)))
    by = {}
    for o in objs:
        by[o["ns"] or "(cluster-scoped)"] = by.get(o["ns"] or "(cluster-scoped)", 0) + 1
    print("by namespace: " + ", ".join("%s=%d" % kv for kv in sorted(by.items())))
    if not objs:
        print("::warning::the stored manifest lists 0 objects (already emptied, or nothing to protect)")
    return EXIT_OK


def _snapshot_entries(pairs):
    out = []
    for o, d in pairs:
        out.append({"key": list(key(o)), "kind": o["kind"], "group": o["group"],
                    "name": o["name"], "ns": o["ns"], "scope": o["scope"],
                    "explicit_ns": o["explicit_ns"], "apiVersion": o["apiVersion"],
                    "uid": (d["metadata"] or {}).get("uid"), "had_keep": has_keep(d),
                    "owner": owner_of(d)})
    return out


def cmd_keep(a):
    st = release_status(a.context, a.namespace, a.release)
    objs, dup = read_manifest(a.context, a.namespace, a.release)
    if not objs:
        raise BadMeasurement("the stored manifest lists 0 objects: nothing to protect (already emptied?)")
    if a.expect is not None:
        guard_expect(len(objs), a.expect)
    print("keep: %d object(s) in the WHOLE stored manifest of %s/%s" % (len(objs), a.namespace, a.release))
    pairs, errs = read_live(a.context, a.namespace, objs)
    gone = [label(o) for o, d in pairs if d is None]
    if errs or gone:
        for e in errs:
            print("::error::%s" % e)
        for g in gone:
            print("::error::listed in the manifest but absent live: %s" % g)
        print("no annotation was applied.")
        measured_bad = bool(gone) or any(e.startswith("BAD") for e in errs)
        return EXIT_FAIL if measured_bad else EXIT_NOMEASURE
    write_snapshot(a.snapshot, a.context, a.namespace, a.release, st["revision"], _snapshot_entries(pairs))
    print("snapshot written: %s" % a.snapshot)
    bad = []
    for o, d in pairs:
        if has_keep(d):
            continue
        argv = _kubectl(a.context, "annotate", "--overwrite", kres(o), o["name"])
        if o["ns"]:
            argv += ["-n", o["ns"]]
        rc, out, err = run(argv + ["%s=%s" % (KEEP_KEY, KEEP_VAL)])
        if rc != 0:
            bad.append("%s: rc=%d %s" % (label(o), rc, err.strip()))
    for b in bad:
        print("::error::annotate failed: %s" % b)
    # Re-read: the annotate exit codes are not the evidence, the live objects are.
    return _verify_keep(a, expect=len(objs), extra_fail=bool(bad))


def _verify_keep(a, expect, extra_fail=False):
    objs, dup = read_manifest(a.context, a.namespace, a.release)
    fail = extra_fail
    try:
        guard_expect(len(objs), expect)
    except BadMeasurement as e:
        print("::error::%s" % e)
        return EXIT_FAIL
    pairs, errs = read_live(a.context, a.namespace, objs)
    for e in errs:
        print("::error::%s" % e)
    n = sum(1 for o, d in pairs if d is not None and has_keep(d))
    print("objects carrying %s=%s: %d of %d" % (KEEP_KEY, KEEP_VAL, n, len(objs)))
    try:
        guard_all_keep(pairs)
    except BadMeasurement as e:
        print("::error::%s" % e)
        fail = True
    if fail or any(e.startswith("BAD") for e in errs):
        return EXIT_FAIL
    if errs:
        return EXIT_NOMEASURE
    print("OK: all %d protected" % len(objs))
    return EXIT_OK


def cmd_verify(a):
    if a.emptied:
        return _verify_emptied(a)
    if a.expect is None:
        raise Refused("verify needs --expect N (or --emptied --snapshot FILE)")
    return _verify_keep(a, a.expect)


def _verify_emptied(a):
    """The precondition that makes retirement safe: manifest lists 0, every object still there."""
    if not a.snapshot:
        raise Refused("verify --emptied needs --snapshot FILE (the release no longer lists the objects)")
    snap = read_snapshot(a.snapshot, a.context, a.namespace, a.release)
    ents = snap["objects"]
    if a.expect is not None:
        try:
            guard_expect(len(ents), a.expect, what="snapshot")
        except BadMeasurement as e:
            print("::error::%s" % e)
            return EXIT_FAIL
    fails, nomeasure = [], []
    st = release_status(a.context, a.namespace, a.release)
    if st["status"] != "deployed":
        fails.append("release status is %r, not deployed" % st["status"])
    if st["revision"] <= snap["revision_before"]:
        fails.append("release revision is %d, not past the %d recorded at `keep`: the upgrade did "
                     "not happen, so a manifest reading proves nothing about it"
                     % (st["revision"], snap["revision_before"]))
    objs, dup = read_manifest(a.context, a.namespace, a.release)
    print("stored manifest now lists %d object(s)   (MUST be 0)" % len(objs))
    if objs:
        fails.append("stored manifest STILL lists %d object(s): %s"
                     % (len(objs), ", ".join(label(o) for o in objs[:10])))
    intact = 0
    for e in ents:
        o = {k: e[k] for k in ("apiVersion", "group", "kind", "name", "explicit_ns", "ns", "scope")}
        try:
            d = live_get(a.context, a.namespace, o)
        except CouldNotMeasure as ex:
            nomeasure.append("%s: %s" % (label(o), ex))
            continue
        except BadMeasurement as ex:
            fails.append(str(ex))
            continue
        if d is None:
            fails.append("GONE: %s" % label(o))
        elif d["metadata"].get("uid") != e["uid"]:
            fails.append("RECREATED (uid changed): %s" % label(o))
        elif owner_of(d) != e["owner"]:
            fails.append("OWNER CHANGED: %s was %s now %s" % (label(o), e["owner"], owner_of(d)))
        else:
            intact += 1
    print("objects still existing with same uid and owner: %d of %d" % (intact, len(ents)))
    for f in fails:
        print("::error::%s" % f)
    for n in nomeasure:
        print("::error::could not measure: %s" % n)
    if fails:
        return EXIT_FAIL
    if nomeasure:
        return EXIT_NOMEASURE
    print("OK: stored manifest lists 0, all %d object(s) intact -- the release holds nothing" % len(ents))
    return EXIT_OK


def build_empty_chart(parent, release):
    d = os.path.join(parent, release)
    os.makedirs(os.path.join(d, "templates"))
    with open(os.path.join(d, "Chart.yaml"), "w") as f:
        f.write("apiVersion: v2\nname: %s\nversion: %s\n"
                "description: Deliberately empty. Renders no objects, so the release's stored "
                "manifest becomes empty.\n" % (release, EMPTY_CHART_VERSION))
    return d


def assert_chart_dir_empty(chart_dir):
    """Chart.yaml and an empty templates/ and NOTHING else (no crds/, no values, no stray template)."""
    found = []
    for root, dirs, files in os.walk(chart_dir):
        for fn in files:
            found.append(os.path.relpath(os.path.join(root, fn), chart_dir))
    extra = sorted(set(found) - {"Chart.yaml"})
    if extra:
        raise BadMeasurement("REFUSING: the empty chart directory contains %s" % extra)


def render_objects(chart_dir, release_ns):
    """Objects `helm template` renders from the chart. Local render, no cluster."""
    rc, out, err = run(["helm", "template", "empty-release-probe", chart_dir])
    if rc != 0:
        raise CouldNotMeasure("`helm template` of the empty chart failed rc=%d: %s" % (rc, err.strip()))
    objs, _ = parse_manifest(out, release_ns)
    return objs


def dry_run_objects(a, chart_dir):
    rc, out, err = run(_helm(a.context, a.namespace, "upgrade", a.release, chart_dir, "--dry-run", "-o", "json"))
    if rc != 0:
        raise CouldNotMeasure("`helm upgrade --dry-run` failed rc=%d: %s" % (rc, err.strip()))
    try:
        d = json.loads(out)
        name, cname, cver = d["name"], d["chart"]["metadata"]["name"], d["chart"]["metadata"]["version"]
    except (ValueError, KeyError, TypeError) as e:
        raise CouldNotMeasure("`helm upgrade --dry-run -o json` output is not the JSON this tool reads (%s)" % e)
    if (name, cname, cver) != (a.release, a.release, EMPTY_CHART_VERSION):
        raise BadMeasurement("dry run is not of the chart this tool built: release %r chart %r@%r"
                             % (name, cname, cver))
    objs, _ = parse_manifest(d.get("manifest") or "", a.namespace)   # `manifest` is omitted when empty
    return objs


def cmd_empty(a):
    # Guards that need no cluster come first.
    if a.confirm != "GO":
        raise Refused("REFUSING: --confirm must be exactly GO (got %r)" % a.confirm)
    snap = read_snapshot(a.snapshot, a.context, a.namespace, a.release)

    st = release_status(a.context, a.namespace, a.release)
    if st["status"] != "deployed":
        raise BadMeasurement("REFUSING: release status is %r, not deployed" % st["status"])
    objs, dup = read_manifest(a.context, a.namespace, a.release)
    guard_expect(len(objs), a.expect)
    snap_keys = sorted(tuple(e["key"]) for e in snap["objects"])
    if sorted(key(o) for o in objs) != snap_keys:
        raise BadMeasurement("REFUSING: the stored manifest no longer matches the snapshot "
                             "(it changed since `keep`); re-run plan and keep")
    pairs, errs = read_live(a.context, a.namespace, objs)
    if errs:
        for e in errs:
            print("::error::%s" % e)
        raise CouldNotMeasure("could not read every live object; refusing to upgrade over unknowns")
    guard_all_keep(pairs)
    uid = {tuple(e["key"]): e["uid"] for e in snap["objects"]}
    for o, d in pairs:
        if d["metadata"].get("uid") != uid[key(o)]:
            raise BadMeasurement("REFUSING: %s was recreated since `keep` (uid changed)" % label(o))
    print("pre-flight OK: %d object(s), all exist and carry keep" % len(objs))

    with tempfile.TemporaryDirectory(prefix="empty-release-") as tmp:
        chart = build_empty_chart(tmp, a.release)
        assert_chart_dir_empty(chart)
        guard_zero_objects(render_objects(chart, a.namespace), "the empty chart (helm template)")
        print("empty chart renders 0 objects: %s" % chart)
        print("=== DRY RUN ===")
        guard_zero_objects(dry_run_objects(a, chart), "the upgrade dry run")
        print("dry run: upgrade of %s/%s to the empty chart would render 0 objects" % (a.namespace, a.release))
        if a.dry_run_only:
            print("--dry-run-only: stopping before the real upgrade.")
            return EXIT_OK
        print("=== APPLYING ===")
        rc, out, err = run(_helm(a.context, a.namespace, "upgrade", a.release, chart, "--timeout", "10m"))
        sys.stdout.write(out)
        if rc != 0:
            print("::error::helm upgrade failed rc=%d: %s" % (rc, err.strip()))
            print("State is UNKNOWN. Reading it back:")
            _verify_emptied(a)
            return EXIT_FAIL
    return _verify_emptied(a)


def cmd_strip(a):
    snap = read_snapshot(a.snapshot, a.context, a.namespace, a.release)
    try:
        release_status(a.context, a.namespace, a.release)
        objs, _ = read_manifest(a.context, a.namespace, a.release)
        if objs:
            raise BadMeasurement("REFUSING: the stored manifest still lists %d object(s); stripping "
                                 "keep now would expose them to the release" % len(objs))
    except CouldNotMeasure as e:
        if not _is_not_found(e):
            raise
        print("release %s/%s is gone: nothing can delete these objects; stripping." % (a.namespace, a.release))
    fails = nm = 0
    for e in snap["objects"]:
        o = {k: e[k] for k in ("apiVersion", "group", "kind", "name", "explicit_ns", "ns", "scope")}
        if e["had_keep"]:
            print("left alone (had keep BEFORE this tool): %s" % label(o))
            continue
        try:
            d = live_get(a.context, a.namespace, o)
        except CouldNotMeasure as ex:
            print("::error::could not measure %s: %s" % (label(o), ex)); nm += 1; continue
        except BadMeasurement as ex:
            print("::error::%s" % ex); fails += 1; continue
        if d is None:
            print("::error::GONE: %s" % label(o)); fails += 1; continue
        if not has_keep(d):
            print("no keep present (skipped): %s" % label(o)); continue
        argv = _kubectl(a.context, "annotate", kres(o), o["name"])
        if o["ns"]:
            argv += ["-n", o["ns"]]
        rc, out, err = run(argv + [KEEP_KEY + "-"])
        if rc != 0:
            print("::error::strip failed %s: rc=%d %s" % (label(o), rc, err.strip())); fails += 1
        else:
            print("stripped: %s" % label(o))
    return EXIT_FAIL if fails else EXIT_NOMEASURE if nm else EXIT_OK


# ---------------------------------------------------------------- CLI

def build_parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", action="store_true")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--release", required=True)
    common.add_argument("--namespace", required=True)
    common.add_argument("--context", required=True, help="kube context (always explicit; never the current one)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan", parents=[common], help="list every object of the stored manifest")
    p.add_argument("--scope", choices=["all", "cluster", "namespaced"], default="all",
                   help="DISPLAY filter, applied after the whole manifest is resolved")
    p = sub.add_parser("keep", parents=[common], help="annotate every listed live object with keep")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--expect", type=int)
    p = sub.add_parser("verify", parents=[common], help="keep stage (--expect N) or --emptied stage")
    p.add_argument("--expect", type=int)
    p.add_argument("--emptied", action="store_true")
    p.add_argument("--snapshot")
    p = sub.add_parser("empty", parents=[common], help="upgrade the release to an empty chart")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--expect", type=int, required=True)
    p.add_argument("--confirm", required=True)
    p.add_argument("--dry-run-only", action="store_true")
    p = sub.add_parser("strip", parents=[common], help="remove the keep annotations this tool added")
    p.add_argument("--snapshot", required=True)
    return ap


COMMANDS = {"plan": cmd_plan, "keep": cmd_keep, "verify": cmd_verify, "empty": cmd_empty, "strip": cmd_strip}


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.self_test:
        return self_test()
    if not a.cmd:
        ap.print_help()
        return EXIT_REFUSED
    try:
        return COMMANDS[a.cmd](a)
    except Refused as e:
        print("::error::%s" % e)
        return EXIT_REFUSED
    except BadMeasurement as e:
        print("::error::%s" % e)
        return EXIT_FAIL
    except CouldNotMeasure as e:
        print("::error::COULD NOT MEASURE: %s" % e)
        return EXIT_NOMEASURE


# ---------------------------------------------------------------- self-test

REL, NS, CTX = "cert-manager", "krateo-system", "ctx-x"


class Fake:
    """An in-memory helm + kubectl. Models what matters: a stored manifest, live objects with
    annotations/uids, `helm upgrade` deleting listed-but-not-rendered objects UNLESS they carry keep,
    and knobs that make each instrument misbehave."""

    def __init__(self, specs, **flags):
        self.releases = {(NS, REL): {"rev": 7, "status": "deployed",
                                     "manifest": self.manifest_text(specs)}}
        self.objs = {}
        for s in specs:
            live_ns = s["ns_live"] if s.get("ns_live") is not None else s["ns"]
            self.objs[(s["kind"], s["group"], s["name"], live_ns)] = {
                "uid": "uid-%s" % s["name"], "ns": live_ns,
                "ann": {OWNER_KEYS[0]: "cm", OWNER_KEYS[1]: "cert-manager"}}
        self.f = dict(ignore_keep=False, noop_upgrade=False, fail_upgrade=False, render_extra="",
                      annotate_fail=set(), get_error=set(), absent=False, status_error=False,
                      garbage_manifest=False, empty_manifest_text=None)
        self.f.update(flags)

    @staticmethod
    def manifest_text(specs):
        out = []
        for s in specs:
            api = ("%s/v1" % s["group"]) if s["group"] else "v1"
            md = "  name: %s\n" % s["name"] + ("  namespace: %s\n" % s["ns"] if s["ns"] else "")
            out.append("---\n# Source: x/templates/%s.yaml\napiVersion: %s\nkind: %s\nmetadata:\n%s"
                       % (s["name"], api, s["kind"], md))
        return "".join(out)

    def keeps(self):
        return sum(1 for o in self.objs.values() if o["ann"].get(KEEP_KEY) == KEEP_VAL)

    def _json(self, k, o):
        md = {"name": k[2], "uid": o["uid"], "annotations": dict(o["ann"])}
        if o["ns"]:
            md["namespace"] = o["ns"]
        return json.dumps({"kind": k[0], "metadata": md})

    def _rendered(self, chart_dir):
        txt = self.f["render_extra"]
        td = os.path.join(chart_dir, "templates")
        for fn in sorted(os.listdir(td)) if os.path.isdir(td) else []:
            txt += open(os.path.join(td, fn)).read()
        return txt

    def __call__(self, argv):
        if argv[0] == "helm":
            return self._helm(argv)
        return self._kubectl(argv)

    def _helm(self, argv):
        verb = argv[1]
        if verb == "template":
            return 0, self._rendered(argv[3]), ""
        if self.f["absent"] and argv[1] in ("status", "get", "upgrade"):
            return 1, "", "Error: release: not found\n"
        if self.f["status_error"]:
            return 1, "", "Error: Kubernetes cluster unreachable: dial tcp: i/o timeout\n"
        r = self.releases[(NS, REL)]
        if verb == "status":
            return 0, json.dumps({"name": REL, "version": r["rev"], "info": {"status": r["status"]}}), ""
        if verb == "get":
            if self.f["garbage_manifest"]:
                return 0, "apiVersion: v1\nkind: [unclosed\n  - : :\n", ""
            return 0, r["manifest"], ""
        if verb == "upgrade":
            chart_dir = argv[3]
            cname = [l.split(": ")[1] for l in open(os.path.join(chart_dir, "Chart.yaml")).read().splitlines()
                     if l.startswith("name:")][0]
            cver = [l.split(": ")[1] for l in open(os.path.join(chart_dir, "Chart.yaml")).read().splitlines()
                    if l.startswith("version:")][0]
            rendered = self._rendered(chart_dir)
            if "--dry-run" in argv:
                d = {"name": REL, "info": {"status": "pending-upgrade"}, "version": r["rev"] + 1,
                     "chart": {"metadata": {"name": cname, "version": cver}}}
                if rendered:
                    d["manifest"] = rendered
                return 0, json.dumps(d), ""
            if self.f["fail_upgrade"]:
                return 1, "", "Error: UPGRADE FAILED: timed out waiting for the condition\n"
            if not self.f["noop_upgrade"]:
                old, _ = parse_manifest(r["manifest"], NS)
                new = {key(o) for o in parse_manifest(rendered, NS)[0]}
                for o in old:
                    if key(o) in new:
                        continue
                    for k in [k for k in self.objs if k[:3] == (o["kind"], o["group"], o["name"])]:
                        if self.f["ignore_keep"] or self.objs[k]["ann"].get(KEEP_KEY) != KEEP_VAL:
                            del self.objs[k]
                r["manifest"] = rendered
            r["rev"] += 1
            return 0, "Release \"%s\" has been upgraded. Happy Helming!\n" % REL, ""
        return 1, "", "fake: unhandled helm verb %s" % verb

    def _kubectl(self, argv):
        verb, rest = argv[3], argv[4:]
        ns = rest[rest.index("-n") + 1] if "-n" in rest else ""
        if verb == "get":
            kind, _, group = rest[0].partition(".")
            name = rest[1]
            if name in self.f["get_error"]:
                return 1, "", "Unable to connect to the server: net/http: TLS handshake timeout\n"
            for k, o in self.objs.items():
                if k[:3] == (kind, group, name) and (o["ns"] == "" or o["ns"] == ns):
                    return 0, self._json(k, o), ""
            return 1, "", 'Error from server (NotFound): %s "%s" not found\n' % (kind, name)
        if verb == "annotate":
            args = [t for t in rest if t != "--overwrite"]
            kind, _, group = args[0].partition(".")
            name, ann = args[1], args[-1]
            if name in self.f["annotate_fail"]:
                return 1, "", "Error from server (Forbidden): annotate denied\n"
            for k, o in self.objs.items():
                if k[:3] == (kind, group, name) and (o["ns"] == "" or o["ns"] == ns):
                    if ann.endswith("-"):
                        o["ann"].pop(ann[:-1], None)
                    else:
                        kk, _, vv = ann.partition("=")
                        o["ann"][kk] = vv
                    return 0, "annotated\n", ""
            return 1, "", 'Error from server (NotFound): "%s" not found\n' % name
        return 1, "", "fake: unhandled kubectl verb"


def _spec(kind, group, name, ns="", ns_live=None):
    return {"kind": kind, "group": group, "name": name, "ns": ns, "ns_live": ns_live}


def fixture_specs():
    """9 objects: 5 cluster-scoped, 3 namespaced in kube-system/other-ns, 1 with NO namespace in the
    manifest (lives in the release namespace). A cluster-scoped-only pre-filter sees 5."""
    rbac, adm = "rbac.authorization.k8s.io", "admissionregistration.k8s.io"
    return [_spec("ClusterRole", rbac, "cm-cainjector"), _spec("ClusterRole", rbac, "cm-approve:cert-manager-io"),
            _spec("ClusterRoleBinding", rbac, "cm-cainjector"),
            _spec("MutatingWebhookConfiguration", adm, "cm-webhook"),
            _spec("ValidatingWebhookConfiguration", adm, "cm-webhook"),
            _spec("Role", rbac, "cm:leaderelection", "kube-system"),
            _spec("RoleBinding", rbac, "cm:leaderelection", "kube-system"),
            _spec("Role", rbac, "cm-other", "other-ns"),
            _spec("ServiceAccount", "", "cm-sa", "", NS)]


class Harness:
    def __init__(self):
        self.n = self.bad = self.fals = 0
        self.tmp = tempfile.mkdtemp(prefix="empty-release-selftest-")
        self.i = 0

    def check(self, name, cond, falsifier=False, detail=""):
        self.n += 1
        self.fals += bool(falsifier)
        if not cond:
            self.bad += 1
        print("%s  %s%s%s" % ("ok  " if cond else "FAIL", "[falsifier] " if falsifier else "", name,
                              "" if cond else "   <- " + str(detail)))

    def world(self, specs=None, **flags):
        global _runner
        f = Fake(specs if specs is not None else fixture_specs(), **flags)
        _runner = f
        del CALLS[:]
        self.i += 1
        f.snap = os.path.join(self.tmp, "snap-%d.json" % self.i)
        return f

    def go(self, w, cmd, *extra):
        import contextlib
        import io
        buf = io.StringIO()
        base = [cmd, "--release", REL, "--namespace", NS, "--context", CTX]
        if cmd in ("keep", "empty", "strip") or "--emptied" in extra:
            base += ["--snapshot", w.snap]
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            try:
                rc = main(base + list(extra))
            except SystemExit as e:
                rc = e.code
        return rc, buf.getvalue()

    @staticmethod
    def upgrades(real_only=True):
        return [c for c in CALLS if c[0] == "helm" and c[1] == "upgrade" and (not real_only or "--dry-run" not in c)]

    @staticmethod
    def annotates():
        return [c for c in CALLS if c[0] == "kubectl" and c[3] == "annotate"]


def self_test():
    global _runner
    saved = _runner
    H = Harness()
    c = H.check
    all_calls = []
    try:
        GO = ["--expect", "9", "--confirm", "GO"]
        # ---- parsing: the WHOLE manifest, then filter
        specs = fixture_specs()
        objs, dup = parse_manifest(Fake.manifest_text(specs), NS)
        c("whole manifest: 9 objects across cluster, kube-system, other-ns and release ns",
          len(objs) == 9 and {o["ns"] for o in objs} == {"", "kube-system", "other-ns", NS}, detail=len(objs))
        naive = [o for o in parse_manifest(Fake.manifest_text(specs), NS)[0] if o["kind"] in CLUSTER_SCOPED]
        c("negative control: a filter-BEFORE-resolve implementation sees only 5 of 9 (the 25/29 bug)",
          len(naive) == 5 and len(objs) != len(naive), falsifier=True)
        w = H.world()
        rc, out = H.go(w, "plan", "--scope", "cluster")
        c("plan --scope cluster still reports the WHOLE total (9) and shows 5",
          rc == 0 and "total in WHOLE stored manifest: 9" in out and "after --scope cluster filter (display only): 5" in out, detail=out)
        rc, out = H.go(w, "plan")
        c("plan (all) prints kind/namespace/name for each of 9 incl. other-ns and assumed-ns SA",
          rc == 0 and "Role/other-ns/cm-other" in out and "ServiceAccount/krateo-system/cm-sa" in out
          and "ClusterRole//cm-cainjector" in out and out.count("\n  ") == 9, detail=out)
        o2, d2 = parse_manifest("---\n# c\n---\n" + Fake.manifest_text(specs[:2]) + Fake.manifest_text(specs[:1]), NS)
        c("multi-doc parse: empty docs/comments skipped, a duplicate document collapsed and counted",
          len(o2) == 2 and d2 == 1)
        lst = "apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: ServiceAccount\n  metadata: {name: a}\n"
        c("kind: List is expanded into its items", len(parse_manifest(lst, NS)[0]) == 1)
        for nm, txt in (("invalid YAML", "kind: [unclosed\n  - : :"), ("document without a name", "apiVersion: v1\nkind: Secret\nmetadata: {}\n"),
                        ("document that is a bare string", "just a string")):
            try:
                parse_manifest(txt, NS); got = "returned"
            except BadMeasurement:
                got = "BadMeasurement"
            c("falsifier: %s -> BadMeasurement, not a count" % nm, got == "BadMeasurement", falsifier=True, detail=got)
        c("kubectl resource arg carries the API group (no cross-group ambiguity)",
          kres({"kind": "Role", "group": "rbac.authorization.k8s.io"}) == "Role.rbac.authorization.k8s.io"
          and kres({"kind": "ServiceAccount", "group": ""}) == "ServiceAccount")

        # ---- the subprocess layer
        w = H.world()
        for argv in (["helm", "uninstall", REL, "-n", NS], ["helm", "delete", REL], ["helm", "del", REL],
                     ["helm", "un", REL], ["kubectl", "--context", CTX, "delete", "clusterrole", "x"],
                     ["kubectl", "--context", CTX, "patch", "clusterrole", "x"], ["sh", "-c", "helm uninstall x"]):
            try:
                run(argv); got = "RAN"
            except AssertionError:
                got = "refused"
            c("falsifier: run() refuses %s" % " ".join(argv[:4]), got == "refused", falsifier=True, detail=got)

        def raising(argv):
            raise FileNotFoundError(2, "No such file or directory: 'helm'")
        _runner = raising
        w = H.world()
        _runner = raising
        rc, out = H.go(w, "plan")
        c("falsifier: helm not installed -> exit 3 (could not measure), never 0", rc == 3, falsifier=True, detail=(rc, out))

        # ---- could-not-measure vs bad measurement
        w = H.world(absent=True)
        rc, out = H.go(w, "plan")
        c("falsifier: absent release -> exit 3 naming NOT FOUND, not a zero count",
          rc == 3 and "NOT FOUND" in out and "total in" not in out, falsifier=True, detail=(rc, out))
        w = H.world(status_error=True)
        rc, out = H.go(w, "plan")
        c("falsifier: unreachable cluster -> exit 3 with the real cause", rc == 3 and "unreachable" in out, falsifier=True, detail=(rc, out))
        w = H.world(garbage_manifest=True)
        rc, out = H.go(w, "plan")
        c("falsifier: readable but garbage manifest -> exit 1 (bad measurement), distinct from 3",
          rc == 1 and rc != 3, falsifier=True, detail=(rc, out))
        w = H.world()
        w.f["status_error"] = False
        orig = w._helm
        w._helm = lambda argv: (0, json.dumps({"name": "someone-else", "version": 1, "info": {"status": "deployed"}}), "") \
            if argv[1] == "status" else orig(argv)
        rc, out = H.go(w, "plan")
        c("falsifier: helm answering for a different release -> exit 1", rc == 1, falsifier=True, detail=(rc, out))

        # ---- keep
        w = H.world()
        rc, out = H.go(w, "keep", "--expect", "9")
        snap = json.load(open(w.snap))
        c("keep: exit 0, all 9 carry keep, snapshot records 9 uids", rc == 0 and w.keeps() == 9 and len(snap["objects"]) == 9
          and all(e["uid"] and not e["had_keep"] for e in snap["objects"]), detail=(rc, out))
        w = H.world()
        rc, out = H.go(w, "keep", "--expect", "29")
        c("falsifier: keep --expect mismatch -> exit 1 and ZERO annotate calls", rc == 1 and not H.annotates() and w.keeps() == 0,
          falsifier=True, detail=(rc, out))
        specs = fixture_specs()
        w = H.world(specs); del w.objs[("Role", "rbac.authorization.k8s.io", "cm-other", "other-ns")]
        rc, out = H.go(w, "keep")
        c("falsifier: an object listed but absent live -> exit 1, ZERO annotate calls",
          rc == 1 and not H.annotates() and "cm-other" in out, falsifier=True, detail=(rc, out))
        w = H.world(annotate_fail={"cm-other"})
        rc, out = H.go(w, "keep")
        c("falsifier: one annotate refused (Forbidden) -> exit 1 and the shortfall is named",
          rc == 1 and w.keeps() == 8 and "cm-other" in out, falsifier=True, detail=(rc, out))
        w = H.world(get_error={"cm-sa"})
        rc, out = H.go(w, "keep")
        c("falsifier: a live read that errors (not NotFound) -> exit 3, ZERO annotate calls",
          rc == 3 and not H.annotates(), falsifier=True, detail=(rc, out))
        w = H.world(); w.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-cainjector", "")]["ann"][KEEP_KEY] = KEEP_VAL
        rc, out = H.go(w, "keep")
        snap = json.load(open(w.snap))
        pre = [e for e in snap["objects"] if e["had_keep"]]
        c("keep records an object that ALREADY had keep (strip must not remove it) and skips re-annotating it",
          rc == 0 and len(pre) == 1 and len(H.annotates()) == 8, detail=(rc, len(pre), len(H.annotates())))
        w = H.world([]); 
        rc, out = H.go(w, "keep")
        c("falsifier: a manifest listing 0 objects -> keep exits 1, not a vacuous success", rc == 1, falsifier=True, detail=(rc, out))
        w = H.world()
        H.go(w, "keep"); first = open(w.snap).read()
        w.objs[("Role", "rbac.authorization.k8s.io", "cm-other", "other-ns")]["uid"] = "changed"
        rc, out = H.go(w, "keep")
        c("falsifier: re-running keep over a snapshot of DIFFERENT objects refuses to overwrite it", rc == 2 and open(w.snap).read() == first,
          falsifier=True, detail=(rc, out))

        # ---- verify (keep stage)
        w = H.world(); H.go(w, "keep")
        rc, out = H.go(w, "verify", "--expect", "9")
        c("verify: 9 of 9 carry keep -> exit 0", rc == 0 and "9 of 9" in out, detail=(rc, out))
        rc, out = H.go(w, "verify", "--expect", "8")
        c("falsifier: verify --expect off by one -> exit 1", rc == 1, falsifier=True, detail=(rc, out))
        w.objs[("Role", "rbac.authorization.k8s.io", "cm:leaderelection", "kube-system")]["ann"].pop(KEEP_KEY)
        rc, out = H.go(w, "verify", "--expect", "9")
        c("falsifier: ONE object lacking keep -> exit 1 naming it (the kube-system ones the first attempt missed)",
          rc == 1 and "NO keep" in out and "Role/kube-system/cm:leaderelection" in out, falsifier=True, detail=(rc, out))

        # ---- empty: guards
        w = H.world(); H.go(w, "keep"); del CALLS[:]
        rc, out = H.go(w, "empty", "--expect", "9", "--confirm", "go")
        c("falsifier: --confirm go (not GO) -> exit 2 with ZERO cluster contact", rc == 2 and not CALLS, falsifier=True, detail=(rc, CALLS))
        rc, out = H.go(w, "empty", "--expect", "9", "--confirm", "")
        c("falsifier: empty --confirm -> exit 2 with ZERO cluster contact", rc == 2 and not CALLS, falsifier=True)
        rc, out = H.go(w, "empty", "--expect", "9")
        c("falsifier: --confirm absent -> usage exit 2, ZERO cluster contact", rc == 2 and not CALLS, falsifier=True, detail=rc)
        rc, out = H.go(w, "empty", "--confirm", "GO")
        c("falsifier: --expect absent -> usage exit 2, ZERO cluster contact", rc == 2 and not CALLS, falsifier=True, detail=rc)
        rc, out = H.go(w, "empty", "--expect", "8", "--confirm", "GO")
        c("falsifier: --expect 8 vs measured 9 -> exit 1, no upgrade of any kind",
          rc == 1 and "lists 9" in out and not H.upgrades(False), falsifier=True, detail=(rc, out))
        w2 = H.world()
        rc, out = H.go(w2, "empty", *GO)
        c("falsifier: no snapshot (keep never ran) -> exit 2, no upgrade", rc == 2 and not H.upgrades(False), falsifier=True, detail=(rc, out))
        w3 = H.world(); H.go(w3, "keep")
        w3.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-approve:cert-manager-io", "")]["ann"].pop(KEEP_KEY)
        del CALLS[:]
        rc, out = H.go(w3, "empty", *GO)
        c("falsifier: one object lost its keep after `keep` -> exit 1, no upgrade, object still exists",
          rc == 1 and not H.upgrades(False) and len(w3.objs) == 9 and "NO keep" in out, falsifier=True, detail=(rc, out))
        w4 = H.world(); H.go(w4, "keep")
        w4.objs[("Role", "rbac.authorization.k8s.io", "cm-other", "other-ns")]["uid"] = "recreated"
        rc, out = H.go(w4, "empty", *GO)
        c("falsifier: an object recreated since keep (uid changed) -> exit 1, no upgrade", rc == 1 and not H.upgrades(False), falsifier=True, detail=(rc, out))
        w5 = H.world(); H.go(w5, "keep"); w5.releases[(NS, REL)]["status"] = "failed"
        rc, out = H.go(w5, "empty", *GO)
        c("falsifier: release in status failed -> exit 1, no upgrade", rc == 1 and not H.upgrades(False), falsifier=True, detail=(rc, out))
        w6 = H.world(); H.go(w6, "keep")
        w6.releases[(NS, REL)]["manifest"] += Fake.manifest_text([_spec("ConfigMap", "", "late-addition", NS)])
        rc, out = H.go(w6, "empty", "--expect", "10", "--confirm", "GO")
        c("falsifier: manifest changed since keep (10 listed, snapshot has 9) -> exit 1, no upgrade",
          rc == 1 and not H.upgrades(False) and "no longer matches the snapshot" in out, falsifier=True, detail=(rc, out))

        # ---- empty: the empty chart must render zero
        w7 = H.world(render_extra="apiVersion: v1\nkind: ConfigMap\nmetadata: {name: stray, namespace: x}\n"); H.go(w7, "keep")
        rc, out = H.go(w7, "empty", *GO)
        c("falsifier: an empty chart that RENDERS a stray object -> exit 1, no upgrade (even dry)",
          rc == 1 and not H.upgrades(False) and "renders 1 object" in out, falsifier=True, detail=(rc, out))
        real_build = build_empty_chart
        def dirty_build(parent, release):
            d = real_build(parent, release)
            os.makedirs(os.path.join(d, "crds"))
            open(os.path.join(d, "crds", "x.yaml"), "w").write("kind: CustomResourceDefinition\n")
            return d
        w8 = H.world(); H.go(w8, "keep")
        globals()["build_empty_chart"] = dirty_build
        rc, out = H.go(w8, "empty", *GO)
        globals()["build_empty_chart"] = real_build
        c("falsifier: a chart dir with a stray crds/ file -> exit 1, no upgrade", rc == 1 and not H.upgrades(False) and "crds" in out, falsifier=True, detail=(rc, out))
        w9 = H.world(); H.go(w9, "keep")
        real_render = render_objects
        globals()["render_objects"] = lambda chart_dir, ns: []   # template says 0 ...
        w9.f["render_extra"] = ""
        orig_dry = dry_run_objects
        globals()["dry_run_objects"] = lambda a, cd: parse_manifest("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: s, namespace: x}\n", NS)[0]  # ... dry run says 1
        rc, out = H.go(w9, "empty", *GO)
        globals()["render_objects"], globals()["dry_run_objects"] = real_render, orig_dry
        c("falsifier: dry run that would render an object -> exit 1, no REAL upgrade", rc == 1 and not H.upgrades(True), falsifier=True, detail=(rc, out))
        w10 = H.world(); H.go(w10, "keep")
        wrong = w10._helm
        w10._helm = lambda argv: (0, json.dumps({"name": REL, "info": {"status": "x"}, "version": 8,
                                                 "chart": {"metadata": {"name": "other", "version": "9.9.9"}}}), "") \
            if argv[1] == "upgrade" and "--dry-run" in argv else wrong(argv)
        rc, out = H.go(w10, "empty", *GO)
        c("falsifier: a dry run of a chart this tool did not build -> exit 1, no real upgrade", rc == 1 and not H.upgrades(True), falsifier=True, detail=(rc, out))

        # ---- empty: the happy path, end to end
        w = H.world()
        rk, _ = H.go(w, "keep", "--expect", "9")
        rv, _ = H.go(w, "verify", "--expect", "9")
        rd, outd = H.go(w, "empty", *GO, "--dry-run-only")
        c("empty --dry-run-only: shows the dry run, makes no real upgrade, release untouched",
          rd == 0 and not H.upgrades(True) and w.releases[(NS, REL)]["rev"] == 7 and "DRY RUN" in outd, detail=(rd, outd))
        del CALLS[:]
        re_, oute = H.go(w, "empty", *GO)
        c("END TO END: keep -> verify -> empty -> verify --emptied: exit 0, 1 real upgrade, manifest 0, 9 of 9 intact, revision 8",
          (rk, rv, re_) == (0, 0, 0) and len(H.upgrades(True)) == 1 and parse_manifest(w.releases[(NS, REL)]["manifest"], NS)[0] == []
          and len(w.objs) == 9 and w.releases[(NS, REL)]["rev"] == 8 and "the release holds nothing" in oute, detail=(rk, rv, re_, oute))
        order = [("dry" if "--dry-run" in x else "real") for x in CALLS if x[0] == "helm" and x[1] == "upgrade"]
        c("the dry run happens BEFORE the real upgrade", order == ["dry", "real"], detail=order)
        rc, out = H.go(w, "verify", "--emptied", "--expect", "9")
        c("verify --emptied afterwards: exit 0", rc == 0, detail=(rc, out))
        all_calls += CALLS

        # ---- the post-verification must be able to FAIL
        w = H.world(noop_upgrade=True); H.go(w, "keep")
        rc, out = H.go(w, "empty", *GO)
        c("falsifier: upgrade that leaves the manifest listing 9 objects is a FAILURE (exit 1), not success",
          rc == 1 and "STILL lists 9" in out, falsifier=True, detail=(rc, out))
        w = H.world(ignore_keep=True); H.go(w, "keep")
        rc, out = H.go(w, "empty", *GO)
        c("falsifier: a helm that ignores keep deletes objects -> exit 1 naming every GONE object",
          rc == 1 and out.count("GONE:") == 9 and "0 of 9" in out, falsifier=True, detail=(rc, out))
        w = H.world(fail_upgrade=True); H.go(w, "keep")
        rc, out = H.go(w, "empty", *GO)
        c("falsifier: helm upgrade failing (rc 1) -> exit 1 and the state is read back, not assumed",
          rc == 1 and "State is UNKNOWN" in out, falsifier=True, detail=(rc, out))
        w = H.world(); H.go(w, "keep"); H.go(w, "empty", *GO)
        w.objs[("Role", "rbac.authorization.k8s.io", "cm-other", "other-ns")]["uid"] = "recreated"
        rc, out = H.go(w, "verify", "--emptied")
        c("falsifier: verify --emptied catches an object recreated (uid changed)", rc == 1 and "RECREATED" in out, falsifier=True, detail=(rc, out))
        w = H.world(); H.go(w, "keep"); H.go(w, "empty", *GO)
        w.objs[("Role", "rbac.authorization.k8s.io", "cm-other", "other-ns")]["ann"][OWNER_KEYS[1]] = "someone-else"
        rc, out = H.go(w, "verify", "--emptied")
        c("falsifier: verify --emptied catches changed owner metadata", rc == 1 and "OWNER CHANGED" in out, falsifier=True, detail=(rc, out))
        w = H.world(); H.go(w, "keep")
        rc, out = H.go(w, "verify", "--emptied")
        c("falsifier: verify --emptied BEFORE any upgrade (revision not advanced, 9 still listed) -> exit 1",
          rc == 1 and "not past" in out and "STILL lists" in out, falsifier=True, detail=(rc, out))
        w = H.world(); H.go(w, "keep"); H.go(w, "empty", *GO); w.f["get_error"] = {"cm-sa"}
        rc, out = H.go(w, "verify", "--emptied")
        c("falsifier: a kubectl read that errors during verify --emptied -> exit 3, not a pass", rc == 3, falsifier=True, detail=(rc, out))

        # ---- strip
        w = H.world(); w.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-cainjector", "")]["ann"][KEEP_KEY] = KEEP_VAL
        H.go(w, "keep")
        rc, out = H.go(w, "strip")
        c("falsifier: strip while the manifest still lists objects -> exit 1, nothing stripped", rc == 1 and w.keeps() == 9, falsifier=True, detail=(rc, out))
        H.go(w, "empty", *GO)
        rc, out = H.go(w, "strip")
        c("strip after emptying removes the 8 annotations the tool added and LEAVES the pre-existing one",
          rc == 0 and w.keeps() == 1 and "left alone (had keep BEFORE" in out, detail=(rc, w.keeps(), out))
        w.f["absent"] = True
        w2 = w
        w2.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-approve:cert-manager-io", "")]["ann"][KEEP_KEY] = KEEP_VAL
        rc, out = H.go(w2, "strip")
        c("strip after the release is retired (helm: not found) is allowed", rc == 0 and "is gone" in out, detail=(rc, out))
        w2.f["absent"] = False; w2.f["status_error"] = True
        w2.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-approve:cert-manager-io", "")]["ann"][KEEP_KEY] = KEEP_VAL
        rc, out = H.go(w2, "strip")
        c("falsifier: strip when helm is merely UNREACHABLE (not 'not found') -> exit 3, nothing stripped",
          rc == 3 and w2.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-approve:cert-manager-io", "")]["ann"].get(KEEP_KEY) == KEEP_VAL,
          falsifier=True, detail=(rc, out))
        all_calls += CALLS

        # ---- mutation: each guard, disabled, must let its falsifier through (the test CAN see the failure)
        def mutated(name, patch, scenario):
            real = globals()[name]
            globals()[name] = patch
            try:
                return scenario()
            finally:
                globals()[name] = real

        def sc_nokeep():
            w = H.world(); H.go(w, "keep")
            w.objs[("ClusterRole", "rbac.authorization.k8s.io", "cm-approve:cert-manager-io", "")]["ann"].pop(KEEP_KEY)
            H.go(w, "empty", *GO)
            return bool(H.upgrades(True)) and len(w.objs) == 8
        c("mutation: with guard_all_keep disabled the no-keep scenario DELETES an object (so that falsifier is real)",
          mutated("guard_all_keep", lambda pairs: None, sc_nokeep), falsifier=True)

        def sc_expect():
            w = H.world(); H.go(w, "keep")
            H.go(w, "empty", "--expect", "8", "--confirm", "GO")
            return bool(H.upgrades(True))
        c("mutation: with guard_expect disabled a wrong --expect proceeds to the upgrade",
          mutated("guard_expect", lambda *a, **k: None, sc_expect), falsifier=True)

        def sc_render():
            w = H.world(render_extra="apiVersion: v1\nkind: ConfigMap\nmetadata: {name: stray, namespace: x}\n"); H.go(w, "keep")
            H.go(w, "empty", *GO)
            return bool(H.upgrades(True))
        c("mutation: with guard_zero_objects disabled a chart rendering a stray object IS upgraded to",
          mutated("guard_zero_objects", lambda *a, **k: None, sc_render), falsifier=True)

        # ---- global invariants over every subprocess the whole self-test caused
        all_calls += CALLS
        verbs = {(x[0],) + (_verb(x) or ())[:1] for x in all_calls}
        c("no argv in the whole self-test used a verb outside the allow-list (%d calls; verbs: %s)"
          % (len(all_calls), sorted("/".join(v) for v in verbs)),
          all(_verb(x) and any(_verb(x)[:len(a)] == a for a in ALLOWED[x[0]]) for x in all_calls))
        c("no argv in the whole self-test contains the word uninstall, delete or del",
          not any(t in ("uninstall", "delete", "del", "un") for x in all_calls for t in x))
        src = open(__file__).read()
        sites = sum(src.count(t) for t in ("subprocess" + ".run(", "subprocess" + ".Popen(", "subprocess" + ".call(",
                                           "subprocess" + ".check_", "os" + ".system(", "os" + ".popen("))
        c("the source has exactly one process-spawning call site (the default runner), so every exec "
          "passes the run() allow-list", sites == 1, detail=sites)
    finally:
        _runner = saved
    print("empty-release self-test: %s -- %d cases, %d falsifiers, %d failure(s)"
          % ("OK" if not H.bad else "FAILED", H.n, H.fals, H.bad))
    return 1 if H.bad else 0


if __name__ == "__main__":
    sys.exit(main())
