#!/bin/bash
# external-dns 0.7.0 -> 0.10.0 ADOPTION REHEARSAL (kind only, own throwaway cluster, no DNS, no credential).
#
# QUESTION: demo has a hand-installed Helm release external-dns (chart 0.7.0, ns krateo-system). The installer pins
# 0.10.0 behind features.externalDns (false on demo). If it is flipped, does the 0.10.0 release adopt the 0.7.0 one,
# collide, wedge, or silently create a second thing? And can 0.10.0's chart defaults silently turn an upsert-only
# controller into a sync controller if values are not restated?
#
# THIS IS A HELM OWNERSHIP REHEARSAL, NOT A DNS TEST. The pod can never authenticate: the only env var is a
# secretKeyRef to a Secret this script never creates, and the script asserts that Secret is absent on every phase.
#
# Never touches: GKE, krateo-demo, krateo-057, any pre-existing kind cluster. KUBECONFIG is a private file that only
# ever holds our own kind context. Every kubectl/helm call passes --kubeconfig AND --context/--kube-context.
# Never runs `helm uninstall` and never `rm -rf`; the cluster is removed only by `kind delete cluster --name <own>`.
#
# Whole script runs inside ONE heavy.sh slot (HEAVY-JOBS.md rule 2: the slot covers the cluster's whole life).
# Verdict is a printed line (FINAL: ...), not just an exit code.

set -u

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
HEAVY="$HOME/krateo/heavy.sh"

# ---------------------------------------------------------------- 0. credential assertion (BEFORE anything else)
# Names only are printed, never values.
BAD_ENV=$(compgen -e | grep -E '^(CF_|CLOUDFLARE)' | tr '\n' ' ')
if [ -n "$BAD_ENV" ]; then
  echo "ABORT: Cloudflare credential variable(s) present in the environment: $BAD_ENV" >&2
  echo "ABORT: this rehearsal must never be able to work by accident. unset them and re-run." >&2
  echo "FINAL: ABORTED-BEFORE-ANYTHING-RAN (credential env present)"
  exit 2
fi

# ---------------------------------------------------------------- 0b. enter the heavy slot (once)
if [ -z "${EXTDNS_REHEARSAL_IN_SLOT:-}" ]; then
  [ -x "$HEAVY" ] || { echo "ABORT: $HEAVY not executable"; echo "FINAL: ABORTED-BEFORE-ANYTHING-RAN (no heavy.sh)"; exit 2; }
  exec env HEAVY_PRIO=cmp-impl EXTDNS_REHEARSAL_IN_SLOT=1 "$HEAVY" bash "$SELF" "$@"
fi

# ---------------------------------------------------------------- constants
SCRATCH="${REHEARSAL_SCRATCH:-${TMPDIR:-/tmp}/extdns-rehearsal}"
PROTECTED="aruba-110 helm-test ironic-kog ironic-prov-158 nova-observe"
CL="extdns-adopt-$(date +%s)-$$"
CTX="kind-$CL"
NS=krateo-system
REL=external-dns
LNS=legacy-ns
OCI="oci://ghcr.io/krateo-blueprints/charts/external-dns"   # repo from installer chart/files/component-pins.yaml (external-dns entry)
V_OLD=0.7.0
V_NEW=0.10.0
ABSENT_SECRET=rehearsal-absent-secret
WORK="$SCRATCH/run-$CL"
OUTD="$WORK/out"
KCFG="$WORK/kubeconfig"
CHARTS="$WORK/charts"

NCHECK=0; SAFE_FAIL=0; PRED_FAIL=0; PRED_N=0
# Floors for the denominator assertion in cleanup(). Set below what a complete run produces but
# far above zero, so a run that dies early or silently skips its phases cannot report PASS.
MIN_CHECKS=20
MIN_PREDICTIONS=8
CLUSTER_ATTEMPTED=0
ABORTED=""
CLEANUP_OK="NOT-RUN"

mkdir -p "$OUTD" "$CHARTS" || { echo "FINAL: ABORTED (cannot create $WORK)"; exit 2; }
: > "$OUTD/commands.txt"
export KUBECONFIG="$KCFG"          # private file: nothing here can reach any other cluster
KUBE=(kubectl --kubeconfig "$KCFG" --context "$CTX")
# HELM_BIN picks the helm binary (default: helm on PATH). The CI workflow points it at helm 3.20.2, the version core-provider embeds.
HELM_BIN="${HELM_BIN:-helm}"
HELM=("$HELM_BIN" --kubeconfig "$KCFG" --kube-context "$CTX")

# ---------------------------------------------------------------- helpers
say()  { echo; echo "=== $*"; }
die()  { ABORTED="$*"; SAFE_FAIL=$((SAFE_FAIL+1)); echo "ABORT: $*"; exit 1; }
# check KIND(SAFETY|PREDICT) ID DESC EXPECTED GOT  -- exactly one value counts as pass: GOT == EXPECTED.
check() {
  local kind=$1 id=$2 desc=$3 exp=$4 got=$5
  NCHECK=$((NCHECK+1))
  [ "$kind" = PREDICT ] && PRED_N=$((PRED_N+1))
  if [ "$got" = "$exp" ]; then
    echo "CHECK[$kind][$id] PASS  $desc  (= $exp)"
  else
    echo "CHECK[$kind][$id] FAIL  $desc  expected=[$exp] got=[$got]"
    if [ "$kind" = SAFETY ]; then SAFE_FAIL=$((SAFE_FAIL+1)); die "safety check $id failed"; else PRED_FAIL=$((PRED_FAIL+1)); fi
  fi
}
# run NAME cmd... : echo the exact command, run it, output to $OUTD/NAME.out, status in RC (no pipe on the command).
run() {
  local n=$1; shift
  { printf 'CMD[%s]:' "$n"; printf ' %q' "$@"; echo; } >> "$OUTD/commands.txt"
  printf 'CMD[%s]:' "$n"; printf ' %q' "$@"; echo
  "$@" > "$OUTD/$n.out" 2>&1
  RC=$?
  echo "RC[$n]=$RC"
  sed -n '1,80p' "$OUTD/$n.out" | sed 's/^/    | /'
}
contains() { grep -Fq -- "$2" "$1"; }          # file, literal
render_args() { sed -n 's/^ *- \(--.*\)$/\1/p' "$1" | LC_ALL=C sort; }
has_arg() { grep -Fxq -- "$2" "$1"; }          # file of args, exact line

cleanup() {
  local rc=$? drc lrc leftover
  trap - EXIT INT TERM HUP
  set +e
  say "CLEANUP (own cluster only: $CL)"
  if [ "$CLUSTER_ATTEMPTED" = 1 ]; then
    kind delete cluster --name "$CL" --kubeconfig "$KCFG" > "$OUTD/kind-delete.out" 2>&1; drc=$?
    echo "kind delete cluster --name $CL  rc=$drc"
    LIST=$(kind get clusters 2>"$OUTD/kind-list.err"); lrc=$?
    if [ "$lrc" -ne 0 ]; then
      CLEANUP_OK="FAILED(kind get clusters rc=$lrc: cannot verify deletion)"
    elif printf '%s\n' "$LIST" | grep -Fxq -- "$CL"; then
      kind delete cluster --name "$CL" --kubeconfig "$KCFG" > "$OUTD/kind-delete2.out" 2>&1
      LIST=$(kind get clusters 2>/dev/null)
      if printf '%s\n' "$LIST" | grep -Fxq -- "$CL"; then CLEANUP_OK="FAILED($CL STILL LISTED after 2 deletes)"; else CLEANUP_OK="OK(after retry)"; fi
    else
      CLEANUP_OK="OK"
    fi
    # liveness arm: the pre-existing clusters we must never touch are still all there.
    for p in $PRE_LIST; do
      if ! printf '%s\n' "$LIST" | grep -Fxq -- "$p"; then CLEANUP_OK="FAILED(pre-existing cluster $p is GONE)"; fi
    done
    leftover=$(docker ps -a --filter "name=^${CL}-" -q 2>/dev/null)
    [ -z "$leftover" ] || CLEANUP_OK="FAILED(docker containers named ${CL}-* remain: $leftover)"
    echo "clusters now: $(printf '%s' "$LIST" | tr '\n' ' ')"
  else
    CLEANUP_OK="OK(no cluster was attempted)"
  fi
  echo "CLEANUP: $CLEANUP_OK"
  local verdict="PASS"
  [ "$SAFE_FAIL" -eq 0 ] && [ -z "$ABORTED" ] || verdict="FAIL"
  case "$CLEANUP_OK" in OK*) ;; *) verdict="FAIL" ;; esac
  [ "$PRED_FAIL" -eq 0 ] || verdict="FAIL"
  [ "$rc" -eq 0 ] || verdict="FAIL"
  # DENOMINATOR ASSERTION: a run that made no checks, or evaluated no predictions, is NOT a pass.
  # An empty check set satisfies every "zero failures" test vacuously; demanding a floor is the
  # only thing that distinguishes "nothing was wrong" from "nothing was looked at".
  if [ "$NCHECK" -lt "$MIN_CHECKS" ] || [ "$PRED_N" -lt "$MIN_PREDICTIONS" ]; then
    verdict="FAIL"
    echo "DENOMINATOR: checks=$NCHECK (floor $MIN_CHECKS) predictions=$PRED_N (floor $MIN_PREDICTIONS) -- too few to conclude anything"
  fi
  echo "FINAL: $verdict  checks=$NCHECK safety_failures=$SAFE_FAIL predictions_failed=$PRED_FAIL/$PRED_N cleanup=$CLEANUP_OK aborted=[${ABORTED:-no}] outputs=$OUTD"
  [ "$verdict" = PASS ] && exit 0
  exit 1
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# ---------------------------------------------------------------- 1. preflight
say "PREFLIGHT"
echo "credential env assertion: passed at top of script (no CF_*/CLOUDFLARE* variable set)"
for t in kind "$HELM_BIN" kubectl jq python3 docker diff; do command -v "$t" > /dev/null || die "missing tool: $t"; done
echo "helm binary: $(command -v "$HELM_BIN")  $("$HELM_BIN" version --short 2>&1)"
# PICK AN INTERPRETER WHOSE -I CAN IMPORT yaml.
# `python3 -I` drops USER site-packages. On this machine /usr/bin/python3 keeps PyYAML in the
# user site (so -I FAILS) while the Homebrew interpreter has it in the main site (so -I works).
# Which one `python3` resolves to depends purely on PATH order, so a bare `python3 -I` makes the
# whole run PASS or ABORT for a reason unrelated to external-dns. Search, do not trust PATH.
PYI=""
for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 "$(command -v python3 || true)"; do
  [ -n "$cand" ] && [ -x "$cand" ] || continue
  if "$cand" -I -c 'import yaml, json' >/dev/null 2>&1; then PYI="$cand"; break; fi
done
if [ -z "$PYI" ]; then
  ABORTED="no python3 whose -I can import yaml (tried homebrew, local, system, PATH)"
  SAFE_FAIL=$((SAFE_FAIL+1))
  echo "ABORT: $ABORTED" >&2
  exit 2
fi
echo "interpreter for -I work: $PYI ($("$PYI" -V 2>&1))"
if [ "${REHEARSAL_SKIP_LOAD_GATE:-}" = "1" ]; then
  echo "load gate SKIPPED DELIBERATELY: REHEARSAL_SKIP_LOAD_GATE=1 (intended for an isolated CI runner only; a local run leaves it unset)"
else
LOAD1=$(LC_ALL=C sysctl -n vm.loadavg | tr -d '{}' | awk '{print $1}')
echo "load1 at start = $LOAD1 (HEAVY-JOBS.md local-kind gate: < 8)"
awk -v l="$LOAD1" 'BEGIN{exit !(l+0 < 8)}' || die "load1=$LOAD1 >= 8: local kind is gated; move this run to CI (recorded, not waived)"
fi
case "$CL" in extdns-adopt-*) ;; *) die "cluster name $CL lacks the extdns-adopt- prefix" ;; esac
for p in $PROTECTED; do [ "$CL" != "$p" ] || die "cluster name collides with protected $p"; done
PRE_LIST=$(kind get clusters 2>"$OUTD/kind-list-pre.err") || die "kind get clusters failed before create"
echo "pre-existing kind clusters: $(printf '%s' "$PRE_LIST" | tr '\n' ' ')"
printf '%s\n' "$PRE_LIST" | grep -Fxq -- "$CL" && die "cluster name $CL already exists"
for p in $PROTECTED; do printf '%s\n' "$PRE_LIST" | grep -Fxq -- "$p" || echo "note: protected cluster $p is not present (it was absent before this run)"; done
echo "own cluster: $CL   context: $CTX   kubeconfig: $KCFG   workdir: $WORK"

# ---------------------------------------------------------------- 2. OFFLINE: chart diff + render matrix (no cluster)
say "S0 OFFLINE: pull both charts, diff values/schema, render matrix (helm pull/template only; no cluster)"
for v in $V_OLD $V_NEW; do
  run "pull-$v" "$HELM_BIN" pull "$OCI" --version "$v" --untar --untardir "$CHARTS/$v"
  [ "$RC" -eq 0 ] || die "helm pull $v failed"
  [ -f "$CHARTS/$v/external-dns/Chart.yaml" ] || die "pulled chart $v has no Chart.yaml"
done
"$PYI" -I - "$CHARTS/$V_OLD/external-dns" "$CHARTS/$V_NEW/external-dns" > "$OUTD/chartdiff.kv" <<'PY'
import json, sys, yaml
a, b = sys.argv[1], sys.argv[2]
def leaves(o, p=''):
    if isinstance(o, dict) and o:
        for k, v in o.items():
            yield from leaves(v, p + '/' + k)
    else:
        yield p, json.dumps(o)
def props(o, p=''):
    if isinstance(o, dict):
        for k, v in o.get('properties', {}).items():
            yield p + '/' + k
            yield from props(v, p + '/' + k)
        if 'items' in o:
            yield from props(o['items'], p + '/[]')
L = [dict(leaves(yaml.safe_load(open(d + '/values.yaml')))) for d in (a, b)]
S = [set(props(json.load(open(d + '/values.schema.json')))) for d in (a, b)]
print('leaves_old=%d' % len(L[0])); print('leaves_new=%d' % len(L[1]))
print('leaves_added=%s' % ','.join(sorted(set(L[1]) - set(L[0]))))
print('leaves_removed=%s' % ','.join(sorted(set(L[0]) - set(L[1]))))
print('leaves_changed=%s' % ','.join('%s:%s->%s' % (k, L[0][k], L[1][k]) for k in sorted(L[0]) if k in L[1] and L[0][k] != L[1][k]))
print('schema_old=%d' % len(S[0])); print('schema_new=%d' % len(S[1]))
print('schema_added=%s' % ','.join(sorted(S[1] - S[0])))
print('schema_removed=%s' % ','.join(sorted(S[0] - S[1])))
PY
[ "$?" -eq 0 ] || die "chart diff python failed"
cat "$OUTD/chartdiff.kv"
kv() { grep -m1 "^$1=" "$OUTD/chartdiff.kv" | cut -d= -f2-; }
check PREDICT D1 "values.yaml leaf count 0.7.0" 6 "$(kv leaves_old)"
check PREDICT D2 "values.yaml leaf count 0.10.0" 6 "$(kv leaves_new)"
check PREDICT D3 "values.yaml leaves added" "" "$(kv leaves_added)"
check PREDICT D4 "values.yaml leaves removed" "" "$(kv leaves_removed)"
check PREDICT D5 "values.yaml leaves changed (ONE: policy default)" '/external-dns/policy:"upsert-only"->"sync"' "$(kv leaves_changed)"
check PREDICT D6 "values.schema.json property count old/new equal 14/14" "14/14" "$(kv schema_old)/$(kv schema_new)"
check PREDICT D7 "schema properties added/removed" "/" "$(kv schema_added)/$(kv schema_removed)"
run diff-rq diff -rq "$CHARTS/$V_OLD/external-dns" "$CHARTS/$V_NEW/external-dns"
# diff -rq exits 1 when files differ; expected set = Chart.lock, Chart.yaml, values.yaml. templates/ + schema identical.
DIFFFILES=$(sed -n 's/^Files .*\/\(.*\) and .* differ$/\1/p' "$OUTD/diff-rq.out" | LC_ALL=C sort | tr '\n' ' ')
check PREDICT D8 "files that differ between the two chart trees (guards.yaml + schema identical)" "Chart.lock Chart.yaml values.yaml " "$DIFFFILES"

# values files
cat > "$WORK/values-demo-shape.yaml" <<E
external-dns:
  provider:
    name: cloudflare
  domainFilters:
    - example.invalid
  policy: upsert-only
  sources:
    - gateway-httproute
    - service
  txtOwnerId: cmp-krateo-dev
  env:
    - name: CF_API_TOKEN
      valueFrom:
        secretKeyRef:
          name: $ABSENT_SECRET
          key: api-token
E
# same, but the `policy:` line is NOT restated (tests the silent default change)
grep -v '^  policy:' "$WORK/values-demo-shape.yaml" > "$WORK/values-no-policy.yaml"
# what the installer's top-level externalDns block forcePaths into spec["external-dns"] with an UNSET CR (chart/values.yaml defaults)
cat > "$WORK/values-installer-default.yaml" <<'E'
external-dns:
  provider:
    name: cloudflare
  domainFilters: []
  policy: upsert-only
  sources:
    - service
    - gateway-httproute
  txtOwnerId: ""
  env: []
E
# owner + env restated, domainFilters empty, policy NOT restated
cat > "$WORK/values-owner-nofilter-nopolicy.yaml" <<E
external-dns:
  provider:
    name: cloudflare
  domainFilters: []
  sources:
    - gateway-httproute
    - service
  txtOwnerId: cmp-krateo-dev
  env:
    - name: CF_API_TOKEN
      valueFrom:
        secretKeyRef:
          name: $ABSENT_SECRET
          key: api-token
E
echo "values used for the hand install (exact):"; sed 's/^/    | /' "$WORK/values-demo-shape.yaml"

tmpl() { # name chartver valuesfile|-
  local n=$1 v=$2 f=$3
  if [ "$f" = "-" ]; then run "$n" "$HELM_BIN" template "$REL" "$CHARTS/$v/external-dns" -n "$NS"
  else run "$n" "$HELM_BIN" template "$REL" "$CHARTS/$v/external-dns" -n "$NS" -f "$f"; fi
}
say "S0.a full restate: 0.7.0 and 0.10.0 must render identical Deployment args"
tmpl r-a-old $V_OLD "$WORK/values-demo-shape.yaml"; RA_OLD=$RC
tmpl r-a-new $V_NEW "$WORK/values-demo-shape.yaml"; RA_NEW=$RC
check PREDICT R1 "full-restate render rc old/new" "0/0" "$RA_OLD/$RA_NEW"
render_args "$OUTD/r-a-old.out" > "$OUTD/r-a-old.args"; render_args "$OUTD/r-a-new.out" > "$OUTD/r-a-new.args"
NARGS=$(wc -l < "$OUTD/r-a-new.args" | tr -d ' ')
check PREDICT R2 "args rendered at 0.10.0 (liveness: non-trivial arg list)" 10 "$NARGS"
diff "$OUTD/r-a-old.args" "$OUTD/r-a-new.args" > "$OUTD/r-a.argdiff" 2>&1; check PREDICT R3 "arg diff 0.7.0 vs 0.10.0 (diff rc 0 = identical)" 0 $?
diff "$OUTD/r-a-old.out" "$OUTD/r-a-new.out" > "$OUTD/r-a.fulldiff" 2>&1; check PREDICT R4 "whole rendered manifest diff 0.7.0 vs 0.10.0 (rc 0 = byte-identical)" 0 $?

say "S0.b policy NOT restated (domainFilters+txtOwnerId+env restated): THE SILENT DEFAULT CHANGE"
tmpl r-b-old $V_OLD "$WORK/values-no-policy.yaml"; RB_OLD=$RC
tmpl r-b-new $V_NEW "$WORK/values-no-policy.yaml"; RB_NEW=$RC
check PREDICT R5 "render rc old/new" "0/0" "$RB_OLD/$RB_NEW"
render_args "$OUTD/r-b-old.out" > "$OUTD/r-b-old.args"; render_args "$OUTD/r-b-new.out" > "$OUTD/r-b-new.args"
has_arg "$OUTD/r-b-old.args" "--policy=upsert-only"; check PREDICT R6 "0.7.0 default policy arg is --policy=upsert-only (rc)" 0 $?
has_arg "$OUTD/r-b-new.args" "--policy=sync";        check PREDICT R7 "0.10.0 default policy arg is --policy=sync (rc) -- the flip" 0 $?
has_arg "$OUTD/r-b-new.args" "--txt-owner-id=cmp-krateo-dev"; check PREDICT R8 "0.10.0 still carries restated owner id (rc)" 0 $?
has_arg "$OUTD/r-b-new.args" "--domain-filter=example.invalid"; check PREDICT R9 "0.10.0 still carries restated domain filter (rc)" 0 $?

say "S0.c nothing restated (no -f): both charts' guards must refuse; nothing renders"
tmpl r-c-old $V_OLD -; RC_OLD=$RC
tmpl r-c-new $V_NEW -; RC_NEW=$RC
check PREDICT R10 "render rc old/new is NONZERO/NONZERO (1/1)" "1/1" "$RC_OLD/$RC_NEW"
contains "$OUTD/r-c-new.out" "external-dns.txtOwnerId is required"; check PREDICT R11 "0.10.0 refusal names txtOwnerId (rc)" 0 $?
contains "$OUTD/r-c-old.out" "external-dns.txtOwnerId is required"; check PREDICT R12 "0.7.0 refusal names txtOwnerId (rc)" 0 $?

say "S0.d installer-default block (policy upsert-only, EMPTY txtOwnerId/domainFilters/env): guard must refuse"
tmpl r-d-new $V_NEW "$WORK/values-installer-default.yaml"; check PREDICT R13 "0.10.0 render rc with installer-default block" 1 "$RC"
contains "$OUTD/r-d-new.out" "external-dns.txtOwnerId is required"; check PREDICT R14 "refusal names txtOwnerId (rc)" 0 $?

say "S0.e owner+env restated, domainFilters EMPTY, policy NOT restated: sync+empty filter must be refused at 0.10.0"
tmpl r-e-old $V_OLD "$WORK/values-owner-nofilter-nopolicy.yaml"; RE_OLD=$RC
tmpl r-e-new $V_NEW "$WORK/values-owner-nofilter-nopolicy.yaml"; RE_NEW=$RC
check PREDICT R15 "render rc old/new (0.7.0 renders, 0.10.0 refuses)" "0/1" "$RE_OLD/$RE_NEW"
contains "$OUTD/r-e-new.out" "policy=sync with empty domainFilters"; check PREDICT R16 "0.10.0 refusal names sync+empty domainFilters (rc)" 0 $?
render_args "$OUTD/r-e-old.out" > "$OUTD/r-e-old.args"
has_arg "$OUTD/r-e-old.args" "--policy=upsert-only"; check PREDICT R17 "0.7.0 with no filter renders upsert-only (rc)" 0 $?
grep -q -- '--domain-filter' "$OUTD/r-e-old.args"; check PREDICT R18 "0.7.0 with no filter has NO --domain-filter arg (grep rc 1 = absent)" 1 $?

# ---------------------------------------------------------------- 3. STEP 1: create the kind cluster
say "STEP 1: create kind cluster $CL (own kubeconfig, through heavy slot already held)"
CLUSTER_ATTEMPTED=1
run kind-create kind create cluster --name "$CL" --kubeconfig "$KCFG" --wait 180s
[ "$RC" -eq 0 ] || die "kind create cluster failed rc=$RC"
CTXS=$(kubectl --kubeconfig "$KCFG" config get-contexts -o name 2>"$OUTD/ctx.err")
check SAFETY S1 "the private kubeconfig holds exactly our one context" "$CTX" "$CTXS"
NODES=$("${KUBE[@]}" get nodes -o json 2>"$OUTD/nodes.err" | jq -r '[.items[]|select(.status.conditions[]|select(.type=="Ready" and .status=="True"))]|length')
check SAFETY S2 "ready node count in OUR cluster" 1 "$NODES"
echo "node image: $("${KUBE[@]}" get nodes -o jsonpath='{.items[0].status.nodeInfo.kubeletVersion}' 2>/dev/null)"

# ---------------------------------------------------------------- helpers needing the cluster
rel_row() { # ns name -> "revision chart status"
  "${HELM[@]}" list -n "$1" -o json 2>"$OUTD/helmlist.err" | jq -r --arg n "$2" '[.[]|select(.name==$n)|"\(.revision) \(.chart) \(.status)"]|join("|")'
}
assert_inert() { # tag ns selector : a pod must exist, must never be Running, the credential Secret must be absent.
  local tag=$1 ns=$2 sel=$3 sec rc pj total running waiting i nrel
  sec=$("${KUBE[@]}" -n "$ns" get secret "$ABSENT_SECRET" --ignore-not-found -o name 2>"$OUTD/$tag.sec.err"); rc=$?
  [ "$rc" -eq 0 ] || die "[$tag] cannot query secrets in $ns (rc=$rc)"
  [ -z "$sec" ] || die "[$tag] SAFETY: Secret $ABSENT_SECRET EXISTS in $ns"
  nrel=$("${KUBE[@]}" -n "$ns" get secret -o name 2>/dev/null | grep -c '^secret/sh.helm.release.v1.')
  [ "$nrel" -ge 1 ] || die "[$tag] liveness: no helm release Secret listed in $ns, so the absence check above proves nothing"
  total=0; running=0; waiting=0
  for i in $(seq 1 36); do
    pj=$("${KUBE[@]}" -n "$ns" get pods -l "$sel" -o json 2>"$OUTD/$tag.pods.err") || die "[$tag] cannot list pods"
    total=$(printf '%s' "$pj" | jq '.items|length')
    running=$(printf '%s' "$pj" | jq '[.items[].status.containerStatuses[]?|select(.state.running)]|length')
    waiting=$(printf '%s' "$pj" | jq '[.items[].status.containerStatuses[]?|select(.state.waiting)]|length')
    [ "$running" -eq 0 ] || die "[$tag] SAFETY: a container is RUNNING in $ns/$rel although its credential Secret is absent"
    [ "$total" -ge 1 ] && [ "$waiting" -ge 1 ] && break
    sleep 5
  done
  [ "$total" -ge 1 ] && [ "$waiting" -ge 1 ] || die "[$tag] liveness: no pod with a waiting container observed in 180s (total=$total waiting=$waiting)"
  echo "[$tag] inert[$sel]: pods=$total running=0 waiting=$waiting reasons=$(printf '%s' "$pj" | jq -r '[.items[].status.containerStatuses[]?|.state.waiting.reason]|join(",")')  credential Secret absent; helm release secrets seen=$nrel"
}
snap() { # tag ns rel : object identity table (kind name uid | generation rv) from the release's own manifest + RS/pod uids
  local tag=$1 ns=$2 rel=$3
  "${HELM[@]}" get manifest "$rel" -n "$ns" > "$OUTD/$tag.manifest" 2>"$OUTD/$tag.manifest.err" || die "[$tag] helm get manifest failed"
  local expect; expect=$(grep -c '^kind:' "$OUTD/$tag.manifest")
  "${KUBE[@]}" -n "$ns" get -f "$OUTD/$tag.manifest" --no-headers \
     -o custom-columns='K:.kind,N:.metadata.name,UID:.metadata.uid,GEN:.metadata.generation,RV:.metadata.resourceVersion' \
     2>"$OUTD/$tag.objs.err" | LC_ALL=C sort > "$OUTD/$tag.objs.full" || true
  local got; got=$(wc -l < "$OUTD/$tag.objs.full" | tr -d ' ')
  [ "$expect" -ge 5 ] && [ "$got" = "$expect" ] || die "[$tag] snapshot liveness: manifest has $expect objects, kubectl returned $got"
  awk '{print $1, $2, $3}' "$OUTD/$tag.objs.full" > "$OUTD/$tag.objs"          # identity only (no gen / rv)
  "${KUBE[@]}" -n "$ns" get rs,pods -l "app.kubernetes.io/instance=$rel" --no-headers -o custom-columns='K:.kind,N:.metadata.name,UID:.metadata.uid' \
     2>"$OUTD/$tag.wl.err" | LC_ALL=C sort > "$OUTD/$tag.wl"
  [ -s "$OUTD/$tag.wl" ] || die "[$tag] snapshot liveness: no ReplicaSet/Pod found for $rel"
  echo "[$tag] snapshot: $got release objects + $(wc -l < "$OUTD/$tag.wl" | tr -d ' ') rs/pods"
}
depfacts() { # ns name -> writes $OUTD/$3.{args,labels,annotations,ownerrefs,gen}
  local ns=$1 name=$2 t=$3 dj
  dj=$("${KUBE[@]}" -n "$ns" get deploy "$name" -o json 2>"$OUTD/$t.dep.err") || die "[$t] cannot get deployment $name"
  printf '%s' "$dj" | jq -r '.spec.template.spec.containers[0].args[]' > "$OUTD/$t.args"
  printf '%s' "$dj" | jq -S '.metadata.labels' > "$OUTD/$t.labels"
  printf '%s' "$dj" | jq -S '.metadata.annotations' > "$OUTD/$t.annotations"
  printf '%s' "$dj" | jq -c '.metadata.ownerReferences // []' > "$OUTD/$t.ownerrefs"
  printf '%s' "$dj" | jq -r '.metadata.generation' > "$OUTD/$t.gen"
  printf '%s' "$dj" | jq -r '.spec.template.spec.containers[0].image' > "$OUTD/$t.image"
}

# ---------------------------------------------------------------- STEP 2: hand install 0.7.0
say "STEP 2: hand-install external-dns $V_OLD as release $REL in $NS (values: demo shape, dummy domain, NO real credential)"
run install-old "${HELM[@]}" install "$REL" "$OCI" --version "$V_OLD" -n "$NS" --create-namespace -f "$WORK/values-demo-shape.yaml"
check SAFETY S3 "helm install $V_OLD rc" 0 "$RC"
assert_inert after-install-old "$NS" "app.kubernetes.io/instance=$REL"

# ---------------------------------------------------------------- STEP 3: baseline
say "STEP 3: baseline"
check PREDICT B1 "release row (revision chart status)" "1 external-dns-0.7.0 deployed" "$(rel_row "$NS" "$REL")"
snap base "$NS" "$REL"
depfacts "$NS" "$REL" base
echo "--- Deployment args:"; sed 's/^/    | /' "$OUTD/base.args"
echo "--- Deployment labels:"; sed 's/^/    | /' "$OUTD/base.labels"
echo "--- Deployment annotations:"; sed 's/^/    | /' "$OUTD/base.annotations"
echo "--- Deployment ownerReferences: $(cat "$OUTD/base.ownerrefs")   image: $(cat "$OUTD/base.image")   generation: $(cat "$OUTD/base.gen")"
check PREDICT B2 "ownerReferences on the Deployment" "[]" "$(cat "$OUTD/base.ownerrefs")"
check PREDICT B3 "annotation meta.helm.sh/release-name" "$REL" "$(jq -r '."meta.helm.sh/release-name"' "$OUTD/base.annotations")"
check PREDICT B4 "annotation meta.helm.sh/release-namespace" "$NS" "$(jq -r '."meta.helm.sh/release-namespace"' "$OUTD/base.annotations")"
check PREDICT B5 "label app.kubernetes.io/managed-by" "Helm" "$(jq -r '."app.kubernetes.io/managed-by"' "$OUTD/base.labels")"
for a in --policy=upsert-only --txt-owner-id=cmp-krateo-dev --domain-filter=example.invalid --provider=cloudflare --source=gateway-httproute --source=service; do
  has_arg "$OUTD/base.args" "$a"; check PREDICT "B6" "baseline has arg $a (rc)" 0 $?
done
"${HELM[@]}" get values "$REL" -n "$NS" -a -o yaml > "$OUTD/base.values.yaml" 2>&1; echo "(release values recorded: $OUTD/base.values.yaml)"
"${HELM[@]}" history "$REL" -n "$NS" > "$OUTD/base.history" 2>&1; sed 's/^/    | /' "$OUTD/base.history"

# ---------------------------------------------------------------- STEP 4b first: dry-runs only (nothing applied)
say "STEP 4a: DRY-RUN ONLY (server-side, nothing applied): upgrade to $V_NEW with policy NOT restated, and with NO values at all"
run dry-nopolicy "${HELM[@]}" upgrade "$REL" "$OCI" --version "$V_NEW" -n "$NS" --dry-run=server -f "$WORK/values-no-policy.yaml"
check PREDICT P1 "dry-run (policy not restated) rc" 0 "$RC"
contains "$OUTD/dry-nopolicy.out" "--policy=sync"; check PREDICT P2 "dry-run manifest would deploy --policy=sync (rc) -- the silent flip, if values were not restated" 0 $?
# P3/P4 CORRECTED (CI run 49034581619 measured RC=0 and "Release ... has been upgraded"; the earlier prediction said "guard refuses").
# WHY it succeeds: `helm upgrade` with no -f/--set does NOT render against chart defaults. helm v3.20.2 pkg/action/upgrade.go reuseValues():
#   if !ResetValues && !ReuseValues && !ResetThenReuseValues && len(newVals)==0 && len(current.Config)>0 { newVals = current.Config }
# i.e. with no values supplied and a previous revision that carries user values, the previous revision's user-supplied values are copied forward.
# Revision 1 here was installed with -f values-demo-shape.yaml (txtOwnerId, env, domainFilters, policy=upsert-only), so the guards are satisfied.
# `helm template` (R10-R14) has no previous release, so it really does see chart defaults and the guards do refuse there. Same chart, different values source.
# Evidence level: the mechanism is READ from the pinned helm source; the manifest assertions P4a/P4b below are what confirm it at run time.
# The guard-refusal that P3/P4 originally meant to assert is kept as P3r/P4r by asking for chart defaults explicitly with --reset-values.
run dry-novalues "${HELM[@]}" upgrade "$REL" "$OCI" --version "$V_NEW" -n "$NS" --dry-run=server
check PREDICT P3 "dry-run with NO values: rc 0 (helm copies revision 1's user values forward; guards see them)" 0 "$RC"
contains "$OUTD/dry-novalues.out" "--txt-owner-id=cmp-krateo-dev"; check PREDICT P4a "...manifest carries revision 1's txtOwnerId (reuse proven, rc)" 0 $?
contains "$OUTD/dry-novalues.out" "--policy=upsert-only"; check PREDICT P4b "...and revision 1's policy=upsert-only, NOT the 0.10.0 default sync (rc)" 0 $?
run dry-reset "${HELM[@]}" upgrade "$REL" "$OCI" --version "$V_NEW" -n "$NS" --dry-run=server --reset-values
check PREDICT P3r "dry-run with --reset-values (chart defaults only): rc nonzero (guard refuses)" 1 "$RC"
contains "$OUTD/dry-reset.out" "external-dns.txtOwnerId is required"; check PREDICT P4r "...and names txtOwnerId (rc)" 0 $?
check PREDICT P5 "dry-runs did not create a revision" "1 external-dns-0.7.0 deployed" "$(rel_row "$NS" "$REL")"

# ---------------------------------------------------------------- STEP 4: the adoption measurement
say "STEP 4: helm upgrade $REL -> $V_NEW with equivalent values (the measurement)"
run upgrade-new "${HELM[@]}" upgrade "$REL" "$OCI" --version "$V_NEW" -n "$NS" -f "$WORK/values-demo-shape.yaml"
check PREDICT U1 "helm upgrade rc (0 = adopted, nonzero = errored)" 0 "$RC"
UP_RC=$RC
check PREDICT U2 "release row after upgrade (revision chart status)" "2 external-dns-0.10.0 deployed" "$(rel_row "$NS" "$REL")"
assert_inert after-upgrade "$NS" "app.kubernetes.io/instance=$REL"
snap up1 "$NS" "$REL"
depfacts "$NS" "$REL" up1
diff "$OUTD/base.objs" "$OUTD/up1.objs" > "$OUTD/up1.objdiff" 2>&1; OBJ_RC=$?
check PREDICT U3 "every release object has the SAME uid (diff rc 0 = none deleted/recreated)" 0 "$OBJ_RC"
diff "$OUTD/base.wl" "$OUTD/up1.wl" > "$OUTD/up1.wldiff" 2>&1; WL_RC=$?
check PREDICT U4 "ReplicaSet and Pod uids unchanged (rc 0 = no rollout, no restart)" 0 "$WL_RC"
diff "$OUTD/base.args" "$OUTD/up1.args" > /dev/null 2>&1; check PREDICT U5 "Deployment args unchanged (rc 0)" 0 $?
check PREDICT U6 "Deployment generation unchanged" "$(cat "$OUTD/base.gen")" "$(cat "$OUTD/up1.gen")"
check PREDICT U7 "meta.helm.sh annotations unchanged" "$(jq -c '{a:."meta.helm.sh/release-name",b:."meta.helm.sh/release-namespace"}' "$OUTD/base.annotations")" "$(jq -c '{a:."meta.helm.sh/release-name",b:."meta.helm.sh/release-namespace"}' "$OUTD/up1.annotations")"
check PREDICT U8 "Deployment ownerReferences still empty" "[]" "$(cat "$OUTD/up1.ownerrefs")"
"${HELM[@]}" get manifest "$REL" -n "$NS" --revision 1 > "$OUTD/rev1.manifest" 2>/dev/null
"${HELM[@]}" get manifest "$REL" -n "$NS" --revision 2 > "$OUTD/rev2.manifest" 2>/dev/null
diff "$OUTD/rev1.manifest" "$OUTD/rev2.manifest" > "$OUTD/rev1-2.diff" 2>&1; check PREDICT U9 "helm manifest rev1 vs rev2 identical (diff rc 0)" 0 $?
echo "--- rev1 vs rev2 manifest diff (lines: $(wc -l < "$OUTD/rev1-2.diff" | tr -d ' ')):"; sed -n '1,40p' "$OUTD/rev1-2.diff" | sed 's/^/    | /'
echo "--- generation / resourceVersion per object, before -> after:"; paste -d'|' "$OUTD/base.objs.full" "$OUTD/up1.objs.full" | sed 's/^/    | /'
if [ "$UP_RC" -ne 0 ]; then ADOPT4="ERRORED"; elif [ "$OBJ_RC" -ne 0 ]; then ADOPT4="ADOPTED-BUT-OBJECTS-RECREATED"; else ADOPT4="ADOPTED-IN-PLACE"; fi
echo "STEP4-OUTCOME: $ADOPT4"

# ---------------------------------------------------------------- STEP 5
say "STEP 5a: a SECOND 'helm install' of the same release name (NOT what the cdc does; shown because it is the naive path)"
run install-again "${HELM[@]}" install "$REL" "$OCI" --version "$V_NEW" -n "$NS" -f "$WORK/values-demo-shape.yaml"
check PREDICT X1 "second helm install rc (nonzero expected)" 1 "$RC"
contains "$OUTD/install-again.out" "cannot re-use a name that is still in use"; check PREDICT X2 "refusal text is 'cannot re-use a name that is still in use' (rc)" 0 $?
check PREDICT X3 "release unchanged by the refused install" "2 external-dns-0.10.0 deployed" "$(rel_row "$NS" "$REL")"

say "STEP 5b: APPROXIMATION OF THE CDC PATH (NOT the cdc): helm upgrade --take-ownership + a label post-renderer"
echo "Source read: composition-dynamic-controller internal/composition/composition.go (Create): GetRelease(releaseName); if it exists -> hc.Upgrade(...)"
echo "  with ActionConfig.TakeOwnership=true, a label post-renderer, values from the CR spec, no Force, no Wait. Else Install. plumbing helm/v3 applyUpgradeConfig maps"
echo "  TakeOwnership -> action.Upgrade.TakeOwnership. So the CLI equivalent below runs the SAME helm action, but the cdc binary, its Go SDK client, its real label set,"
echo "  its injected global values, and the CompositionDefinition/Composition CRs are NOT exercised here."
cat > "$WORK/postrender.py" <<'PY'
import sys, yaml
docs = [d for d in yaml.safe_load_all(sys.stdin.read()) if d]
for d in docs:
    d.setdefault('metadata', {}).setdefault('labels', {})['rehearsal.krateo.io/postrender'] = 'cdc-approximation'
sys.stdout.write(yaml.safe_dump_all(docs, default_flow_style=False))
PY
printf '#!/bin/sh\nexec %s -I %s\n' "$PYI" "$WORK/postrender.py" > "$WORK/postrender.sh"; chmod 700 "$WORK/postrender.sh"
run upgrade-cdcish "${HELM[@]}" upgrade "$REL" "$OCI" --version "$V_NEW" -n "$NS" -f "$WORK/values-demo-shape.yaml" --take-ownership --post-renderer "$WORK/postrender.sh"
check PREDICT C1 "approx-cdc upgrade rc" 0 "$RC"
check PREDICT C2 "release row (revision chart status)" "3 external-dns-0.10.0 deployed" "$(rel_row "$NS" "$REL")"
assert_inert after-cdcish "$NS" "app.kubernetes.io/instance=$REL"
snap up2 "$NS" "$REL"; depfacts "$NS" "$REL" up2
diff "$OUTD/base.objs" "$OUTD/up2.objs" > /dev/null 2>&1; check PREDICT C3 "object uids still identical to baseline (rc 0)" 0 $?
diff "$OUTD/base.wl" "$OUTD/up2.wl" > /dev/null 2>&1; check PREDICT C4 "ReplicaSet/Pod uids still identical to baseline (rc 0)" 0 $?
check PREDICT C5 "post-rendered label present on the Deployment" "cdc-approximation" "$(jq -r '."rehearsal.krateo.io/postrender"' "$OUTD/up2.labels")"
diff "$OUTD/base.args" "$OUTD/up2.args" > /dev/null 2>&1; check PREDICT C6 "Deployment args unchanged (rc 0)" 0 $?

say "STEP 5c: DIFFERENT OWNER. Release extdns-legacy ($V_OLD) owns objects; a different release extdns-new ($V_NEW) tries the same object names in the same namespace"
FN="external-dns.fullnameOverride=shared-edns"
run legacy-install "${HELM[@]}" install extdns-legacy "$OCI" --version "$V_OLD" -n "$LNS" --create-namespace -f "$WORK/values-demo-shape.yaml" --set "$FN" --set external-dns.txtOwnerId=rehearsal-legacy
check SAFETY S4 "legacy install rc" 0 "$RC"
assert_inert legacy-up "$LNS" "app.kubernetes.io/instance=extdns-legacy"
snap lg0 "$LNS" extdns-legacy
run new-noadopt "${HELM[@]}" install extdns-new "$OCI" --version "$V_NEW" -n "$LNS" -f "$WORK/values-demo-shape.yaml" --set "$FN" --set external-dns.txtOwnerId=rehearsal-new
check PREDICT O1 "install of a different release over foreign-owned names, rc (nonzero expected)" 1 "$RC"
contains "$OUTD/new-noadopt.out" "invalid ownership metadata"; check PREDICT O2 "refusal is 'invalid ownership metadata' (rc)" 0 $?
check PREDICT O3 "no extdns-new release was recorded" "" "$(rel_row "$LNS" extdns-new)"
run new-adopt "${HELM[@]}" install extdns-new "$OCI" --version "$V_NEW" -n "$LNS" -f "$WORK/values-demo-shape.yaml" --set "$FN" --set external-dns.txtOwnerId=rehearsal-new --take-ownership
# NB: the Deployment selector embeds app.kubernetes.io/instance=<release>, which is immutable, so this MAY be refused (selector change). Recorded as measured either way.
ADOPT_RC_O4=$RC
# O4 is the adoption attempt itself. O5-O8 describe the adopter release and what it did to the foreign objects, so they have
# nothing to describe when O4 was refused. Same idiom as O9: N/A, printed, NOT counted, never a pass; the observed value stays visible.
# (CI run 49034581619: O4 rc=1, immutable Deployment selector embeds the release name; O5-O8 all failed as consequences.)
cascade_na() { # id desc observed
  echo "CHECK[PREDICT][$1] N/A   $2: install --take-ownership rc=$ADOPT_RC_O4 (adoption refused, as O4 predicts), so there is no adopter to measure; NOT counted, NOT a pass. observed: $3"
}
# O4 PREDICTION CORRECTED: rc 1, with the cause asserted. A DIFFERENT release name can never adopt these objects: the Deployment selector
# embeds app.kubernetes.io/instance=<release> and spec.selector is immutable in Kubernetes. This is a Kubernetes invariant, not a product
# defect; do not "fix" it. rc alone is not enough (a bad chart ref or a timeout is also rc 1), so the error text must name the selector.
# Substrings taken from CI run 49034581619 (helm v3.20.2): `... Deployment.apps "shared-edns" is invalid: spec.selector: Invalid value: {...}: field is immutable`.
check PREDICT O4 "install --take-ownership by a different release name: rc 1 (immutable selector)" 1 "$RC"
{ contains "$OUTD/new-adopt.out" "spec.selector" && contains "$OUTD/new-adopt.out" "field is immutable"; }; check PREDICT O4b "...and the error names spec.selector / field is immutable (rc)" 0 $?
if [ "$ADOPT_RC_O4" != 0 ]; then cascade_na O5 "extdns-new row" "[$(rel_row "$LNS" extdns-new)]"
else check PREDICT O5 "extdns-new row" "1 external-dns-0.10.0 deployed" "$(rel_row "$LNS" extdns-new)"; fi
assert_inert legacy-after "$LNS" "app.kubernetes.io/name=external-dns"   # name label, not instance: instance differs between the two releases
SHARED_DEP=$("${KUBE[@]}" -n "$LNS" get deploy shared-edns -o json 2>"$OUTD/lg.dep.err")
O6_GOT=$(printf '%s' "$SHARED_DEP" | jq -r '.metadata.annotations["meta.helm.sh/release-name"]')
if [ "$ADOPT_RC_O4" != 0 ]; then cascade_na O6 "Deployment release-name annotation flipped to the adopter" "[$O6_GOT]"
else check PREDICT O6 "Deployment release-name annotation flipped to the adopter" "extdns-new" "$O6_GOT"; fi
"${KUBE[@]}" -n "$LNS" get -f "$OUTD/lg0.manifest" --no-headers -o custom-columns='K:.kind,N:.metadata.name,UID:.metadata.uid' 2>/dev/null | LC_ALL=C sort > "$OUTD/lg1.objs"
diff "$OUTD/lg0.objs" "$OUTD/lg1.objs" > /dev/null 2>&1; O7_RC=$?
if [ "$ADOPT_RC_O4" != 0 ]; then cascade_na O7 "adopted objects keep their uid" "[diff rc=$O7_RC]"
else check PREDICT O7 "adopted objects keep their uid (rc 0 = adopted, not recreated)" 0 "$O7_RC"; fi
echo "extdns-legacy now: $(rel_row "$LNS" extdns-legacy)   (it still lists these objects in its manifest; DUAL CLAIM; helm uninstall of it would be the hazard and is deliberately NOT run)"

# ---- O8/O9: adopter STATUS and NO DUAL CLAIM. Measured gap (CI run 48991075259): `helm install --take-ownership` exited 1
# (immutable Deployment selector) AND STILL recorded extdns-new as `failed`, while extdns-legacy (`deployed`) kept the same
# objects in its manifest: two releases claiming one object. An exit-code check, or an objects-still-exist check, passes over that.
# The classifiers below read FILES, so each arm is driven twice: once on the live cluster, once on a fixture built to be bad.
rel_status() { # helm-list-json-file release -> deployed | failed | <other helm status> | none (no row at all) | multiple | unreadable
  local out
  out=$(jq -r --arg n "$2" '[.[]|select(.name==$n)]|if length==0 then "none" elif length>1 then "multiple" else (.[0].status // "unreadable") end' "$1" 2>/dev/null) || { echo unreadable; return; }
  echo "${out:-unreadable}"
}
manifest_objs() { # helm-manifest-file -> sorted unique "Kind name" lines (top-level kind, metadata.name)
  awk '/^kind:/{k=$2; m=0} /^metadata:/{m=1; next} m && /^  name:/{n=$2; gsub(/"/,"",n); print k, n; m=0}' "$1" | LC_ALL=C sort -u
}
kn_join() { LC_ALL=C sort -u | tr ' ' '/' | paste -sd, -; }   # stdin "Kind name" lines -> Kind/name,Kind/name
still_listed() { # old-release-manifest-file adopted-objs-file("Kind name Uid" lines) -> "Kind/name,..." still listed in the old manifest, NONE, or UNREADABLE
  local a b r
  a=$(mktemp "$WORK/sl.XXXXXX"); b=$(mktemp "$WORK/sl.XXXXXX")
  manifest_objs "$1" > "$a"; awk '{print $1, $2}' "$2" | LC_ALL=C sort -u > "$b"
  if [ ! -s "$a" ] || [ ! -s "$b" ]; then rm -f "$a" "$b"; echo "UNREADABLE"; return; fi   # an empty side proves nothing: never NONE
  r=$(LC_ALL=C comm -12 "$a" "$b" | kn_join); rm -f "$a" "$b"
  echo "${r:-NONE}"
}
say "STEP 5d: O8 adopter release STATUS (read from helm list, NOT from the exit code) and O9 NO DUAL CLAIM"
echo "three outcomes are kept distinct: deployed | failed | none (no release recorded); anything else is printed as itself"
# NO --all: the CI runner's helm v4.3.2 answers `unknown flag: --all` (run 48992360410: rc=1, O8 read `unreadable`). Plain `helm list` is
# what rel_row uses and it listed this very release as `failed` in the same run (O5), so failed AND deployed releases are both visible.
# A release in a transient state (pending-*, uninstalling) would read as `none`; none of the rehearsal's paths leaves one.
"${HELM[@]}" list -n "$LNS" -o json > "$OUTD/lg-list-new.json" 2>"$OUTD/lg-list-new.err"; LIST_RC=$?
echo "helm list -n $LNS rc=$LIST_RC"; sed 's/^/    | /' "$OUTD/lg-list-new.json"
[ "$LIST_RC" -eq 0 ] || echo "helm list FAILED rc=$LIST_RC, stderr first line: $(sed -n '1p' "$OUTD/lg-list-new.err")"
[ "$LIST_RC" -eq 0 ] || echo "" > "$OUTD/lg-list-new.json"      # a failed list reads as "unreadable", never as "none"
ADOPT_STATUS=$(rel_status "$OUTD/lg-list-new.json" extdns-new)
# O8 N/A only when O4 itself was refused. rc=0 with a non-deployed status is NOT a cascade: it must still be counted and can fail.
if [ "$ADOPT_RC_O4" != 0 ]; then cascade_na O8 "adopter extdns-new release status is deployed" "[$ADOPT_STATUS] (failed here is the dual claim described above)"
else check PREDICT O8 "adopter extdns-new release status is deployed (deployed | failed | none are three outcomes; got= says which)" "deployed" "$ADOPT_STATUS"; fi
"${HELM[@]}" get manifest extdns-legacy -n "$LNS" > "$OUTD/lg-old-after.manifest" 2>"$OUTD/lg-old-after.err"; OLDM_RC=$?
if [ "$ADOPT_RC_O4" != 0 ] || [ "$ADOPT_STATUS" != deployed ]; then
  # N/A is printed as N/A and is NOT counted in checks/predictions: it can never read as a pass.
  echo "CHECK[PREDICT][O9] N/A   adoption was not successful (install rc=$ADOPT_RC_O4, adopter status=$ADOPT_STATUS): no dual-claim assertion made, NOT counted, NOT a pass. If status=failed the dual claim is real: see O8."
else
  echo "helm get manifest extdns-legacy rc=$OLDM_RC"
  check PREDICT O9 "after a successful adoption extdns-legacy no longer lists any adopted object (NONE expected; else the Kind/name still listed)" "NONE" "$(still_listed "$OUTD/lg-old-after.manifest" "$OUTD/lg0.objs")"
fi
say "STEP 5e: NEGATIVE CONTROLS for O8/O9 (fixtures built to be bad; each classifier must detect them)"
printf '%s\n' '[{"name":"extdns-new","namespace":"x","revision":"1","status":"failed","chart":"external-dns-0.10.0"}]' > "$WORK/fx-list-failed.json"
printf '%s\n' '[{"name":"extdns-new","namespace":"x","revision":"1","status":"deployed","chart":"external-dns-0.10.0"}]' > "$WORK/fx-list-deployed.json"
printf '%s\n' '[{"name":"someone-else","namespace":"x","revision":"1","status":"deployed","chart":"external-dns-0.10.0"}]' > "$WORK/fx-list-none.json"
printf '[]\n' > "$WORK/fx-list-empty.json"
printf 'not json\n' > "$WORK/fx-list-bad.json"
check PREDICT O8c1 "CONTROL: O8 classifier handed a FAILED release says failed (so O8 FAILS on it)" "failed" "$(rel_status "$WORK/fx-list-failed.json" extdns-new)"
check PREDICT O8c2 "CONTROL: O8 classifier handed no row for the release says none, not deployed (so O8 FAILS on it)" "none" "$(rel_status "$WORK/fx-list-none.json" extdns-new)"
check PREDICT O8c3 "CONTROL: O8 classifier handed an empty list says none" "none" "$(rel_status "$WORK/fx-list-empty.json" extdns-new)"
check PREDICT O8c4 "CONTROL: O8 classifier handed unparseable output says unreadable, not none or deployed" "unreadable" "$(rel_status "$WORK/fx-list-bad.json" extdns-new)"
check PREDICT O8c5 "CONTROL: O8 classifier handed a deployed release says deployed (the arm CAN pass)" "deployed" "$(rel_status "$WORK/fx-list-deployed.json" extdns-new)"
# O9 control: lg0.manifest is the REAL pre-adoption legacy manifest (snap asserted >=5 objects): exactly an old release that still lists every adopted name.
LG0_NAMES=$(awk '{print $1, $2}' "$OUTD/lg0.objs" | kn_join)
check PREDICT O9c1 "CONTROL: O9 handed an old manifest that STILL lists the adopted objects names them all (so O9 FAILS on it)" "$LG0_NAMES" "$(still_listed "$OUTD/lg0.manifest" "$OUTD/lg0.objs")"
printf '%s\n' '---' 'apiVersion: v1' 'kind: ServiceAccount' 'metadata:' '  name: unrelated' > "$WORK/fx-old-clean.manifest"
: > "$WORK/fx-old-empty.manifest"
check PREDICT O9c2 "CONTROL: O9 handed a manifest listing none of the adopted names says NONE (the arm CAN pass)" "NONE" "$(still_listed "$WORK/fx-old-clean.manifest" "$OUTD/lg0.objs")"
check PREDICT O9c3 "CONTROL: O9 handed an EMPTY old manifest says UNREADABLE, never NONE (no pass by absence)" "UNREADABLE" "$(still_listed "$WORK/fx-old-empty.manifest" "$OUTD/lg0.objs")"

# ---------------------------------------------------------------- summary
say "SUMMARY (facts, then verdict lines)"
echo "STEP4-OUTCOME: $ADOPT4"
echo "chart defaults 0.7.0 -> 0.10.0: leaves $(kv leaves_old)->$(kv leaves_new), changed: $(kv leaves_changed); schema props $(kv schema_old)->$(kv schema_new), added=[$(kv schema_added)] removed=[$(kv schema_removed)]"
echo "SILENT-SYNC-FLIP (policy not restated, owner+filter restated): see R7/P2; (owner restated, filter EMPTY): refused at 0.10.0 by guards.yaml, see R15/R16; (nothing restated, or installer-default empty block): refused, see R10/R13"
echo "NOT TESTED: the real cdc binary; a Composition/CompositionDefinition; DNS behaviour; a live Cloudflare zone; GKE; the demo cluster's actual release values (assumed from the brief)."
exit 0
