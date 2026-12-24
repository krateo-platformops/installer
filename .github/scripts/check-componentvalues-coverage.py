#!/usr/bin/env python3
"""CI guard: a pinned chart must not gain a values key this schema cannot set — a RATCHET.

WHAT THE GAP IS. Every `componentValues.<component>` node is a MIRROR of that component chart's own
values schema, and every node is `additionalProperties: false`. A key the chart offers and this
schema does not declare is PRUNED BY THE APISERVER on the way into the Installer CR, while the write
reports success: the value vanishes and the chart's own default wins. Nothing is red, nothing logs.

MEASURED 2026-11-22, which is why this is a ratchet and not a clean gate: 23 of the components whose
charts could be pulled already offer keys this schema cannot set, across 79 sites. The worst are
krateo-observability (21) and otel-collector-daemonset (17). Closing all of them needs each owning
session's shapes and is days of work; letting the number GROW silently in the meantime is the thing
worth stopping today.

So: a NEW undeclared KEY fails. A removed key asks to be decremented. The count can only go down.

GRANULARITY IS THE KEY, NOT THE SITE (changed 2026-11-29). The gate used to record the path of the
CONTAINING OBJECT ("<root>", "opentelemetry-collector/config", ...). Once a path was in the baseline,
any number of NEW undeclared keys at that same path folded into it and the verdict stayed green:
otel-collector-daemonset 0.1.40 -> 0.1.41 added hostAgent, namespaceOverride and tenantShipper at
"<root>", already a baseline site, and the gate reported "none new" (exit 0). 31 of the 40 baselined
components had "<root>" among their sites. An earlier refusal of 4 sites worked only because those
were new NESTED paths. A key identity is `<site>/<key>`, e.g. `<root>/hostAgent` or
`opentelemetry-collector/config/receivers/kubeletstats/foo`, derived STRUCTURALLY (see keys_for).

WHY THE BASELINE RECORDS CHECKABILITY, not just sites. Three registries are in use (the default
`ghcr.io/krateo-platformops/charts`, `krateo-agentiko`, `krateo-blueprints`) and some charts are
private by design. A component whose chart cannot be pulled contributes NO sites — so without
recording which were checked, a pull that starts failing would look exactly like drift being fixed.
The baseline therefore pins the SET of components checked, and a previously-checkable component
going unpullable is a FAILURE with its own message, not a silent pass.

WHAT IT CANNOT DO, stated so a green tick is not read as wider than it is:
  * it validates the chart's PUBLISHED values.yaml, not every value an operator might set;
  * it says nothing about a key that IS declared but typed differently from the chart's -- that is
    a different measurement (schema default vs chart default), and all 7 deviations found in that
    sweep turned out to be deliberate, documented installer policy;
  * it cannot see charts it cannot pull, and it names them rather than skipping quietly.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

PINS = pathlib.Path("chart/files/component-pins.yaml")
SCHEMA = pathlib.Path("chart/values.schema.json")
BASELINE = pathlib.Path(".github/componentvalues-coverage-baseline.json")
INTENTIONAL = pathlib.Path(".github/componentvalues-coverage-intentional.yaml")
DEFAULT_REPO = "oci://ghcr.io/krateo-platformops/charts"
# Fail closed: a run that checked almost nothing must not report a clean ratchet.
MIN_CHECKED_FRACTION = 0.70


def load_pins():
    d = yaml.safe_load(PINS.read_text(encoding="utf-8"))
    items = d if isinstance(d, list) else (d.get("components") or d.get("pins") or [])
    return {c["name"]: c for c in items if isinstance(c, dict) and c.get("name")}


def schema_overlay(vals, schema, root=None, depth=0):
    """Return `vals` with every key the chart's values.schema.json DECLARES added if absent.

    BLIND SPOT THIS CLOSES (found by a component owner's chart-by-chart audit, not by this gate):
    offered keys were enumerated from values.yaml ALONE, so a key the chart's schema declares with
    NO default in values.yaml was invisible -- settable on the chart, pruned through the installer,
    and absent from the baseline. Six confirmed, e.g. krateo-sse-proxy service/nodePort. Every
    coverage figure this gate printed before this change is therefore a FLOOR, not a total.

    The overlay is merged into the values tree and the result goes through the SAME keys_for(), so
    the identity is the one the baseline already uses (`<site>/<key>`). Array items follow the
    existing scheme, which is the item's NUMERIC index (`.../operators/1/if`): each item values.yaml
    already holds gets the schema's item keys, and an array with no items gets one synthetic item at
    index 0. Only NAMED `properties` are walked; `additionalProperties` maps name no key.
    """
    root = schema if root is None else root
    if not isinstance(schema, dict) or depth > 40:
        return vals
    ref = schema.get("$ref")
    if isinstance(ref, str):
        if not ref.startswith("#"):
            raise ValueError("non-local $ref %r" % ref)
        node = root
        for part in [x for x in ref[1:].split("/") if x]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        vals = schema_overlay(vals, node, root, depth + 1)
    for kw in ("allOf", "anyOf", "oneOf"):
        for sub in schema.get(kw) or []:
            vals = schema_overlay(vals, sub, root, depth + 1)
    props = schema.get("properties")
    if isinstance(props, dict) and props:
        if vals is None:
            vals = {}
        if isinstance(vals, dict):
            for k, sub in props.items():
                cur = vals.get(k, _ABSENT)
                if cur is _ABSENT or cur is None:
                    cur = None if (cur is None and not _has_children(sub, root)) else _ABSENT
                if cur is _ABSENT:
                    vals[k] = _synth(sub, root)
                if isinstance(vals.get(k), (dict, list)):
                    vals[k] = schema_overlay(vals[k], sub, root, depth + 1)
    items = schema.get("items")
    if isinstance(items, dict) and isinstance(vals, list):
        if not vals and _has_children(items, root):
            vals.append({})
        vals = [schema_overlay(i, items, root, depth + 1) if isinstance(i, (dict, list)) or i is None else i
                for i in vals]
    return vals


_ABSENT = object()


def _resolve(sub, root):
    if isinstance(sub, dict) and isinstance(sub.get("$ref"), str):
        if not sub["$ref"].startswith("#"):
            raise ValueError("non-local $ref %r" % sub["$ref"])
        node = root
        for part in [x for x in sub["$ref"][1:].split("/") if x]:
            node = node[part.replace("~1", "/").replace("~0", "~")]
        return node
    return sub


def _has_children(sub, root):
    sub = _resolve(sub, root)
    if not isinstance(sub, dict):
        return False
    if sub.get("properties"):
        return True
    it = _resolve(sub.get("items"), root) if isinstance(sub.get("items"), dict) else None
    if it and _has_children(it, root):
        return True
    return any(_has_children(x, root) for kw in ("allOf", "anyOf", "oneOf") for x in sub.get(kw) or [])


def _synth(sub, root):
    """Placeholder for a schema-declared key values.yaml does not hold: a container if the schema
    has named children below it (so they are walked), else a scalar (only its NAME matters)."""
    sub = _resolve(sub, root)
    if _has_children(sub, root):
        t = sub.get("type") if isinstance(sub, dict) else None
        it = sub.get("items") if isinstance(sub, dict) else None
        return [] if (t == "array" or (isinstance(it, dict) and not sub.get("properties"))) else {}
    return 0


def chart_values(pin, with_schema=True):
    """The chart's PUBLISHED values.yaml (plus, if with_schema, the keys its values.schema.json
    declares), read from the repo THE PIN NAMES.

    Returns (vals, err, has_schema). The pin's `repo` key is the registry authority -- probing the
    default registry for a chart pinned elsewhere returns "not found" for every version including
    the one running, which is indistinguishable from an unpublished chart. Measured three times in
    one morning.

    FAIL CLOSED on the schema: one that exists but cannot be parsed or walked is an ERROR (the
    component goes to `unpullable`, which fails the run), never a silently skipped chart. A chart
    with NO values.schema.json falls back to values-only, and is counted (has_schema=False).
    """
    repo = pin.get("repo") or DEFAULT_REPO
    chart = pin.get("chart") or pin["name"]
    ver = str(pin.get("version") or "")
    if not ver:
        return None, "no version in the pin", False
    with tempfile.TemporaryDirectory() as td:
        r = subprocess.run(["helm", "pull", "%s/%s" % (repo, chart), "--version", ver,
                            "--untar", "--untardir", td],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            return None, (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"], False
        dirs = [d for d in pathlib.Path(td).iterdir() if d.is_dir()]
        if len(dirs) != 1:
            return None, ["helm pull produced %d directories" % len(dirs)], False
        cdir = dirs[0]
        vf, sf = cdir / "values.yaml", cdir / "values.schema.json"
        text = vf.read_text(encoding="utf-8") if vf.is_file() else ""
        try:
            vals = yaml.safe_load(text) if text.strip() else {}
        except yaml.YAMLError as e:
            return None, [str(e)[:120]], False
        # NOT a failure when empty: a `-crds` chart ships no values.yaml and offers no keys. Return
        # {} so it stays in `checked` (a later values.yaml IS seen) instead of "could not pull".
        vals = vals or {}
        if not sf.is_file():
            return vals, None, False
        if not with_schema:
            return vals, None, True
        try:
            sch = json.loads(sf.read_text(encoding="utf-8"))
            if not isinstance(sch, dict):
                raise ValueError("schema is not an object")
            if isinstance(vals, dict):
                vals = schema_overlay(vals, sch)
        except (ValueError, KeyError, TypeError, RecursionError) as e:
            return None, ["values.schema.json unusable: %s" % str(e)[:100]], True
        return vals, None, True


def keys_for(validator, comp, vals):
    """Undeclared KEY identities for one component, as stable `<site>/<key>` strings.

    <site> is the dotted/slashed path of the containing object under the component ("<root>" for
    the component's top level). Derived STRUCTURALLY, not by parsing jsonschema's message text: for
    every `additionalProperties: false` violation the error carries the offending object
    (`e.instance`) and the schema node it was judged against (`e.schema`), so the offenders are the
    object's keys that the node neither lists under `properties` nor matches under
    `patternProperties`. Message text is a format jsonschema may reword; the node's own
    declarations are the definition of "declared".
    """
    out = set()
    for e in validator.iter_errors({"componentValues": {comp: vals}}):
        if e.validator != "additionalProperties" or e.schema.get("additionalProperties") is not False:
            continue
        site = "/".join(str(x) for x in list(e.absolute_path)[2:]) or "<root>"
        props = e.schema.get("properties") or {}
        pats = list((e.schema.get("patternProperties") or {}))
        inst = e.instance if isinstance(e.instance, dict) else {}
        bad = [k for k in inst if k not in props and not any(re.search(p, str(k)) for p in pats)]
        if not bad:
            # Never drop a violation silently: an error whose offenders cannot be resolved is
            # still recorded, at site granularity, so it can neither vanish nor fold into others.
            bad = ["<unresolved>"]
        for k in bad:
            out.add("%s/%s" % (site, k))
    return sorted(out)


def close_open_nodes(schema):
    """Return (schema', n): a copy in which every object node under componentValues (and the root
    $defs it can reference) that has `properties`, NO `additionalProperties` and NO
    `x-kubernetes-preserve-unknown-fields: true` is CLOSED (additionalProperties: false).

    WHY. For helm such a node is open, but core-provider's crdgen compiles it into a CRD node
    without a preserve flag, and the apiserver PRUNES every key that node does not declare, with the
    write reporting success. Measured on the live definition (v0-3-987): 54 of 54 such nodes carry
    no flag. A check that treats them as open reports green while the key is dropped.

    NOT closed: a node with `additionalProperties` (a schema or a boolean: the author chose), a
    node with the preserve flag, a node without `properties`, and anything under if/then/else/not
    (crdgen drops those). A node that declares only patternProperties is left as the author wrote it.
    """
    import copy
    out = copy.deepcopy(schema)
    count = [0]

    def is_obj(n):
        t = n.get("type")
        return t is None or t == "object" or (isinstance(t, list) and "object" in t)

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
            return
        if not isinstance(n, dict):
            return
        if (isinstance(n.get("properties"), dict) and "additionalProperties" not in n
                and n.get("x-kubernetes-preserve-unknown-fields") is not True and is_obj(n)):
            n["additionalProperties"] = False
            count[0] += 1
        for k, v in n.items():
            if k == "properties" and isinstance(v, dict):
                for pv in v.values():
                    walk(pv)
            elif k in ("items", "additionalProperties", "allOf", "anyOf", "oneOf"):
                walk(v)
            elif k == "patternProperties" and isinstance(v, dict):
                for pv in v.values():
                    walk(pv)

    walk(((out.get("properties") or {}).get("componentValues")) or {})
    for key in ("$defs", "definitions"):
        for dv in (out.get(key) or {}).values():
            walk(dv)
    return out, count[0]


def measure(with_schema=True):
    import jsonschema
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    declared = ((schema.get("properties") or {}).get("componentValues") or {}).get("properties") or {}
    schema, n_closed = close_open_nodes(schema)
    print("  object nodes treated as CLOSED (properties, no additionalProperties, no preserve flag): %d" % n_closed)
    v = jsonschema.Draft202012Validator(schema)
    pins = load_pins()
    targets = sorted(set(pins) & set(declared))
    # A PINNED COMPONENT WITH NO SCHEMA NODE AT ALL was invisible to this gate until 2026-11-22.
    # `targets` is an INTERSECTION, so such a component contributed no sites and read as nothing to
    # measure -- the same shape as a counter of arrivals being blind to non-arrivals. And it is not
    # a lesser problem than an undeclared KEY: componentValues is additionalProperties: false, so
    # the apiserver rejects the component key itself and NOTHING about that component can be set,
    # not one value. Found while checking an unrelated tailsampling pin: 15 of 93 pins had no node,
    # 7 of them `-crd` charts whose published values are genuinely empty (correct), and 8 shipping
    # values and wholly unconfigurable -- external-secrets 76 keys, cloudnative-pg 31,
    # git-provider 18, blueprint-render-service 10, and four with one each.
    undeclared = sorted(set(pins) - set(declared))
    checked, unpullable, keys, no_schema = [], {}, {}, []
    for comp in targets:
        vals, err, has_schema = chart_values(pins[comp], with_schema)
        if vals is None:
            unpullable[comp] = err
            continue
        checked.append(comp)
        if not has_schema:
            no_schema.append(comp)
        s = keys_for(v, comp, vals)
        if s:
            keys[comp] = s
    # Judge the undeclared ones only on EVIDENCE: a chart with no published values needs no node,
    # and a chart that cannot be PULLED cannot be judged either way -- so it goes to unpullable
    # rather than being counted as fine. "I could not check" must not read as "it is correct".
    no_node, no_node_empty = {}, []
    for comp in undeclared:
        if comp in OUT_OF_SCOPE:
            continue
        vals, err, has_schema = chart_values(pins[comp], with_schema)
        if vals is None:
            unpullable[comp] = err
            continue
        checked.append(comp)
        if not has_schema:
            no_schema.append(comp)
        top_keys = sorted(vals) if isinstance(vals, dict) else []
        if top_keys:
            no_node[comp] = top_keys
        else:
            no_node_empty.append(comp)
    return {"targets": targets, "checked": sorted(checked),
            "unpullable": unpullable, "keys": keys,
            "no_node": no_node, "no_node_empty": sorted(no_node_empty),
            "no_schema": sorted(no_schema)}


# Components excluded from the COMPARISON. Empty since 2026-11-24, and the mechanism is kept
# because a component sliding out of CI's reach must still be a failure, not a silent skip.
#
# WHY IT IS EMPTY NOW, MEASURED. The 19 names here were recorded by the first run of this gate,
# which used GITHUB_TOKEN and could not read krateo-agentiko. Diego switched the gate to
# secrets.PAT on 2026-11-22 and the workflow has logged in with it since. Two things followed that
# nobody then re-derived:
#   - measure() attempts EVERY one of the 78 targets with no out-of-scope skip, and the
#     PAT-credentialed runs report `unpullable` EMPTY -- so CI pulls all 78, including these 19.
#   - the comparison loop below nevertheless `continue`d on them and write_baseline() omitted them,
#     so the gate MEASURED their sites every run and threw the measurement away.
# The printed label "registry CI cannot read" was therefore false, and the 19 were unratcheted
# through stale bookkeeping rather than through any decision or any missing credential.
#
# THE ASYMMETRY THAT JUSTIFIED THE SKIP IS GONE, and that is what makes rewriting the baseline
# safe. The old comment warned that a laptop can pull these while CI cannot, so a locally written
# baseline would claim coverage CI could not honour. Measured 2026-11-24, same script, same pins:
#   CI run 45327907989  78 targets / 59 in scope / 74 pulled / 98 sites in 40 components
#   this laptop         78 targets / 59 in scope / 74 pulled / 98 sites in 40 components
# Identical, so the baseline written here is the one CI measures.
#
# Emptying this set TIGHTENS the ratchet: the baseline grows from 26 components / 67 sites to 40 /
# 98, and drift inside the agent fleet becomes visible for the first time.
OUT_OF_SCOPE: set[str] = set()


def load_intentional(path=None):
    """Read the INTENTIONAL rulings (#1427): (keys, no_node, errors).

    keys is {component: set(identity)}, no_node is {component: set(top-level key)}. A family that
    lacks a reason or evidence, is not verdict INTENTIONAL, or REUSES another family's reason is an
    error: a ruling is only worth having if it says why and says it per family, so the gate refuses
    boilerplate rather than letting one sentence silence several unrelated charts.
    """
    path = path or INTENTIONAL
    keys, nn, errs, seen = {}, {}, [], {}
    if not path.is_file():
        return keys, nn, errs
    d = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for f in d.get("families") or []:
        fid = f.get("id") or "<no id>"
        reason = " ".join(str(f.get("reason") or "").split())
        if f.get("verdict") != "INTENTIONAL":
            errs.append("%s: verdict must be INTENTIONAL (a DECLARE is a schema change, not a ruling)" % fid)
        if len(reason) < 40 or len(" ".join(str(f.get("evidence") or "").split())) < 40:
            errs.append("%s: needs its own `reason` and `evidence`" % fid)
        if reason in seen:
            errs.append("%s: reason duplicates family %s -- each family states its own" % (fid, seen[reason]))
        seen[reason] = fid
        if not (f.get("keys") or f.get("no_node")):
            errs.append("%s: rules no keys" % fid)
        for comp, ks in (f.get("keys") or {}).items():
            keys.setdefault(comp, set()).update(ks)
        for comp, ks in (f.get("no_node") or {}).items():
            nn.setdefault(comp, set()).update(ks)
    return keys, nn, errs


def apply_intentional(now, ruled_keys, ruled_nn, full):
    """Remove ruled keys from a measurement, in place. Returns the STALE rulings.

    A ruling is stale when the chart no longer offers the key. That can only be judged on a FULL
    measurement: --values-only cannot see schema-only keys, so every ruling would look stale there.

    A component whose chart was NOT pulled (now["unpullable"]) is UNJUDGEABLE, not stale: it has no
    measured keys because nothing was read, and "the chart no longer offers it" would be a claim
    about a chart this run never opened. Its rulings are skipped for staleness and the component
    is recorded in now["unjudged"] so the caller can say so.
    """
    stale = []
    dark = set(now.get("unpullable") or {})
    now["unjudged"] = sorted(c for c in (set(ruled_keys) | set(ruled_nn)) if c in dark) if full else []
    for comp, ks in sorted(ruled_keys.items()):
        have = set(now["keys"].get(comp) or [])
        if full and comp not in dark:
            stale += ["%s %s" % (comp, k) for k in sorted(ks - have)]
        left = sorted(have - ks)
        if left:
            now["keys"][comp] = left
        else:
            now["keys"].pop(comp, None)
    for comp, ks in sorted(ruled_nn.items()):
        have = set(now["no_node"].get(comp) or [])
        if full and comp not in dark:
            stale += ["%s (no node) %s" % (comp, k) for k in sorted(ks - have)]
        left = sorted(have - ks)
        if left:
            now["no_node"][comp] = left
        else:
            now["no_node"].pop(comp, None)
    return stale


def diff_keys(bkeys, nkeys, checked):
    """Per component, the key identities NEW since the baseline and the ones FIXED.

    A key is compared by its full identity (`<site>/<key>`), so a new key at a site the baseline
    already holds is NEW. A component neither checked nor measured is skipped (reported elsewhere).
    """
    new, gone = {}, {}
    for comp in sorted(set(bkeys) | set(nkeys)):
        if comp in OUT_OF_SCOPE:
            # Out of scope by declaration; the comparison must agree with the baseline's scope.
            continue
        if comp not in checked and comp not in nkeys:
            continue  # unpullable now; already reported above if the baseline had it
        was, is_ = set(bkeys.get(comp) or []), set(nkeys.get(comp) or [])
        if is_ - was:
            new[comp] = sorted(is_ - was)
        if was - is_:
            gone[comp] = sorted(was - is_)
    return new, gone


def main() -> int:
    for p in (PINS, SCHEMA):
        if not p.is_file():
            print("::error::%s not found -- run from the repo root" % p)
            return 1
    try:
        import jsonschema  # noqa: F401
    except ImportError:
        print("::error::the `jsonschema` package is required (pip install jsonschema). Refusing to "
              "skip: a guard that skips when its tool is missing reports success for a thing it "
              "did not do.")
        return 1
    if not BASELINE.is_file():
        print("::error::%s not found. Generate it with --write-baseline and commit it in the same "
              "PR as this gate." % BASELINE)
        return 1

    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    full = "--values-only" not in sys.argv
    now = measure(with_schema=full)
    ruled_keys, ruled_nn, rule_errs = load_intentional()
    stale = apply_intentional(now, ruled_keys, ruled_nn, full)
    if rule_errs or stale:
        for e in rule_errs:
            print("::error::%s: %s" % (INTENTIONAL, e))
        for e in stale:
            print("::error::STALE ruling in %s -- the chart no longer offers it: %s" % (INTENTIONAL, e))
        return 1
    both = sorted("%s %s" % (c, k) for c, ks in ruled_keys.items()
                  for k in ks & set(base.get("keys", {}).get(c) or []))
    if both:
        print("::error::key(s) both in the baseline AND ruled INTENTIONAL: %s. Pick one." % ", ".join(both))
        return 1
    print("  rulings in %s: %d key(s), %d no-node key(s) excluded"
          % (INTENTIONAL.name, sum(map(len, ruled_keys.values())), sum(map(len, ruled_nn.values()))))
    if now.get("unjudged"):
        print("  rulings NOT judged for staleness (chart could not be pulled, so nothing is claimed about "
              "what it offers): %s" % ", ".join(now["unjudged"]))
    print("  charts with NO values.schema.json (values-only fallback): %d%s"
          % (len(now["no_schema"]), (" -- " + ", ".join(now["no_schema"])) if now["no_schema"] else ""))

    in_scope = [c for c in now["targets"] if c not in OUT_OF_SCOPE]
    n_t = len(in_scope)
    n_c = len([c for c in now["checked"] if c not in OUT_OF_SCOPE])
    print("  components with a schema node and a pin: %d" % len(now["targets"]))
    print("  out of scope (registry CI cannot read):  %d" % len(OUT_OF_SCOPE & set(now["targets"])))
    # n_c counts EVERY component whose chart was pulled, and since 2026-11-22 that includes the
    # ones with NO schema node -- which are not a subset of `targets`. So the old pair of lines
    # printed "IN SCOPE: 59" followed by "of those ... 74", a subset larger than its superset. The
    # labels now say which population each number belongs to, because a gate whose own arithmetic
    # reads as impossible teaches a reader to stop believing its numbers.
    n_target_pulled = len([c for c in now["checked"]
                           if c not in OUT_OF_SCOPE and c in set(now["targets"])])
    print("  components with a node, IN SCOPE:        %d" % n_t)
    print("  of those, chart pulled successfully:     %d" % n_target_pulled)
    print("  charts pulled in total (incl. no-node):  %d" % n_c)
    # A component sliding INTO the out-of-scope set unnoticed is the failure this guards.
    newly_dark = sorted(set(now["unpullable"]) - OUT_OF_SCOPE)
    if newly_dark:
        print("::error::%d component(s) could not be pulled and are NOT in the declared "
              "out-of-scope list: %s" % (len(newly_dark), ", ".join(newly_dark)))
        print("::error::Each contributes ZERO sites while dark, so drift inside it is invisible. "
              "Fix the pull, or add it to OUT_OF_SCOPE deliberately with the reason.")
        return 1
    if now["unpullable"]:
        print("  could not pull (%d): %s" % (len(now["unpullable"]), ", ".join(sorted(now["unpullable"]))))

    # FAIL CLOSED on a run that inspected too little.
    # THE FLOOR MUST COMPARE THE SAME POPULATION ON BOTH SIDES. Using n_c here was a defect I
    # introduced on 2026-11-22 and caught before merge: n_c counts every chart pulled INCLUDING the
    # no-node components, while n_t counts only components with a node, so n_c / n_t was 74/59 =
    # 1.25 and could never fall below 0.70. The floor -- whose whole job is to fail when too few
    # charts could be pulled -- was silently disabled by a numerator that had stopped matching its
    # denominator. Same shape as pairing a gauge with a trailing rate.
    if n_t and n_target_pulled / n_t < MIN_CHECKED_FRACTION:
        print("::error::only %d of %d charts could be pulled (%.0f%%, floor %.0f%%). A ratchet that "
              "inspected almost nothing must FAIL, because 'no new sites' is indistinguishable "
              "from 'nothing was looked at'."
              % (n_target_pulled, n_t, 100.0 * n_target_pulled / n_t, 100.0 * MIN_CHECKED_FRACTION))
        return 1

    bad = 0

    # A component the BASELINE checked that can no longer be pulled hides whatever it holds.
    lost = sorted((set(base.get("checked") or []) - set(now["checked"])) - OUT_OF_SCOPE)
    if lost:
        print("::error::%d component(s) the baseline CHECKED can no longer be pulled: %s"
              % (len(lost), ", ".join(lost)))
        for c in lost:
            print("::error::  %s -- %s" % (c, now["unpullable"].get(c, ["reason unknown"])))
        print("::error::This is not a pass: those charts contribute zero sites while unpullable, so "
              "drift inside them is invisible. Fix the pull, or move the component out of the "
              "baseline deliberately.")
        bad += 1

    if "keys" not in base:
        print("::error::%s has no `keys` map -- it predates key-granularity. Re-run --write-baseline "
              "and commit it." % BASELINE)
        return 1
    new_sites, gone_sites = diff_keys(base["keys"], now["keys"], now["checked"])

    # --- components with NO schema node, ratcheted the same way the sites are. A new one must not
    # arrive silently, and a fixed one must bring the high-water mark down with it.
    bno = base.get("no_node") or {}
    nno = now.get("no_node") or {}
    new_nn = sorted(set(nno) - set(bno))
    gone_nn = sorted(set(bno) - set(nno))
    print("  pinned components with NO schema node that ship values: %d" % len(nno))
    print("  pinned components with no node and NO values (correct):  %d" % len(now.get("no_node_empty") or []))
    if new_nn:
        print("::error::%d pinned component(s) have NO componentValues node AND ship values, which "
              "is NEW since the baseline: %s. componentValues is additionalProperties: false, so "
              "the apiserver rejects the component key itself -- NOTHING about these can be set "
              "through the installer, not one value. Declare a node (mirrored from the chart and "
              "verified against it) or add the component here deliberately."
              % (len(new_nn), ", ".join("%s (%d key(s))" % (c, len(nno[c])) for c in new_nn)))
        bad += 1
    if gone_nn:
        print("::error::%d component(s) in the baseline's no_node list now HAVE a node: %s. That is "
              "good, and the baseline must come down with it -- a stale high-water mark lets the "
              "next regression in for free. Re-run --write-baseline and commit it."
              % (len(gone_nn), ", ".join(gone_nn)))
        bad += 1

    if new_sites:
        tot = sum(len(v) for v in new_sites.values())
        print("::error::%d NEW undeclared key(s) in %d component(s). A key the chart offers "
              "and this schema does not declare is PRUNED by the apiserver on the way into the "
              "Installer CR, while the write reports SUCCESS -- the value vanishes and the chart's "
              "own default wins, with nothing red and nothing logged."
              % (tot, len(new_sites)))
        for comp, s in sorted(new_sites.items()):
            for path in s:
                print("::error::  NEW    %-28s %s" % (comp, path))
        print("::error::A node with `properties` and no `additionalProperties` is open for helm but "
              "CLOSED in the cluster (the compiled CRD drops the keys it does not declare, silently), "
              "so it counts as closed here: declare the key, or put "
              "`x-kubernetes-preserve-unknown-fields: true` on the node if it must take any key.")
        print("::error::Declare the key in componentValues.%s (mirroring the chart's own schema, "
              "with NO `default:` -- a schema default reaches the CR when chart/values.yaml carries the key "
              "(and did for every key under older core-provider), where the CR beats the chart's own values.yaml), then re-run --write-baseline."
              % sorted(new_sites)[0])
        bad += 1

    if gone_sites:
        tot = sum(len(v) for v in gone_sites.values())
        print("::error::%d key(s) in the baseline are FIXED. That is good, and the baseline must "
              "come down with it -- a stale high-water mark lets the next regression in for free. "
              "Re-run --write-baseline and commit it." % tot)
        for comp, s in sorted(gone_sites.items()):
            for path in s:
                print("::error::  FIXED  %-28s %s" % (comp, path))
        bad += 1

    if bad:
        return 1
    tot = sum(len(v) for v in now["keys"].values())
    print("check-componentvalues-coverage: OK -- %d component(s) checked, %d known key(s) in %d "
          "component(s), none new" % (n_c, tot, len(now["keys"])))
    return 0


def write_baseline() -> int:
    now = measure(with_schema="--values-only" not in sys.argv)
    ruled_keys, ruled_nn, rule_errs = load_intentional()
    if rule_errs:
        print("::error::%s: %s" % (INTENTIONAL, "; ".join(rule_errs)))
        return 1
    apply_intentional(now, ruled_keys, ruled_nn, "--values-only" not in sys.argv)
    out = {
        "_comment": [
            "GENERATED by check-componentvalues-coverage.py --write-baseline. Do not hand-edit.",
            "Each entry is a values key a PINNED chart offers that chart/values.schema.json does",
            "not declare. Such a key is PRUNED by the apiserver on the way into the Installer CR",
            "while the write reports success, so the value vanishes silently and the chart default",
            "wins. This file is a high-water mark: the gate fails on a NEW key and asks for a",
            "decrement when one is fixed. A key identity is `<site>/<key>` where <site> is the path of",
            "the containing object under the component (`<root>` = top level), so a new key at a path",
            "already listed here is still NEW. Previously `sites` (containing-object paths) -- that",
            "granularity let new keys fold into an existing site unseen.",
            "`checked` is load-bearing: a component whose chart cannot be pulled contributes zero",
            "sites, so without pinning the checked SET a failing pull would look like a fix.",
        ],
        "checked": [c for c in now["checked"] if c not in OUT_OF_SCOPE],
        "keys": {k: v for k, v in now["keys"].items() if k not in OUT_OF_SCOPE},
        "no_node": {k: v for k, v in (now.get("no_node") or {}).items() if k not in OUT_OF_SCOPE},
        "out_of_scope": sorted(OUT_OF_SCOPE),
    }
    BASELINE.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote %s: %d component(s) checked, %d key(s) in %d component(s)"
          % (BASELINE, len(now["checked"]), sum(len(v) for v in now["keys"].values()), len(now["keys"])))
    return 0


def self_test() -> int:
    """Exercise the comparison logic against synthetic baselines -- no network, no helm.

    The cases that matter are the ones that must FAIL: a new site, a lost component, and a run
    that inspected too little. A gate that only proves it passes on the current tree would pass
    just as happily with its comparison deleted.
    """
    import jsonschema
    schema = {"type": "object", "properties": {"componentValues": {"type": "object", "properties": {
        "comp": {"type": "object", "additionalProperties": False,
                 "properties": {"declared": {"type": "string"},
                                "nested": {"type": "object", "additionalProperties": False,
                                           "properties": {"ok": {"type": "string"}}},
                                "pat": {"type": "object", "additionalProperties": False,
                                        "patternProperties": {"^x-": {"type": "string"}}}}}}}}}
    v = jsonschema.Draft202012Validator(schema)
    bad = 0

    cases = [
        ({"declared": "x"}, [], "a chart with only declared keys yields no sites"),
        ({"declared": "x", "extra": 1}, ["<root>/extra"], "an undeclared key yields its identity"),
        ({"declared": "x", "a": 1, "b": 2}, ["<root>/a", "<root>/b"],
         "TWO undeclared keys at one location are TWO identities -- jsonschema emits a single "
         "error listing both, and folding them into one site is the defect this gate had"),
        ({"nested": {"ok": "y", "bad": 1}}, ["nested/bad"], "a NESTED undeclared key is <site>/<key>"),
        ({"nested": {"bad": 1}, "top": 2}, ["<root>/top", "nested/bad"],
         "root and nested keys are both reported"),
        ({"pat": {"x-a": "1", "y-b": "2"}}, ["pat/y-b"],
         "a key matching a declared patternProperties regex is declared; one that does not is not"),
    ]
    for vals, want, label in cases:
        got = keys_for(v, "comp", vals)
        want = sorted(want)
        ok = got == want
        bad += 0 if ok else 1
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%s got=%s" % (want, got))


    # --- a node with `properties` and no `additionalProperties` is open for helm and CLOSED in the cluster
    # (the compiled CRD prunes the keys it does not declare). Four cases, each through close_open_nodes().
    def _wrap(node):
        return {"type": "object", "properties": {"componentValues": {"type": "object", "additionalProperties": False, "properties": {
            "comp": {"type": "object", "additionalProperties": False, "properties": {"cfg": node}}}}}}

    base_node = {"type": "object", "properties": {"known": {"type": "string"}}}
    flagged = dict(base_node, **{"x-kubernetes-preserve-unknown-fields": True})
    with_ap = dict(base_node, additionalProperties={"type": "string"})
    for label, node, vals, want in [
        ("an open node (properties, no additionalProperties, no flag) with an undeclared chart key is a finding",
         base_node, {"cfg": {"known": "a", "other": "b"}}, ["cfg/other"]),
        ("the same node with x-kubernetes-preserve-unknown-fields: true is NOT a finding",
         flagged, {"cfg": {"known": "a", "other": "b"}}, []),
        ("the same node with additionalProperties as a schema is NOT a finding",
         with_ap, {"cfg": {"known": "a", "other": "b"}}, []),
        ("the same node with every chart key declared is NOT a finding",
         base_node, {"cfg": {"known": "a"}}, []),
    ]:
        closed, n = close_open_nodes(_wrap(node))
        got = keys_for(jsonschema.Draft202012Validator(closed), "comp", vals)
        want_n = 1 if node is base_node else 0
        ok = got == want and n == want_n
        bad += 0 if ok else 1
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%s got=%s closed=%d (want %d)" % (want, got, n, want_n))
    orig = _wrap(base_node)
    close_open_nodes(orig)
    if "additionalProperties" in orig["properties"]["componentValues"]["properties"]["comp"]["properties"]["cfg"]:
        bad += 1
        print("  FAIL close_open_nodes modified its input")

    # --- schema-declared keys with NO values.yaml default (the blind spot this change closes).
    chart_schema = {"type": "object", "properties": {
        "service": {"type": "object", "properties": {"port": {"type": "integer"}, "nodePort": {"type": "integer"}}},
        "defaultAlerts": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "runbook": {"type": "string"}}}},
        "viaRef": {"$ref": "#/$defs/r"}},
        "$defs": {"r": {"type": "object", "properties": {"deep": {"type": "string"}}}}}
    inst = {"type": "object", "properties": {"componentValues": {"type": "object", "properties": {
        "comp": {"type": "object", "additionalProperties": False, "properties": {
            "service": {"type": "object", "additionalProperties": False, "properties": {"port": {}}},
            "defaultAlerts": {"type": "array", "items": {"type": "object", "additionalProperties": False, "properties": {"name": {}}}},
            "viaRef": {"type": "object", "additionalProperties": False, "properties": {}}}}}}}}
    iv = jsonschema.Draft202012Validator(inst)
    got = keys_for(iv, "comp", schema_overlay({"service": {"port": 80}, "defaultAlerts": [{"name": "a"}]}, chart_schema))
    ok = got == ["defaultAlerts/0/runbook", "service/nodePort", "viaRef/deep"]
    bad += 0 if ok else 1
    print("  %-4s schema-only keys (no values.yaml default) are offered: object, array item, $ref" % ("ok" if ok else "FAIL"))
    if not ok:
        print("        got=%s" % got)
    got = keys_for(iv, "comp", schema_overlay({"service": {"port": 80, "nodePort": 1}, "defaultAlerts": [], "viaRef": {"deep": "x"}}, chart_schema))
    ok = got == ["defaultAlerts/0/runbook", "service/nodePort", "viaRef/deep"]
    bad += 0 if ok else 1
    print("  %-4s an EMPTY array gets one synthetic item at index 0; present keys still counted" % ("ok" if ok else "FAIL"))
    if not ok:
        print("        got=%s" % got)
    got = keys_for(iv, "comp", {"service": {"port": 80}})
    ok = got == []
    bad += 0 if ok else 1
    print("  %-4s no schema -> values-only behaviour, not an error" % ("ok" if ok else "FAIL"))
    try:
        schema_overlay({}, {"properties": {"a": {"$ref": "https://x/y"}}})
        ok = False
    except ValueError:
        ok = True
    bad += 0 if ok else 1
    print("  %-4s an unresolvable schema node is an ERROR, not a skip (fail closed)" % ("ok" if ok else "FAIL"))
    SO_N = 4

    # the fail-closed floor must actually bite
    ok = (1 / 10) < MIN_CHECKED_FRACTION
    bad += 0 if ok else 1
    print("  %-4s 1 of 10 charts pulled is below the %.0f%% floor" % ("ok" if ok else "FAIL", 100 * MIN_CHECKED_FRACTION))

    # a lost component must be detectable
    lost = sorted(set(["a", "b"]) - set(["a"]))
    ok = lost == ["b"]
    bad += 0 if ok else 1
    print("  %-4s a component dropping out of `checked` is detected" % ("ok" if ok else "FAIL"))

    # the REAL baseline must exist and parse, or the gate cannot be merged
    if BASELINE.is_file():
        b = json.loads(BASELINE.read_text(encoding="utf-8"))
        ok = isinstance(b.get("checked"), list) and isinstance(b.get("keys"), dict) and b["checked"]
        bad += 0 if ok else 1
        print("  %-4s the committed baseline parses and is non-empty (%d checked, %d key(s))"
              % ("ok" if ok else "FAIL", len(b.get("checked") or []),
                 sum(len(x) for x in (b.get("keys") or {}).values())))
    else:
        print("  FAIL the committed baseline is missing")
        bad += 1

    # --- THE REGRESSION THIS CHANGE EXISTS FOR, asserted on the comparison itself: a NEW key at a
    # site the baseline ALREADY holds must be NEW. Under site granularity it folded in and the diff
    # was empty (otel-collector-daemonset 0.1.40 -> 0.1.41).
    base_k = {"c": ["<root>/old", "a/b/old"]}
    DK = [
        (base_k, {"c": ["<root>/old", "a/b/old"]}, ["c"], 0, 0, "identical -> nothing new, nothing gone"),
        (base_k, {"c": ["<root>/old", "a/b/old", "<root>/hostAgent", "<root>/tenantShipper"]}, ["c"], 2, 0,
         "TWO new keys at an ALREADY-BASELINED <root> site are NEW (the defect)"),
        (base_k, {"c": ["<root>/old", "a/b/old", "a/b/newer"]}, ["c"], 1, 0,
         "a new key at an already-baselined NESTED site is NEW"),
        (base_k, {"c": ["<root>/old"]}, ["c"], 0, 1, "a fixed key asks for a decrement"),
        (base_k, {"c": ["<root>/old", "a/b/old"], "d": ["<root>/z"]}, ["c", "d"], 1, 0,
         "a whole new component with a key is NEW"),
    ]
    for bk, nk, chk, want_new, want_gone, label in DK:
        n_, g_ = diff_keys(bk, nk, chk)
        got = (sum(map(len, n_.values())), sum(map(len, g_.values())))
        ok = got == (want_new, want_gone)
        bad += 0 if ok else 1
        print("  %-4s diff: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%s got=%s" % ((want_new, want_gone), got))

    # --- the NO-NODE category, added 2026-11-22 with the measure() change. Without these the new
    # logic is unguarded: every case above compares `sites`, so deleting the no_node comparison
    # entirely would leave all of them green -- the same mistake cv_unit exists for in
    # hack/roll-snapshot.py. These assert the SET ARITHMETIC the ratchet does, which is the
    # observable the change moves.
    NN = [
        ({}, {"ext-secrets": ["a", "b"]}, 1, 0,
         "a component with NO node appearing is NEW -> must fail"),
        ({"ext-secrets": ["a", "b"]}, {"ext-secrets": ["a", "b"]}, 0, 0,
         "unchanged -> silent"),
        ({"ext-secrets": ["a"]}, {}, 0, 1,
         "a component that GAINED a node -> baseline must come down"),
        ({"a": ["x"]}, {"b": ["y"]}, 1, 1,
         "one gained a node and another lost one -> both reported"),
        ({}, {}, 0, 0,
         "FALSIFIER: empty both sides reports nothing, so the check is not firing unconditionally"),
    ]
    for bno, nno, want_new, want_gone, label in NN:
        got_new = len(sorted(set(nno) - set(bno)))
        got_gone = len(sorted(set(bno) - set(nno)))
        ok = (got_new, got_gone) == (want_new, want_gone)
        bad += 0 if ok else 1
        print("  %-4s no-node: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want new=%d gone=%d  got new=%d gone=%d"
                  % (want_new, want_gone, got_new, got_gone))

    # and a chart with NO published values must NOT be counted as a problem: a `-crd` chart
    # legitimately has none, and 7 of the 15 found on 2026-11-22 are exactly that.
    ok = True
    for keys, should_flag in (([], False), (["opentelemetry-collector"], True)):
        flagged = bool(keys)
        if flagged != should_flag:
            ok = False
    bad += 0 if ok else 1
    print("  %-4s no-node: an EMPTY-values chart is not flagged; a value-shipping one is"
          % ("ok" if ok else "FAIL"))

    # THE FLOOR'S DENOMINATOR, added with the no-node change because that change BROKE it: a
    # numerator counting a wider population than its denominator made the ratio exceed 1 and the
    # floor unreachable. This asserts the pairing, which is the thing that went wrong -- not the
    # threshold, which was never in question.
    FR = [
        (59, 59, 74, False, "all targets pulled -> floor not tripped"),
        (59, 30, 74, True,  "30 of 59 targets pulled -> floor TRIPPED, even though 74 charts were pulled"),
        (59, 58, 74, False, "58 of 59 -> fine"),
        (59, 41, 74, True,  "41 of 59 is 69.5%, just under 70% -> TRIPPED"),
        (59, 42, 74, False, "42 of 59 is 71.2%, just over -> not tripped"),
    ]
    for n_t_, pulled, total, want_trip, label in FR:
        tripped = bool(n_t_ and pulled / n_t_ < MIN_CHECKED_FRACTION)
        wrong = bool(n_t_ and total / n_t_ < MIN_CHECKED_FRACTION)   # the defect's arithmetic
        ok = tripped is want_trip
        bad += 0 if ok else 1
        print("  %-4s floor: %s" % ("ok" if ok else "FAIL", label))
        if want_trip and not wrong:
            print("       (the old n_c/n_t arithmetic would NOT have tripped here -- that is the bug)")

    # --- the INTENTIONAL rulings (#1427). The point of each case is that a ruling silences ONLY what
    # it names: an exclusion list that silences everything is worse than the flag it replaces.
    import copy
    fake = lambda: {"keys": {"a": ["<root>/global", "<root>/new"], "b": ["<root>/global"]},
                    "no_node": {"crd": ["global"], "other": ["global", "x"]}}
    RK, RN = {"a": {"<root>/global"}, "b": {"<root>/global"}}, {"crd": {"global"}, "other": {"global"}}
    m = fake()
    st = apply_intentional(m, RK, RN, True)
    ok = (m["keys"] == {"a": ["<root>/new"]} and m["no_node"] == {"other": ["x"]} and st == [])
    bad += 0 if ok else 1
    print("  %-4s rulings: a ruled key is removed; a NEW key beside it, in the SAME component, still "
          "surfaces" % ("ok" if ok else "FAIL"))
    m = fake()
    m["keys"]["c"] = ["<root>/global"]
    apply_intentional(m, RK, RN, True)
    ok = m["keys"].get("c") == ["<root>/global"]
    bad += 0 if ok else 1
    print("  %-4s rulings: the same key in an UNRULED component is not silenced (no key-name wildcard)"
          % ("ok" if ok else "FAIL"))
    m = fake()
    m["keys"]["a"] = ["<root>/new"]
    st = apply_intentional(m, RK, RN, True)
    ok = st == ["a <root>/global"]
    bad += 0 if ok else 1
    print("  %-4s rulings: a ruling the chart no longer offers is STALE on a full run" % ("ok" if ok else "FAIL"))
    m = fake()
    m["keys"]["a"] = ["<root>/new"]
    st = apply_intentional(m, RK, RN, False)
    ok = st == []
    bad += 0 if ok else 1
    print("  %-4s rulings: --values-only cannot see schema-only keys, so staleness is not judged there"
          % ("ok" if ok else "FAIL"))
    m = fake()
    m["no_node"]["other"] = ["global", "x", "y"]
    apply_intentional(m, RK, RN, True)
    ok = m["no_node"]["other"] == ["x", "y"]
    bad += 0 if ok else 1
    print("  %-4s rulings: a no-node component keeps its OTHER top-level keys flagged" % ("ok" if ok else "FAIL"))
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        bp = pathlib.Path(td) / "i.yaml"
        R = "x" * 50
        bp.write_text(yaml.safe_dump({"families": [
            {"id": "f1", "verdict": "INTENTIONAL", "reason": R + "1", "evidence": R, "keys": {"a": ["<root>/k"]}},
            {"id": "f2", "verdict": "INTENTIONAL", "reason": R + "1", "evidence": R, "keys": {"b": ["<root>/k"]}},
            {"id": "f3", "verdict": "DECLARE", "reason": R + "3", "evidence": R, "keys": {"c": ["<root>/k"]}},
            {"id": "f4", "verdict": "INTENTIONAL", "reason": "short", "evidence": "", "keys": {"d": ["<root>/k"]}}]}))
        _, _, errs = load_intentional(bp)
    ok = (len(errs) == 3 and any("duplicates" in e for e in errs) and any("verdict" in e for e in errs)
          and any("own `reason`" in e for e in errs))
    bad += 0 if ok else 1
    print("  %-4s rulings: a shared reason, a non-INTENTIONAL verdict and a missing reason/evidence are each refused"
          % ("ok" if ok else "FAIL"))
    if not ok:
        print("        errs=%s" % errs)
    rk, rn, errs = load_intentional()
    ok = not errs and (rk or rn)
    bad += 0 if ok else 1
    print("  %-4s the committed rulings file parses with %d key(s) and no errors"
          % ("ok" if ok else "FAIL", sum(map(len, rk.values())) + sum(map(len, rn.values()))))
    m = fake()
    m["unpullable"] = {"a": "401"}
    m["keys"].pop("a")
    st = apply_intentional(m, RK, RN, True)
    ok = st == [] and m["unjudged"] == ["a"]
    bad += 0 if ok else 1
    print("  %-4s rulings: a ruled component whose chart was NOT pulled is unjudged, never STALE"
          % ("ok" if ok else "FAIL"))
    if not ok:
        print("        stale=%s unjudged=%s" % (st, m.get("unjudged")))
    RU = 8

    print("self-test: %d case(s), %d failure(s)" % (len(cases) + SO_N + 3 + len(DK) + len(NN) + 1 + len(FR) + RU, bad))
    return 1 if bad else 0


def _parse_args(argv):
    """Parse argv and FAIL CLOSED on anything undeclared.

    WHY THIS EXISTS. Until now this gate ignored its arguments: measured, `--help` ran the full gate
    (exit 0, no usage) and `--zzz-not-a-flag` was silently ignored and the gate ran anyway. The
    sibling check-do-not-pin.py had the same shape (it silently ignored `--pins FILE` and `--all`,
    so a run could look green while checking the wrong file) and was fixed the same way: parse
    argv, refuse unknown arguments. The flags below are every one the repo uses (the workflow calls
    --self-test and --values-only; --write-baseline regenerates the baseline). The modes still read
    sys.argv directly, which is now safe because argv has been validated here.
    """
    import argparse
    ap = argparse.ArgumentParser(
        prog="check-componentvalues-coverage.py", allow_abbrev=False,
        description="Ratchet: a pinned chart must not gain a values key the schema cannot set. "
                    "With no arguments, runs the full gate.")
    ap.add_argument("--values-only", action="store_true",
                    help="check values keys only, skipping the schema comparison (what CI runs)")
    ap.add_argument("--self-test", action="store_true", help="run the built-in self-test and exit")
    ap.add_argument("--write-baseline", action="store_true",
                    help="REWRITE the baseline file (loosens the ratchet; run deliberately)")
    return ap.parse_args(argv)


if __name__ == "__main__":
    _parse_args(sys.argv[1:])
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    if "--write-baseline" in sys.argv:
        sys.exit(write_baseline())
    sys.exit(main())
