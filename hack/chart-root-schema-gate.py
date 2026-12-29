#!/usr/bin/env python3
"""chart-root-schema-gate.py -- refuse a roll pinning a chart whose ROOT schema rejects injected values.

WHY. core-provider injects values into every composition chart that the chart's own CR does not
declare -- `global` is the one observed, and the CR's spec can be entirely empty while the
rendered values are not. A chart whose values.schema.json constrains its ROOT therefore rejects
values nobody wrote, chart-inspector returns 500 while templating, and the composition can NEVER
deploy. Not slowly, not intermittently: the schema rejects before anything installs.

TWO ROOT KEYS, ONE CLASS. Both have now wedged this installer:

  additionalProperties: false   krateo-audit-worm 0.1.1, WHEN the chart also fails to declare
      WITHOUT declaring         `global`. chart-inspector 500: "at '': additional properties
      `global`                  'global' not allowed". Diagnosed live on krateo-057, 2026-10-29.
  required: [...]               a blueprint chart's root `required:` wedges the umbrella the same
                                way, for the same reason -- see the memory note of that name.

THE PREDICATE IS A CONJUNCTION, AND GETTING THAT WRONG WOULD HAVE MADE THIS GATE USELESS. The
first version of this check refused any closed root. Run against a deliberately mixed set it
refused `frontend` 1.8.15 -- which is LIVE and Ready=True on 057. frontend closes its root AND
declares `global`, so the injected value validates:

  frontend 1.8.15         additionalProperties: false   declares global: YES   -> works
  krateo-audit-worm 0.1.1 additionalProperties: false   declares global: NO    -> 500
  builders-page 1.8.85    additionalProperties: true    declares global: NO    -> works

So neither condition alone predicts anything. A closed root is a perfectly good choice; closing
it while silently omitting the key your platform injects is the defect. Had this gate been
validated only against the chart that failed, it would have shipped refusing working charts --
which is how a gate teaches an operator to skip it.

WHY A GATE AND NOT A FIXED NOTE. The audit-worm defect was only found because the component was
NEW. A chart already deployed demonstrates its own root is open, so the latent cases are exactly
the ones nobody has installed yet -- a first install on a fresh cluster, or a feature enabled for
the first time years later. That is the worst possible moment to discover it.

A chart may legitimately close a SUB-object (`rdc`, `image`). This gate only examines the ROOT.

USAGE
  chart-root-schema-gate.py --pins <component-pins.yaml> [--only <name>]... [--all]
                            [--repo-default <oci://...>] [--refusals <file>] [--self-test]

DELIBERATE REFUSALS. A chart may refuse a bare render ON PURPOSE, as a safety guard: a chart whose
empty default would make it act on everything (internal-ca-bundle with no target namespaces writes
a CA ConfigMap into EVERY namespace) fails its render with a sentence instead. That refusal is the
chart working, and it must not get a default. Such a chart is declared as DATA in --refusals
(default .github/chart-deliberate-refusals.yaml) with a `reason`, a `refusalContains` substring of
its own refusal message and the `minimalValues` that make it valid. For each declared chart the gate
asserts BOTH, and either failing is a REFUSE:
  1. the guard still fires: a bare `helm template` fails AND its stderr contains refusalContains;
     a bare render that now succeeds, or fails with another message, means the declaration is STALE;
  2. the chart still works: `helm template` with minimalValues succeeds, and the same root-schema
     checks every other chart gets are applied, with the root `required` keys that minimalValues
     supplies counted as supplied (that is what the declaration says the operator must do).
Every declared chart is NAMED, with its reason, in a separate section of the summary and is never
folded into the pass count. No chart is named in this code; the declaration file holds the names.

EXIT CODES
  0  every chart examined leaves its root permissive
  2  WITHHELD -- nothing was examined, a chart could not be pulled, or the declaration file is
     missing or malformed. A gate that examined nothing must never report a pass.
  3  a chart's root schema would reject injected values, or a declaration is stale: refused
"""
import argparse, json, os, pathlib, shutil, subprocess, sys, tempfile

try:
    import yaml
except ImportError:
    print("chart-root-schema-gate: PyYAML is required", file=sys.stderr)
    sys.exit(2)


# A pinned chart with NO root values.schema.json cannot be registered at all: core-provider's
# crdgen builds the composition CRD from that file. Measured 2026-11-17 on kc-roll057, where the
# kyverno CD sat at Synced=False "error getting JSON schema: open kyverno/values.schema.json: file
# does not exist", which in turn withheld identity-lifecycle for lack of policies.kyverno.io.
#
# This gate used to report such a chart as `ok`, in TWO places that disagreed with each other: the
# verdict() branch below, and a `NO_SCHEMA` short-circuit in main() that never called verdict() at
# all. Fixing only the unit-level branch would have changed nothing a pin PR actually runs.
#
# An entry here is a KNOWN, TRACKED gap, not a pardon. The value is why it cannot comply yet. The
# exemption reports its own staleness: once the chart grows a root schema, this gate REFUSES until
# the entry is removed, so a carve-out cannot outlive its reason in silence.
MISSING_SCHEMA_EXEMPT = {}
# DELIBERATELY EMPTY, and that is the point. This table was written for kyverno, whose upstream
# chart ships no root schema at any version -- and the answer turned out to be to republish it as
# a krateo-blueprints wrapper that HAS one, not to exempt it. So the one case it existed for was
# fixed at the source instead.
#
# IT MUST THEREFORE MERGE AFTER THE KYVERNO PIN REPOINT, not before. While main's pin still points
# at upstream kyverno/charts, this gate would refuse it, so merging this first would require an
# entry here that the pin then makes stale -- the staleness check below would refuse the pin, and
# the pin PR would have to delete the entry in the same change. Pin first and neither ever exists.
#
# The mechanism stays because the next upstream chart without a root schema will need it, and its
# behaviour is pinned by fixtures that inject their own entry rather than relying on this table.


def verdict(schema, defaults=None, cv_props=None, name=None, supplied=None):
    """(ok, reason). Only the ROOT is examined; a closed sub-object is legitimate.

    THE `defaults` EXEMPTION WAS WRONG AND THIS IS THE CORRECTION. This function used to read:

        `defaults` is the chart's own values.yaml. helm merges it BEFORE schema validation, so a
        root `required:` key the chart defaults itself is already satisfied and is not a defect.

    True for `helm install`. FALSE for the path every pinned component actually takes. A pin is
    deployed as a COMPOSITION: core-provider's crdgen builds a CRD from the chart's
    values.schema.json -- `required:` included -- and the CR's spec is built from the INSTALLER's
    componentValues. The chart's own values.yaml never participates in that validation.

    PROVEN on the one instance that reached a cluster, installer#489. cert-manager-issuers 0.10.0
    DOES default the key in its own values.yaml:

        values.yaml:  acme = {enabled: false, email: "", server: "https://...", gatewayRef: {...}}
        schema:       root required = [internalCA, acme],  acme.required = [enabled]

    and the composition was STILL rejected, because componentValues.cert-manager-issuers declared
    `acme: {type: object, additionalProperties: false}` with NO properties, so the installer could
    only emit `acme: {}`. Chart defaults present, CR rejected anyway.

    THE EXEMPTION HID A RECURRING CLASS -- all three instances default the key in values.yaml,
    which is exactly why it passed all three:
      Config Connector      spec.operator: Required value
      cert-manager-issuers  acme.enabled                      (installer#489, live)
      agentgateway 0.10.0   controllerName, gateway, gatewayClassName
    The last was reported `ok ... root required satisfied by chart defaults` by this gate.

    `defaults` is still accepted and still REPORTED, because knowing which keys the chart defaults
    is useful when deciding what the installer should declare. It no longer excuses anything.

    `supplied` is the set of root keys a DELIBERATE-REFUSAL declaration's minimalValues provides.
    It excuses exactly one thing: a root `required` key that componentValues declares and can
    express but gives NO default, because the chart must not have one (the declaration says the
    operator has to set it). It does not excuse an undeclared key or an inexpressible one.
    """
    if schema is None:
        if name in MISSING_SCHEMA_EXEMPT:
            return True, f"no root values.schema.json -- EXEMPT: {MISSING_SCHEMA_EXEMPT[name]}"
        return False, ("no root values.schema.json -- crdgen cannot build a composition CRD "
                       "without one, so the CompositionDefinition fails to register with "
                       "`error getting JSON schema: open <chart>/values.schema.json: file does "
                       "not exist` (measured on kyverno 3.9.2, 2026-11-17)")
    if name in MISSING_SCHEMA_EXEMPT:
        return False, (f"{name} is listed in MISSING_SCHEMA_EXEMPT but its chart now HAS a root "
                       f"values.schema.json -- remove the entry, the gap it recorded is closed")
    defaults = defaults or {}
    props = schema.get("properties") or {}
    closed = schema.get("additionalProperties") is False
    declares_global = "global" in props
    bad = []
    if closed and not declares_global:
        bad.append("root additionalProperties: false AND does not declare 'global'")
    req = schema.get("required") or []
    if req:
        if cv_props is None:
            # The component has no componentValues block, so nothing can supply these keys.
            bad.append(f"root required {req} and the installer declares NO componentValues block "
                       f"for this component — nothing can supply them")
        else:
            # cv_props may be a plain set (self-test shorthand) or the loader's detail dict.
            detail = cv_props if isinstance(cv_props, dict) else {k: {"default": True, "inexpressible": False} for k in cv_props}
            missing = [k for k in req if k not in detail]
            inexpr = [k for k in req if k in detail and detail[k]["inexpressible"]]
            nodefault = [k for k in req if k in detail and not detail[k]["inexpressible"]
                         and not detail[k]["default"] and k not in (supplied or ())]
            if missing:
                bad.append(f"root required keys componentValues does not declare at all: {missing}")
            if inexpr:
                bad.append(f"root required keys componentValues declares as EMPTY objects, so the "
                           f"installer can only emit {{}}: {inexpr} (installer#489)")
            if nodefault:
                dflt = [k for k in nodefault if k in defaults]
                extra = (f"; the chart defaults {dflt} in its own values.yaml, which does NOT help -- "
                         f"crdgen keeps `required` in the CRD and the CR is built from "
                         f"componentValues, not values.yaml") if dflt else ""
                bad.append(f"root required keys declared with NO default, so an install that sets "
                           f"no componentValues emits a CR missing them: {nodefault}{extra}")
    if bad:
        return False, "; ".join(bad)
    note = (" / root required " + str(req) + " expressible via componentValues") if req else ""
    if closed:
        return True, "root closed but declares 'global' (injected value validates)" + note
    return True, f"root open (additionalProperties={schema.get('additionalProperties')})" + note


def componentvalues_props(component, installer_schema_path="chart/values.schema.json"):
    """Root property names the INSTALLER's componentValues declares for `component`.

    This is the surface a Composition CR's spec is built from, so it -- not the component chart's
    values.yaml -- decides whether a root `required:` key can be supplied. Returns None when the
    component has no componentValues block at all, which verdict() refuses.
    """
    try:
        sch = json.loads(pathlib.Path(installer_schema_path).read_text())
    except Exception:
        return None
    cv = (((sch.get("properties") or {}).get("componentValues") or {}).get("properties") or {})
    block = cv.get(component)
    if block is None:
        return None
    out = {}
    for k, v in (block.get("properties") or {}).items():
        v = v if isinstance(v, dict) else {}
        has_default = "default" in v
        # An object declared with NO properties is inexpressible whatever its default says: the
        # installer can only ever emit `{}` for it. That is the installer#489 shape.
        inexpressible_object = v.get("type") == "object" and not (v.get("properties") or {}) \
            and not v.get("additionalProperties", False) \
            and not v.get("x-kubernetes-preserve-unknown-fields", False)
        out[k] = {"default": has_default, "inexpressible": inexpressible_object}
    return out


def dependency_key(dep):
    """The name helm coalesces a dependency under: its ALIAS when it declares one, else its name.

    Aliasing renames the subchart before coalescing, so a schema that declares the chart name
    while the dependency is aliased is refused exactly as if it declared nothing.
    """
    dep = dep if isinstance(dep, dict) else {}
    return dep.get("alias") or dep.get("name")


def dependency_problems(schema, dependencies):
    """(ok, reason). Dependency keys helm coalesces into the PARENT's values that a closed root
    does not declare.

    helm validates the parent's schema against COALESCED values, not against what a user supplied:
    chartutil.ToRenderValues runs CoalesceValues first and ValidateAgainstSchema on the RESULT, and
    coalesceDeps always creates dest[<subchart>] and merges that subchart's own defaults into it.
    So a chart with dependencies ALWAYS has a key per coalesced dependency in its own values,
    holding that dependency's full default set. A root with `additionalProperties: false` that does
    not declare the key is refused by helm at install AND upgrade, whatever the chart's own
    values.yaml says.

    THIS IS INVISIBLE TO verdict(), WHICH IS WHY IT IS A SEPARATE CHECK. verdict() reasons about
    the schema in isolation, so a closed root missing a dependency key PASSES it and then fails
    every install. Reported by core-provider on 2026-11-17 from helm v3.21.3's source, and to be
    confirmed by a real `helm template` with the refusal text.

    WHAT THIS DOES NOT CLAIM. A dependency carrying a `condition` is reported with a DIFFERENT
    predicate: helm processes dependencies before building render values, so a disabled one may
    never be coalesced and a closed root omitting it may pass. Declaring it anyway costs nothing,
    so it is still reported -- but as failing WHEN THE CONDITION IS TRUE, never as failing every
    install, which is a claim this function cannot support. Keeping those two apart is the
    difference between a gate that is right and one that cries wolf.
    """
    if schema is None or schema.get("additionalProperties") is not False:
        return True, "root not closed, so an undeclared dependency key is accepted"
    declared = set((schema.get("properties") or {}).keys())
    always, conditional = [], []
    for dep in (dependencies or []):
        key = dependency_key(dep)
        if not key or key in declared:
            continue
        d = dep if isinstance(dep, dict) else {}
        if d.get("condition"):
            conditional.append(f"{key} (condition {d['condition']})")
        else:
            always.append(key)
    bad = []
    if always:
        bad.append(f"root is closed and does not declare the dependency key(s) helm ALWAYS "
                   f"coalesces: {sorted(always)} -- helm refuses the chart at install and upgrade, "
                   f"whatever values.yaml says")
    if conditional:
        bad.append(f"root is closed and does not declare conditionally-enabled dependency key(s): "
                   f"{sorted(conditional)} -- refused WHEN THE CONDITION IS TRUE; declaring them "
                   f"costs nothing")
    if bad:
        return False, "; ".join(bad)
    n = len([d for d in (dependencies or []) if dependency_key(d)])
    return True, f"root closed and declares all {n} dependency key(s)" if n else \
           "root closed, chart has no dependencies"


def pull(repo, name, version, into):
    r = subprocess.run(["helm", "pull", f"{repo}/{name}", "--version", version,
                        "-d", str(into), "--untar"], capture_output=True, text=True)
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip().split("\n")[-1][:160]
    d = into / name
    if not d.is_dir():
        found = [p for p in into.iterdir() if p.is_dir()]
        if not found:
            return None, "pulled but no chart directory appeared"
        d = found[0]
    f = d / "values.schema.json"
    vf = d / "values.yaml"
    cf = d / "Chart.yaml"
    try:
        defaults = yaml.safe_load(vf.read_text()) if vf.is_file() else {}
    except Exception as e:
        return None, f"values.yaml is not valid YAML: {e}"
    # Dependencies decide which keys helm coalesces into THIS chart's values, which a closed root
    # must declare. Read from the pulled archive's Chart.yaml, not from Chart.lock, because a
    # dependency can be declared and unlocked.
    try:
        deps = ((yaml.safe_load(cf.read_text()) or {}).get("dependencies") or []) \
            if cf.is_file() else []
    except Exception as e:
        return None, f"Chart.yaml is not valid YAML: {e}"
    if not f.is_file():
        return ("NO_SCHEMA", defaults or {}, deps), None
    try:
        return (json.loads(f.read_text()), defaults or {}, deps), None
    except Exception as e:
        return None, f"values.schema.json is not valid JSON: {e}"


DEFAULT_REFUSALS = pathlib.Path(__file__).resolve().parent.parent / ".github" / "chart-deliberate-refusals.yaml"
REFUSAL_FIELDS = ("reason", "refusalContains", "minimalValues")


class DeclarationError(Exception):
    """The declaration file is missing or malformed: the gate cannot run, which is never a pass."""


def load_refusals(path):
    """{component: {reason, refusalContains, minimalValues}}. Raises DeclarationError, never skips.

    A declaration with a missing or empty field is refused here, at load time, so the file cannot
    become a place to park a chart without saying why and without saying what valid input is.
    """
    path = pathlib.Path(path)
    if not path.is_file():
        raise DeclarationError(f"declaration file {path} does not exist")
    try:
        doc = yaml.safe_load(path.read_text())
    except Exception as e:
        raise DeclarationError(f"{path} is not valid YAML: {e}")
    if not isinstance(doc, dict) or set(doc) != {"components"}:
        raise DeclarationError(f"{path}: top level must be exactly one key, `components`")
    comps = doc["components"]
    if comps is None:
        comps = {}
    if not isinstance(comps, dict):
        raise DeclarationError(f"{path}: `components` must be a mapping of component name -> entry")
    errs = []
    for name, ent in comps.items():
        if not isinstance(ent, dict):
            errs.append(f"{name}: entry must be a mapping")
            continue
        for extra in sorted(set(ent) - set(REFUSAL_FIELDS)):
            errs.append(f"{name}: unknown field {extra!r}")
        for f in REFUSAL_FIELDS:
            v = ent.get(f)
            if f == "minimalValues":
                if not isinstance(v, dict) or not v:
                    errs.append(f"{name}: `minimalValues` is required and must be a non-empty mapping")
            elif not isinstance(v, str) or not v.strip():
                errs.append(f"{name}: `{f}` is required and must be a non-empty string")
    if errs:
        raise DeclarationError(f"{path}: " + "; ".join(errs))
    return comps


def stale_declarations(refusals, pin_names):
    """Declared components that are not in the pins file. Judged against the FULL pin set; main()
    applies it on whole-pins runs only (see there)."""
    return sorted(set(refusals) - set(pin_names))


def helm_template(chart_dir, values=None, workdir=None):
    """(rc, stderr). A missing helm is rc 127, which no assertion can mistake for a refusal."""
    cmd = ["helm", "template", "gate-probe", str(chart_dir)]
    if values is not None:
        vf = pathlib.Path(workdir or tempfile.gettempdir()) / "minimal-values.yaml"
        vf.write_text(yaml.safe_dump(values))
        cmd += ["-f", str(vf)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        return 127, "helm not found"
    except subprocess.TimeoutExpired:
        return 124, "helm template timed out"
    return r.returncode, r.stderr


def _squash(text):
    return " ".join(str(text).split())


def assess_declared(name, chart_dir, schema, defaults, deps, cv, decl):
    """List of problems for one DECLARED chart; empty means both assertions hold.

    Asserts BOTH, because each alone is hollow. The guard alone says nothing about whether the chart
    works when used correctly; the working render alone would let a chart that silently lost its
    guard (bare render now succeeds and acts on everything) keep passing under a stale declaration.
    """
    problems = []
    rc, err = helm_template(chart_dir)
    if rc == 0:
        problems.append(f"STALE DECLARATION: the bare render now SUCCEEDS, so the guard no longer "
                        f"fires (or the chart gained a default). Re-examine {name}: if the refusal "
                        f"was removed deliberately, delete its declaration; if not, the chart has "
                        f"lost its safety guard")
    elif _squash(decl["refusalContains"]) not in _squash(err):
        last = (err.strip().splitlines() or ["<no stderr>"])[0][:200]
        problems.append(f"STALE DECLARATION: the bare render fails but NOT with the declared "
                        f"message {decl['refusalContains']!r} (rc={rc}; first stderr line: {last}). "
                        f"The chart changed; re-examine {name} before touching the declaration")
    minimal = decl["minimalValues"]
    with tempfile.TemporaryDirectory(prefix="declared-values-") as wd:
        rc, err = helm_template(chart_dir, minimal, wd)
    if rc != 0:
        last = (err.strip().splitlines() or ["<no stderr>"])[0][:200]
        problems.append(f"the render with minimalValues FAILS (rc={rc}: {last}); the chart does not "
                        f"work even with the declared input")
    # Keys minimalValues sets must be keys the installer can emit, or the declaration describes an
    # input no installation can actually give the chart.
    if cv is not None:
        undeclared = sorted(k for k in minimal if k not in cv)
        if undeclared:
            problems.append(f"minimalValues sets root keys componentValues does not declare: {undeclared}")
    # The same root-schema checks every other chart gets, with the keys the declaration supplies.
    good, reason = verdict(schema, defaults, cv, name, supplied=set(minimal))
    if not good:
        problems.append(reason)
    dgood, dreason = dependency_problems(schema, deps)
    if not dgood:
        problems.append(dreason)
    return problems


# (schema, defaults, expected-ok)
SELF_TEST = [
    # THE CORRECTION, with each case's premise taken from the real schemas rather than invented.
    # An earlier version of this list gave agentgateway an EMPTY componentValues surface and so
    # "passed" on fiction -- the live --all run, which refused nothing, is what exposed it.

    # installer#489: componentValues declares the keys as objects with NO properties, so the
    # installer can only ever emit `{}`. Live-verified rejection.
    ("cert-manager-issuers#489",
     {"required": ["internalCA", "acme"],
      "properties": {"acme": {"type": "object"}, "internalCA": {"type": "object"},
                     "global": {"type": "object"}},
      "additionalProperties": False},
     False,
     {"acme": {"enabled": False}, "internalCA": {"enabled": True}},
     {"acme": {"default": False, "inexpressible": True},
      "internalCA": {"default": False, "inexpressible": True}}),

    # agentgateway 0.10.0: the keys ARE declared and expressible, each with default: null. So an
    # install setting no componentValues emits a CR missing all three.
    ("agentgateway 0.10.0",
     {"required": ["gatewayClassName", "controllerName", "gateway"],
      "properties": {"gatewayClassName": {"type": "string"}, "controllerName": {"type": "string"},
                     "gateway": {"type": "object"}, "global": {"type": "object"}},
      "additionalProperties": False},
     False,
     {"gatewayClassName": "agentgateway", "controllerName": "agentgateway.dev/agentgateway",
      "gateway": {"name": "krateo-gateway"}},
     {"gatewayClassName": {"default": False, "inexpressible": False},
      "controllerName": {"default": False, "inexpressible": False},
      "gateway": {"default": False, "inexpressible": False}}),

    # THE CONTROL that keeps the fix honest: a root required key that componentValues declares
    # WITH a default must still pass, or the gate refuses working charts.
    ("root required, declared with a default",
     {"required": ["foo"], "properties": {"foo": {"type": "string"}, "global": {"type": "object"}},
      "additionalProperties": False},
     True, {}, {"foo": {"default": True, "inexpressible": False}}),

    # A SECOND CONTROL: the shorthand set form must still mean "expressible and defaulted".
    ("root required, shorthand set form",
     {"required": ["bar"], "properties": {"bar": {"type": "string"}, "global": {"type": "object"}},
      "additionalProperties": False},
     True, {}, {"bar"}),

    # The two arms already validated, which must not regress.
    ("closed root, declares global",
     {"additionalProperties": False, "properties": {"global": {"type": "object"}}}, True, {}, set()),
    ("closed root, NO global (audit-worm)",
     {"additionalProperties": False, "properties": {}}, False, {}, set()),
    ("open root, no global (builders-page)",
     {"additionalProperties": True, "properties": {}}, True, {}, set()),
]


def pulled_dir(into, chart):
    """Where pull() left the chart: the same lookup pull() itself does. pull()'s return shape is
    deliberately unchanged -- check-pr-pins-root-schema.py's planted control fakes it."""
    d = into / chart
    if d.is_dir():
        return d
    found = [q for q in into.iterdir() if q.is_dir()]
    return found[0] if found else d


def declares(schema, path):
    """Does the CRD made from this values schema keep a value at dotted `path`? The first key must be
    a declared property whatever the root says (an open root is still pruned); below it, an object
    that declares no properties of its own keeps what it is given."""
    node = schema if isinstance(schema, dict) else {}
    for i, part in enumerate(path.split(".")):
        props = node.get("properties")
        if isinstance(props, dict) and part in props:
            node = props[part] or {}
        else:
            return i > 0 and props is None and node.get("additionalProperties") is not False
    return True


def service_mark_problem(pin, schema):
    """compositions.yaml writes spec.<service>.type for an exposed pin unless it says
    `serviceType: false`. None when the pin and the chart agree, else the reason."""
    # agentgateway-policies is excluded by name in compositions.yaml.
    if not pin.get("expose") or pin.get("name") == "agentgateway-policies":
        return None
    path = f"{pin.get('serviceValuesPath') or 'service'}.type"
    marked = str(pin.get("serviceType")).lower() == "false"
    has = declares(schema, path)
    if not has and not marked:
        return (f"exposed pin, but the chart declares no `{path}`: the installer writes it and it is "
                f"pruned (FieldsDeclared=False). Mark the pin `serviceType: false`.")
    if has and marked:
        return (f"pin says `serviceType: false`, but the chart declares `{path}`: exposure.type would "
                f"not reach its Service. Remove the mark.")
    return None


def examine_chart(name, version, got, cv, decl, chart_dir=None):
    """(lines, problems) for one pulled chart. `decl` is its declaration, or None for an
    undeclared chart, which is judged exactly as it always was: schema verdict plus dependency keys.
    """
    schema, defaults, deps = got
    if schema == "NO_SCHEMA":
        schema = None
    lines, problems = [], []
    if decl is not None:
        problems = assess_declared(name, chart_dir, schema, defaults, deps, cv, decl)
        return lines, problems
    good, reason = verdict(schema, defaults, cv, name)
    if good:
        lines.append(f"  ok   {name:<26} {version:<10} {reason}")
    else:
        problems.append(reason)
    if schema is not None:
        # Separate check: verdict() reasons about the schema alone and cannot see that helm
        # validates it against COALESCED values. A closed root missing a dependency key passes
        # above and then fails every install.
        dgood, dreason = dependency_problems(schema, deps)
        if not dgood:
            problems.append(dreason)
    return lines, problems


def declared_summary(declared_report, stale, refusals_path):
    """Summary lines naming EVERY declared chart with its reason. Never folded into a pass count."""
    summary = ["", "DECLARED DELIBERATE REFUSALS (not part of the pass count; each asserted twice: "
               "the bare render still refuses with the declared message, and the render with "
               "minimalValues works):"]
    if not declared_report:
        summary.append("  none examined in this run")
    for name, version, reason, problems in declared_report:
        summary.append(f"  {'RED ' if problems else 'ok  '} {name} {version}")
        summary.append(f"       reason: {_squash(reason)}")
        for pr in problems:
            summary.append(f"       RED: {pr}")
    for n in stale:
        summary.append(f"  RED  {n}: declared in {refusals_path} but NOT in the pins file -- a stale "
                       f"entry; delete the declaration")
    return summary


def main(argv):
    ap = argparse.ArgumentParser(allow_abbrev=False)
    ap.add_argument("--pins")
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--repo-default", default="oci://ghcr.io/krateo-platformops/charts")
    ap.add_argument("--refusals", default=str(DEFAULT_REFUSALS),
                    help="declaration file of charts that refuse a bare render on purpose")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        print("-- self-test: does the verdict function discriminate? --")
        ok = True
        for case in SELF_TEST:
            label, schema, want = case[0], case[1], case[2]
            defaults = case[3] if len(case) > 3 else {}
            cvp = case[4] if len(case) > 4 else set()
            got, reason = verdict(schema, defaults, cvp)
            mark = "ok  " if got == want else "FAIL"
            if got != want:
                ok = False
            print(f"  {mark} {label:<26} -> ok={got} (want {want})  [{reason}]")
        svc = {"properties": {"service": {"properties": {"type": {}}}}}
        nested = {"properties": {"app": {"properties": {"service": {"type": "object"}}}}}
        x = {"name": "c", "expose": True}
        for label, pin, schema, refuse in (
                ("exposed, chart has it", x, svc, False),
                ("exposed, chart lacks it", x, {"properties": {}}, True),
                ("lacks it, root open", x, {}, True),
                ("no schema at all", x, "NO_SCHEMA", True),
                ("lacks it, marked", {**x, "serviceType": False}, {}, False),
                ("has it, marked", {**x, "serviceType": False}, svc, True),
                ("not exposed", {"name": "c"}, {}, False),
                ("excluded by name", {**x, "name": "agentgateway-policies"}, {}, False),
                ("serviceValuesPath", {**x, "serviceValuesPath": "app.service"}, nested, False),
                ("serviceValuesPath lacks", {**x, "serviceValuesPath": "ui.service"}, nested, True)):
            got = service_mark_problem(pin, schema) is not None
            ok = ok and got == refuse
            print(f"  {'ok  ' if got == refuse else 'FAIL'} {label:<26} -> refused={got} (want {refuse})")
        return 0 if ok else 3

    if not args.pins:
        print("WITHHELD: --pins is required unless --self-test")
        return 2
    try:
        refusals = load_refusals(args.refusals)
    except DeclarationError as e:
        print(f"WITHHELD: the deliberate-refusal declarations cannot be loaded: {e}")
        return 2
    pins = yaml.safe_load(pathlib.Path(args.pins).read_text())
    all_comps = pins.get("components") or []
    comps = all_comps
    # A dangling declaration is judged on a whole-pins run only. With --only the caller is gating a
    # SUBSET against a pins file that need not be the repo's (check-pr-pins-root-schema plants a toy
    # one); the repo's own file is held against the repo's pins by selftest-chart-root-schema-gate.py,
    # which runs on every PR, and by the nightly --all.
    stale = [] if args.only else stale_declarations(refusals, [c["name"] for c in all_comps])
    if args.only:
        comps = [c for c in comps if c["name"] in set(args.only)]
    elif not args.all:
        print("WITHHELD: pass --only <name> (repeatable) or --all. Examining a chart set nobody "
              "named is how a gate ends up reporting a pass over an empty set.")
        return 2
    if not comps:
        print("WITHHELD: no component matched. Nothing was examined, so nothing passed.")
        return 2

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="root-schema-gate-"))
    refused, unreadable, examined = [], [], 0
    declared_report = []  # (name, version, reason, problems)
    try:
        for c in comps:
            name, version = c["name"], str(c.get("version") or "")
            repo = c.get("repo") or args.repo_default
            chart = c.get("chart") or name
            if not version:
                unreadable.append((name, "no version pinned"))
                continue
            into = tmp / name
            into.mkdir(parents=True, exist_ok=True)
            got, err = pull(repo, chart, version, into)
            if err:
                unreadable.append((name, err))
                continue
            examined += 1
            decl = refusals.get(name)
            lines, problems = examine_chart(name, version, got, componentvalues_props(name), decl,
                                           pulled_dir(into, chart))
            for ln in lines:
                print(ln)
            mark = service_mark_problem(c, got[0])
            if mark:
                print(f"  REFUSE {name:<24} {version:<10} {mark}")
                refused.append((name, version, mark))
            if decl is not None:
                declared_report.append((name, version, decl["reason"], problems))
                continue
            for pr in problems:
                print(f"  REFUSE {name:<24} {version:<10} {pr}")
                refused.append((name, version, pr))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    declared_bad = [d for d in declared_report if d[3]]
    plain = examined - len(declared_report)
    plain_bad = len({n for n, _, _ in refused})
    print(f"\ncharts examined: {examined}   unreadable: {len(unreadable)}   refused: {len(refused)}"
          f"   passed (undeclared): {plain - plain_bad}   declared deliberate refusals: "
          f"{len(declared_report)}")
    summary = declared_summary(declared_report, stale, args.refusals)
    print("\n".join(summary))
    sf = os.environ.get("GITHUB_STEP_SUMMARY")
    if sf:
        with open(sf, "a") as fh:
            fh.write("\n".join(summary) + "\n")
    if unreadable:
        for n, e in unreadable:
            print(f"  could not examine {n}: {e}")
            print(f"  NOT VERIFIED {n}: chart not examined (root schema and `service` mark unknown)")
        print("WITHHELD: a chart could not be examined, so this run cannot report a pass.")
        return 2
    if not examined:
        print("WITHHELD: zero charts examined.")
        return 2
    if refused or declared_bad or stale:
        if refused:
            print("\nREFUSED: each line below says why. A ROOT refusal means the chart rejects values "
                  "core-provider injects (chart-inspector returns 500 and the composition never "
                  "deploys); a `service` refusal means pin and chart disagree on who sets the Service type.")
            for n, v, r in refused:
                print(f"  {n} {v}: {r}")
        if declared_bad or stale:
            print("\nREFUSED: a deliberate-refusal declaration does not hold (see above).")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
