#!/usr/bin/env python3
"""Capture a roll baseline that can actually be DIFFED afterwards, and diff two captures.

WHY THIS EXISTS. On 2026-11-16 I rolled krateo-057 to 0.3.671 with what I thought was a thorough
pre-roll baseline: the installer's helm revision, the release COUNT, the composition count, the
condition census, pod states and the specific component versions that had to move. Every one of
those was useful. Then frontend asked me to confirm their portal-line signature:

    all 17 BuilderPublish compositions at composition.krateo.io/v1-8-129   -> I could answer
    each release's latest revision exactly ONE above its pre-roll revision -> I COULD NOT
    status.managed unchanged per composition                               -> I COULD NOT

The two I could not answer were not harder to measure. I simply had not captured the PER-OBJECT
values, only the aggregates. And the current revisions are not uniform (72, 73, 75, 76, 79, 80, 81,
83, 84, 87, 217 across the 17), so there is no shortcut and no way to reconstruct them: I would be
guessing at sixteen different previous numbers.

A BASELINE IS ONE-SHOT. The window to capture it closed when helm returned, and a predicate with no
pre-roll value cannot be checked afterwards -- not with more effort, not at all. frontend's reply
is the rule: "a predicate with no pre-roll value can't be checked afterwards." They are not counting
today's revision half as a pass, correctly.

WHAT IT CAPTURES, which is exactly what frontend asked for so their signatures become checkable:

    per helm release      name, namespace, chart, chart version, latest revision, status
    per composition       apiVersion AND the krateo.io/composition-version label (they are
                          different things -- see the capture comment), status.managed COUNT,
                          Ready status + reason, Synced,
                          uid (so a recreate is distinguishable from an update)
    per CRD               creationTimestamp (the ONLY field that attributes a CRD to a roll), the
                          served version names, status.storedVersions, and the
                          krateo.io/composition-* labels -- never the schema. Added 2026-11-29
                          because 0.3.731 created four cluster-scoped CRDs this tool did not see.

The uid is mine, not theirs: without it "updated in place" and "deleted and recreated with the same
name" look identical in every other field, and I have already made that mistake today in the
opposite direction by reading creationTimestamp as a write time.

WHAT IT DELIBERATELY DOES NOT CAPTURE: anything inside a Secret. Secret NAMES and their data KEY
NAMES are recorded, never a value. For "was this credential touched", the answer is
`managedFields[].time` plus the fieldsV1 key set, which this tool records for Secrets it is asked
about -- and even then "written" is not "changed", because a controller re-applying identical bytes
produces the same trace.

    python3 hack/roll-snapshot.py capture --context <ctx> -o pre.json
    python3 hack/roll-snapshot.py capture --context <ctx> -o post.json
    python3 hack/roll-snapshot.py diff pre.json post.json
    python3 hack/roll-snapshot.py diff pre.json post.json --expect-release-revision-delta 1 \
        --releases-matching 'publish-'
    python3 hack/roll-snapshot.py --self-test
"""
import argparse
import datetime
import io
import os
import hashlib
import json
import re
import subprocess
import sys


def _run(args):
    r = subprocess.run(args, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


# A composition that is CONVERGING is normal. A composition that has been converging for a long
# time is a finding, and until core-provider#498 (ChildStalled) exists nothing in the platform
# says so. Measured motivation, 2026-11-17 on demo: incident-provider's workload was OOMKilled
# every ~45s for 8.5 HOURS. core-provider confirmed the composition's own door was open the whole
# time -- an apps/v1 Deployment child goes to workloadReady, which caps at boolState(false) =
# CONVERGING because a Deployment self-progresses -- so the composition read
# Ready=False/Creating, naming the child, and NOTHING BOUNDED IT. A roll verification that treats
# converging as "keep waiting" waits for ever, and "still installing" is the single most
# reassuring thing a broken component can say.
#
# THE THRESHOLD IS NOT INVENTED. The convergence window agreed across sessions is
# [helm start, +10 min], and snowplow's seed ceiling of 480s is structural inside it. So 10
# minutes is what a legitimate convergence is allowed to take, and the default here is 900s --
# 1.5x that -- so a normal bump never trips it.
CONVERGING_BUDGET_S = 900
#
# CORRECTION (core-provider#829): 900s IS NOT A BUDGET FOR THE UNBOUNDED CASES, AND RAISING IT IS
# NOT THE FIX. Read this before touching the number.
#
# #829 (merged upstream, ships in their next release) makes a composition stop reading Ready while
# a child workload is mid-rollout or has not observed its new generation: it now defers to the
# kstatus library instead of judging by replica counts. That EXTENDS the very window this budget
# measures. Upstream then measured the library and reported the following. THIS IS UPSTREAM'S
# MEASUREMENT, RELAYED. The author of this comment did NOT read the kstatus source and has not
# verified any line below; the version and line numbers are THEIR citation (cli-utils v1.2.2,
# pkg/kstatus/status/core.go within it, read by them from the module cache; neither side of this
# exchange read it independently). The table describes the library AS IT IS TODAY:
#
#   Deployment       BOUNDED by progressDeadlineSeconds (API default 600s). Past it kstatus returns
#                    Failed (core.go:184-186), the cdc reads the child as FAILED, and the
#                    composition LEAVES the converging class -- so this detector never needs to
#                    catch it.
#   StatefulSet      UNBOUNDED -- its reader has no Failed outcome at all (core.go:83). A
#                    StatefulSet whose new pod crash-loops stays InProgress for ever, so the
#                    composition stays Ready=False/Creating for ever.
#   DaemonSet        UNBOUNDED -- same (core.go:305).
#   ReplicaSet       UNBOUNDED -- same (core.go:253).
#   stale observedGeneration   UNBOUNDED for EVERY kind, Krateo children included.
#
# So for a crash-looping StatefulSet the correct answer to how long may it converge is never, and
# NO finite number is right. A larger CONVERGING_BUDGET_S only delays the report of a wedge that
# will still be there; it does not make the detector correct. Do not 'fix' this by raising it.
#
# WHY A SECOND DETECTOR ARM CANNOT BE WRITTEN FROM THE COMPOSITION ALONE: nothing on the
# composition carries rollout progress. Separating mid-rollout-and-healthy from wedged needs the
# child workloads themselves -- a StatefulSet's currentRevision vs updateRevision, pods in
# CrashLoopBackOff, a child whose observedGeneration stays behind across two snapshots. This tool
# deliberately works at the composition and CompositionDefinition level and has NEVER read
# workloads, so such an arm is a real scope change, not a tweak.
#
# UPSTREAM HAS DECIDED TO NARROW THE HOLE -- DECIDED, NOT BUILT. READ THIS AS A PLAN, NOT AS
# CURRENT BEHAVIOUR. Upstream's maintainer has decided the cdc will bound non-Deployment rollouts
# like a Deployment: a StatefulSet, DaemonSet or ReplicaSet child making NO PROGRESS for longer
# than a deadline (default 600s, overridable on the workload by an annotation mirroring
# Deployment's own field) will read as failed. The composition then goes Ready=False/Unavailable
# with a message naming the child and LEAVES the converging class exactly as a stalled Deployment
# does, so this detector works UNCHANGED for those three kinds. The test is no progress, NOT not
# finished: a slow but steady rollout never fails. There is no code yet; until it ships and is
# rolled, those three kinds stay UNBOUNDED exactly as the table says.
#
# THE PART THAT IS NOT FIXED: a child with a stale observedGeneration and NO controller acting is
# explicitly not covered, because no rollout is running for a deadline to measure. That case stays
# UNBOUNDED, so 900s remains not-a-budget for it and the do-not-raise-it conclusion above survives,
# for this narrower reason. Upstream will say if the design ends up covering it; until then the
# hole narrows substantially but does not close.
#
# THE SECOND DETECTOR ARM IS DELIBERATELY NOT BUILT: the remaining case is rarer, upstream may yet
# cover it, and a consumer-side arm built first would be a workaround that outlives its reason.
#
# EXPECT A NEW STATUS FIELD: upstream's design will probably need a per-child last-progress record
# in composition status, so a controller restart or a failed pass cannot reset the clock. If a new
# status key appears, it was expected; upstream has committed to announcing it beforehand, as for
# firstReadyTime.
#
# CALIBRATION: the only measurement behind 900s is selfservice-status taking 111s on demo on
# 2026-11-17. That is a SINGLE data point against the OLD definition of Ready and says nothing
# about the new one.
#
# COMPARABILITY: a time-to-Ready measured before #829 is NOT comparable to one measured after.
# Anyone differencing them sees rolls getting slower and investigates a cluster that did not change.
CONVERGED = ("True/Available", "True/AvailablePartialCoverage",
             "True/ReconcileGracefullyPaused", "True/ReconcilePaused")

# DELIBERATE Ready verdicts: a non-True Status/Reason pair that means "nothing is meant to move",
# so a long age is not a stall. Hard-coded from conditions.DeliberateReadyReasons() at plumbing
# v1.132.0 (this tool must stay dependency-free; generating it from the API is a follow-up).
#
# A PAUSED composition reads EITHER status and the two mean different things (core-provider#836,
# `pausedReady` in observedgeneration.go):
#   True/ReconcilePaused      paused, NO spec change pending (the last verdict still describes it)
#   Unknown/ReconcilePaused   paused WITH a spec change pending; observedGeneration is stamped in
#                             the same write. The old verdict no longer describes the spec and the
#                             pause is the intended reason nothing moves.
# The same holds for ReconcileGracefullyPaused. Matching only the True forms reported every paused
# composition with a pending edit as STUCK CONVERGING after the budget.
#
# plumbing's table lists NON-True statuses only ("Status True is not in this table: it is Current
# already"), so the True/... forms are NOT listed here: stuck_converging() skips any Ready whose
# STATUS is True, which also covers True/UpdateWithheldByPolicy.
#
# NotObserved is deliberately NOT here. It is converging, not deliberate, and a persistent one is
# the "handler never sets Ready" bug this detector exists to catch.
DELIBERATE_READY = ("Unknown/ReconcileGracefullyPaused", "Unknown/ReconcilePaused",
                    "False/TerminalByDesign", "Unknown/ZeroEvidence")
# ZeroEvidence is deliberate, but it is OWNED by never_evaluated_by_coverage() and the never list
# in stuck_converging(), which still has to see it to report it. Skipping it here would silence
# that list, so it is excluded from the early skip and flows through the existing routing.
_DELIBERATE_OWNED_ELSEWHERE = ("Unknown/ZeroEvidence",)


def _ready_is_settled(ready):
    """True when a composition's Ready verdict means 'do not wait on this, do not report it'."""
    if ready is None or ready in CONVERGED:
        return True
    if str(ready).split("/", 1)[0] == "True":
        return True
    return ready in DELIBERATE_READY and ready not in _DELIBERATE_OWNED_ELSEWHERE

# The reasons that mean a COMPOSITION has FAILED, as opposed to not having converged yet.
#
# hack/ready-reasons.yaml IS THE SOURCE OF TRUTH for this classification, and
# check-ready-reasons-current.py keeps it from drifting out of core-provider's generated table.
# It is duplicated here as a literal because this tool must stay dependency-free -- it runs under
# `python3 -I` with no PyYAML, during a roll, on whatever machine is holding the roll. The
# check-roll-snapshot workflow asserts this tuple EQUALS that file's `failed` list, so the
# duplication is gated rather than trusted.
#
# WHY NOT just reuse the definitions check, `Ready != "True/Available"`. Because compositions
# legitimately sit at other converged states and a blunt copy would fire on healthy clusters:
# measured on 057, 15 of 86 compositions read AvailablePartialCoverage and one read
# ReconcilePaused. Reporting those as problems would train the reader to ignore the check, which
# is worse than not having it.
#
# WHY IT MATTERS NOW. core-provider's #498 + #559 (decided 2026-11-17) move a crash-looping
# workload child from converging to FAILED once the Deployment gives up its own
# progressDeadlineSeconds, so the composition will read Ready=False/Unavailable with the pod
# cause in the message. There is no new reason to classify -- Unavailable is already failed here
# -- but there WAS no check that looked. A composition left failed after a roll was reported as a
# changed field and nothing more.
# CreateWithheldByPolicy / RecoveryWithheldByPolicy: core-provider#598, vendored 2026-11-21.
# A management policy withheld the operation, so the desired state was NEVER APPLIED and
# nothing retries it on its own -- a roll that leaves a composition here has not landed, and
# a time-bounded wait on it never succeeds. Both ship in core-provider 2.13.120, NOT CUT YET,
# so these two branches are UNEXERCISED and a clean run proves nothing about them.
# CreateOutcomeUnknown is NOT here: core-provider 2.13.162 reclassified it converging (see
# COMP_CONVERGING_REASONS). It escalates to CreateOutcomeUnresolved, below, after 15 minutes.
FAILED_REASONS = ("Unavailable", "HooksMayNotHaveRun",
                  # core-provider#318 reason, RECLASSIFIED 2026-12-06 from converging
                  # (krateo-platformops/core-provider#851): the cdc's SA was refused a child read,
                  # a defect in the generated RBAC. Propagation lag is GrantNotSettled, so no later
                  # pass clears it. Ready=Unknown, so the classifier is status-blind on purpose.
                  "ChildrenForbidden",
                  "CreateWithheldByPolicy", "RecoveryWithheldByPolicy",
                  # core-provider#636, mirrored 2026-11-24. The 3rd consecutive failed attempt of a
                  # FIRST install; kept while a retry is in flight. core-provider asked for this
                  # reason to be reported on sight during the 0.3.705 roll and this tool could not
                  # have named it -- check-ready-reasons-current caught that it was unclassified.
                  "InstallFailing",
                  # core-provider 2.13.148 (unstructured-runtime v1.38.2), mirrored 2026-11-30.
                  # Both Ready=False, verdict failed. CreateOutcomeUnknown escalates to
                  # CreateOutcomeUnresolved after 15 minutes (it was failed itself until 2.13.161).
                  # DeletionWaitsOnCreateOutcome: deleted while unresolved, finalizer NOT released.
                  "CreateOutcomeUnresolved", "DeletionWaitsOnCreateOutcome",
                  # core-provider#737 (unstructured-runtime v1.40.0), mirrored 2026-11-30, STAGED
                  # AHEAD OF 2.13.151. Ready=False, verdict failed. The handler declared its
                  # existence check can NEVER answer: indefinite, re-running the check cannot help,
                  # a human must act. Not CreateOutcomeUnknown, which is retried every resync.
                  "CreateOutcomeUnanswerable")

# The COMPOSITIONDEFINITION failed set, which is a DIFFERENT namespace from the one above.
# ready-reasons.yaml carries both and check-roll-snapshot.yaml cross-checks each against its own
# list; mixing them is the mistake core-provider and I both nearly made on ValuesSchemaMissing.
#
# WHY THIS EXISTS AT ALL. The CD check below used to report every CD not reading True/Available as
# a problem. That was right while a non-Available CD meant "Observe has not caught up". From
# core-provider 2.13.108 `Available` REQUIRES A COMPLETED ROLLOUT, so a CD whose controller
# Deployment is still rolling reads Ready=False/CREATING -- a converging verdict, not a failure.
# A blanket check would then report ~70 problems during a normal roll, and an operator who sees
# that learns to ignore the list. core-provider pointed out the fix: classify by the REASON, whose
# verdict the registry already gives, rather than by reading each child Deployment.
CD_FAILED_REASONS = ("Unavailable", "RemoteChartUnreachable", "SchemaDefaultContradiction",
                     "ValuesSchemaMissing", "DerivedNameTooLong",
                     # core-provider#598, same reasoning as FAILED_REASONS above. A CD left
                     # here had its create withheld, so the definition exists and the chart
                     # was never applied.
                     "CreateWithheldByPolicy",
                     # oasgen-provider >= 0.85.0. MEASURED: 26 occurrences at 0.88.0 against 0 at
                     # 0.84.0, with NoCreateVerbDeclared 20 -> 24 as the positive control in the
                     # same probe. It reports that rest-dynamic-controller has SPENT its retry
                     # budget for an object and dropped it: --max-error-retries defaults to 5,
                     # Forget() runs on SUCCESS ONLY, so the count never resets and the budget is
                     # spent once per OBJECT LIFETIME. Every later resync is dropped at DEBUG with
                     # no condition, which is why the reason had to be added upstream at all --
                     # before it, a stopped-retrying object and a still-retrying one were
                     # indistinguishable from `kubectl get`.
                     #
                     # WHY IT GOES IN BEFORE THE 0.88.0 PIN AND NOT AFTER: without it, a resource
                     # finally reporting that it stopped retrying is classified as UNRECOGNISED
                     # condition rather than a failure. A new signal arriving and being silently
                     # dropped by the instrument watching for it is strictly worse than not having
                     # the signal, because the roll would read as clean. Found because
                     # aruba-provider-kog asked an unrelated question about a pin I do not carry.
                     "CreateRefusedPersistently",
                     # core-provider#785, fixing their #779, MERGED 2026-12-02 at 4d5adf07 and
                     # vendored the same day from their pre-merge head 835e93d, whose row was
                     # verified byte-identical to the merged one. It ships in the core-provider tag
                     # AFTER 2.13.157, which carries 63 table rows and none of this reason -- so
                     # this branch is UNEXERCISED on any cluster until that tag rolls, and a clean
                     # run proves nothing about it.
                     # Ready=False, parent verdict failed, so it belongs in this
                     # tuple -- and the classification point below excludes it ONLY when the
                     # definition also carries a deletionTimestamp. The reason ALONE is a genuine
                     # failure and stays loud; see CD_EXPECTED_WHILE_DELETING just below.
                     "TeardownAwaitingDecision",
                     # core-provider#816 (978c0288), 2026-12-05. Two Ready rows on CompositionDefinition,
                     # both parent verdict FAILED. Added here IN LOCKSTEP with
                     # ready-reasons.yaml compositionDefinition.failed -- check-roll-snapshot asserts
                     # this tuple EQUALS that list, and it caught the one-sided edit that added them
                     # to the yaml alone.
                     #
                     # BEHAVIOURALLY INERT TODAY, which is why it is safe to change a shared baseline
                     # tool: NOTHING EMITS EITHER REASON. Both are `Since: Unreleased` upstream, and
                     # the emitter is a separate core-provider PR (#817, still a draft) waiting on a
                     # plumbing release. 057 runs 2.13.160, the newest release, and cannot produce
                     # them. So no live CD's classification can change -- this only widens what the
                     # tool will RECOGNISE once the emitter ships, which is the direction that keeps
                     # a future failure from landing in the `unclassified` bucket.
                     "ChartDigestMismatch", "ChartVersionMismatch",
                     # core-provider 2.13.162, mirrored 2026-12-06. Five Ready=False rows split out
                     # of Unavailable, parent verdict failed. Before 2.13.162 these states arrived
                     # as Unavailable (already failed), so this widens what the tool NAMES and
                     # changes no definition's failed/not-failed status.
                     "ChartUnreadable", "ScaledToZeroUndeclared", "ControllerRolloutFailed",
                     "ControllerNotRunning", "ServedVersionRefused",
                     # core-provider 2.13.178, mirrored 2026-12-19 IN LOCKSTEP with
                     # ready-reasons.yaml compositionDefinition.failed. Ready=False, parent verdict
                     # failed, Indefinite: the composition CRD write is over the size budget and is
                     # refused before any write. Before this a CD reading it was UNCLASSIFIED (loud),
                     # so this widens what the tool names; it changes no definition's pass/fail status.
                     "CompositionCRDTooLarge",
                     # core-provider 2.13.167, mirrored 2026-12-09 IN LOCKSTEP with
                     # ready-reasons.yaml compositionDefinition.failed (check-roll-snapshot asserts
                     # equality). Three Ready=False rows, parent verdict failed, all indefinite.
                     # Before this a CD reading one of them was UNCLASSIFIED (loud), so this widens
                     # what the tool names; it changes no definition's pass/fail status.
                     "ChartDigestNotEnforceable", "ManagementPolicyInvalid", "DeletionPolicyInvalid",
                     # core-provider 2.13.201, mirrored 2026-12-31 IN LOCKSTEP with ready-reasons.yaml
                     # compositionDefinition.failed. Written only when secretReferences is turned on.
                     "SecretReferenceRefused")

# REASONS WHOSE `failed` VERDICT IS EXPECTED WHILE THE DEFINITION IS BEING DELETED, AND ONLY THEN.
# Every reason here is ALSO in CD_FAILED_REASONS above: this set does not reclassify anything, it
# narrows WHEN the failed classification is excluded from the rollup.
#
# THE EXCLUSION IS KEYED ON TWO FIELDS AND NEVER ON THE REASON ALONE. core-provider#785's
# TeardownAwaitingDecision is written by Observe only on a definition carrying
# metadata.deletionTimestamp, whose remote target cannot be reached, identified, or its credentials
# read -- so the teardown deletes NOTHING and holds the finalizer with the cause in the message. It
# is terminal until a human acts: it clears by itself only if the target becomes reachable, and
# otherwise only when the definition is annotated core.krateo.io/abandon-remote-seed with a
# non-empty reason. A definition sitting there during a teardown is an EXPECTED terminal state, not
# a roll regression, and reporting it would make the failed list long on a roll that is doing
# exactly what was asked -- the same argument that keeps Creating out of the failed bucket.
#
# AND THE OTHER DIRECTION IS WHY THE deletionTimestamp TEST IS NOT OPTIONAL. The same reason on an
# object with NO deletionTimestamp is a genuine failure and MUST still be reported. core-provider's
# row says Observe only sets it while deleting, so that combination should be impossible -- which is
# precisely why it has to stay loud: an instrument that assumes a writer honours its own stated
# precondition cannot report the writer violating it, and a reason-only exclusion would swallow
# that case silently. The falsifiers in cdr_unit assert both directions, plus that a
# deletionTimestamp does not excuse a DIFFERENT failed reason.
CD_EXPECTED_WHILE_DELETING = ("TeardownAwaitingDecision",)

# compositionDefinition.converging, mirrored for the same dependency-free reason.
# NotObserved is here because upstream reclassified it from unevaluated to converging for a
# CompositionDefinition (a CD that has not been observed yet is settling, not failed); the
# composition namespace is a DIFFERENT table and keeps it out of COMP_*.
CD_CONVERGING_REASONS = ("Creating", "Deleting", "NotObserved")

# THE COMPOSITION Ready CLASSIFICATION, all four buckets, mirrored from hack/ready-reasons.yaml
# which is the source of truth. Duplicated as literals because this tool must stay dependency-free
# (`python3 -I`, no PyYAML, run during a roll on whatever machine holds it); check-roll-snapshot
# asserts each tuple EQUALS its list in that file, so the duplication is gated rather than trusted.
#
# WHY ALL FOUR AND NOT JUST `failed`. Until 2026-11-24 only the failed set existed here and the
# classifier was a membership filter with no else, so an unrecognised reason was silently dropped.
# Adding an unclassified bucket on top of the failed set ALONE was wrong in the other direction and
# the self-test caught it immediately: AvailablePartialCoverage (15 of 86 compositions on 057),
# ReconcilePaused and ZeroEvidence all landed in it. Reporting those would train the reader to
# ignore the check, which is worse than the gap it closes. So the bucket means "in none of the
# four", not "not failed".
COMP_CONVERGED_REASONS = ("Available", "AvailablePartialCoverage", "ReconcileGracefullyPaused",
                          "ReconcilePaused", "UpdateWithheldByPolicy")
COMP_CONVERGING_REASONS = ("Creating", "HelmOperationInProgress", "PendingHelmOperation",
                           "InventoryNotRecorded", "Deleting",
                           # Present in core-provider 2.13.161 (docs/ready-reasons.md line 43),
                           # parent verdict `converging`. Mirrors ready-reasons.yaml.
                           "Degraded",
                           # core-provider 2.13.162, mirrored 2026-12-06. RECLASSIFIED from failed
                           # (CreateOutcomeUnknown): retried every resync, escalates to
                           # CreateOutcomeUnresolved (failed) after 15 minutes. ChildrenNotObserved
                           # and NotObserved are new, Ready=Unknown, parent verdict converging.
                           "CreateOutcomeUnknown", "ChildrenNotObserved", "NotObserved")
# ZeroEvidence / ObserveFailed are owned by never_evaluated() and stuck_converging(), which read
# the coverage SCALARS rather than the reason -- see the block at the top of never_evaluated().
COMP_UNEVALUATED_REASONS = ("ZeroEvidence", "ObserveFailed",
                            # core-provider#821, mirrored 2026-12-05. Upstream verdict is
                            # unevaluated, rolls up as healthy. Classified so it is not reported as
                            # unclassified; it is NOT failed.
                            "GrantNotSettled")

# MigratedValuesValid, core-provider#614 (PR #622, 2.13.125). A SEPARATE condition type, not a
# Ready reason -- core-provider confirmed it never touches Ready, so the Ready classification above
# is unaffected and no existing gate sees a new Ready reason.
#
# THE THREE STATES ARE NOT A TRUE/FALSE PAIR plus noise. From the vendored rows:
#   True/AllValid                   every instance passed a dry-run create through the served version
#   False/ValuesRefusedByNewVersion some instances hold values the served version REFUSES; ratcheting
#                                   let them migrate, so they are stored and the failure lands on the
#                                   next write that touches a refused field
#   Unknown/ValidationIncomplete    no instance was refused, but some could not be JUDGED
#
# Unknown is NOT a milder False: nothing was refused. It means the check did not complete, which is
# the same distinction as unsynced children counting as UNKNOWN rather than unhealthy.
MV_FAILED_REASONS = ("ValuesRefusedByNewVersion",)
MV_UNVERIFIED_REASONS = ("ValidationIncomplete",)


def _age_seconds(ts, now=None):
    """Seconds since an RFC 3339 timestamp, or None if it cannot be parsed or is absent.

    None means "do not judge": a missing or unparseable readyAt is a gap in the capture, and
    turning that into a finding about the cluster is the failure mode this returns None to avoid.
    """
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    ref = now or _dt.datetime.now(_dt.timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return (ref - t).total_seconds()


# A composition whose Ready has NEVER moved off its initial value is not stalled, and an age
# alone cannot tell the two apart. MEASURED 2026-11-17 on krateo-057, on this bound's first real
# run, while taking a pre-roll baseline:
#
#   internalcabundles/krateo-system/internal-ca-bundle
#     created                    2026-11-15T21:36:50Z
#     Ready Unknown/ZeroEvidence 2026-11-15T21:36:56Z   <- SIX SECONDS after creation
#     reported as                "converging longer than 900s ... (34.7 h)"
#     message: none of its 1 managed children could be health-evaluated (no readiness semantics
#              this controller knows how to read)
#
# It renders, its RBAC is applied, it is Synced, its apiRef resolved. Its single managed child has
# a kind whose readiness the cdc has no semantics for, so ZeroEvidence is the honest answer and
# will be the answer for ever. "Stuck for 34.7 h" is true as arithmetic and misleading as a
# finding: it reads as WAS FINE, NOW STUCK, when the truth is NEVER EVALUABLE.
#
# WHY THE SPLIT MATTERS MORE THAN THE WORDING. This bound exists because a crash-looping workload
# reads as converging indefinitely and hid an 8.5-hour outage on demo. A bound that ALSO fires,
# permanently, on an unevaluable composition trains its reader to skip the line -- which is how
# the real case gets missed. Same reason the FAILED check fires on the failed class only rather
# than on everything that is not True/Available. installer#1017.
NEVER_EVALUATED_GRACE_S = 60


# CHILDREN'S OWN `Synced`, BECAUSE THE PARENT DOES NOT CARRY IT. The gap this closes was found
# the expensive way on krateo-demo 2026-11-17: KeycloakServiceAccountRoleMapping
# krateo-identity-lifecycle-roles sat at Ready=Unknown/ObserveFailed AND
# Synced=False/ReconcileError -- it could not reconcile at all -- while its parent composition read
# Ready=True/AvailablePartialCoverage. The child was one of 8 the rollup never health-evaluated, so
# it was EXCLUDED from the verdict rather than counted against it. Every instrument I had read that
# cluster as healthy. acmp found it by reading the child directly.
#
# core-provider's #575 (merged, not yet in a tag) will name unobservable children in the parent's
# message and count them in status.unevaluatedChildren.notObserved. That covers ObserveFailed and
# NotObserved. It does NOT cover a child failing for any other reason, and demo's child was ALSO
# Synced=False/ReconcileError -- a signal its own controller wrote and nothing aggregated. So this
# stays mine.
#
# ONLY KRATEO-GROUP CHILDREN ARE CHECKED. A Deployment or a Role has no `Synced` condition, so
# asking for one would produce noise, not findings; the children that carry it are the krateo CRs
# a composition owns. On demo's realm composition that is 13 of 15 managed children.
#
# ONE LIST PER KIND, NOT ONE GET PER CHILD. The distinct (group, resource) pairs across every
# composition are collected first and listed once each -- on 057 that is tens of LISTs rather than
# ~1800 GETs. Children are then attributed back by namespace and name.
#
# ONLY THE FAILING CHILDREN ARE STORED, with the denominator beside them. Capturing all ~1800 would
# bloat every snapshot for no gain, and a bare list of failures with no denominator cannot
# distinguish "none failing" from "none checked" -- the distinction this file keeps making.
KRATEO_GROUP_SUFFIX = ".krateo.io"

# A child that EXISTS and carries no `Synced` condition. Distinct from None, which means the
# capture could not resolve the child at all.
NO_SYNCED = "<no-synced-condition>"


def _child_kinds(compositions):
    """The distinct (group, resource) pairs among krateo-group managed children."""
    kinds = set()
    for c in compositions.values():
        for m in (c.get("managedRefs") or []):
            av = m.get("apiVersion") or ""
            if "/" not in av:
                continue                      # a core-group child (v1) has no Synced condition
            group = av.split("/", 1)[0]
            if not group.endswith(KRATEO_GROUP_SUFFIX):
                continue
            res = m.get("resource")
            if res:
                kinds.add((group, res))
    return sorted(kinds)


def unsynced_children(snap):
    """Compositions with a krateo-group child whose own `Synced` is not True.

    Returns (findings, checked, no_cond, unknown). `checked` is the DENOMINATOR: children that
    exist AND carry a `Synced` condition. The other two are reported separately and never folded
    into it, because they mean different things:

      no_cond   the child exists and its KIND has no `Synced` condition -- portal widgets
                (flexes, cards, buttons, tables, ...) and similar rendered objects. A FACT about
                the kind. On demo this is the large majority.
      unknown   the capture could not resolve the child at all. A GAP in the capture. A child
                that could not be read is not healthy and is not a finding either.

    Collapsing those two made this check report 80% blind on its first run against demo when it
    was fully sighted on every kind that actually carries the condition.
    """
    findings, checked, no_cond, unknown = [], 0, 0, 0
    for key, c in sorted((snap.get("compositions") or {}).items()):
        for ch in (c.get("childrenSynced") or []):
            st = ch.get("synced")
            if st is None:
                unknown += 1            # the capture could not resolve it: a GAP, not a state
                continue
            if st == NO_SYNCED:
                no_cond += 1            # the kind carries no such condition: a FACT, not a gap
                continue
            checked += 1
            if not str(st).startswith("True/"):
                findings.append((key, ch.get("child"), st))
    return findings, checked, no_cond, unknown


def never_evaluated_by_coverage(c):
    """True / False / None: did the rollup assess NOTHING for this composition?

    Returns None when the coverage scalars cannot answer, so the caller falls back.

    THE PREDICATE, from core-provider (cdc childhealth.go:1473, coverageScalars):
        healthEvaluatedChildren = managedChildrenCount - unevaluated - unreadableChildrenCount
    every child lands in EXACTLY ONE bucket. So managed > 0 with evaluated == 0 and
    unreadable == 0 means every named child was unevaluated -- a kind with no readiness model,
    or asserted-ready. No timestamps involved.

    WHY THIS REPLACES A TIME WINDOW. The old test compared readyAt to createdAt within
    NEVER_EVALUATED_GRACE_S. Measured on demo 2026-11-17: selfservice-status took 111 s from
    creation to its first and only Ready write, fell outside the window, and was reported as
    STALLED FOR 226 HOURS -- a nine-day stall that never happened, which would have gone into a
    roll report as a reason not to roll. The window was always a stand-in for the thing I could
    not measure. Now I can measure it.

    THREE WAYS TO GET THIS WRONG, each named by core-provider and each guarded here:

    1. evaluated > 0 does NOT mean any child is healthy. A child recorded in status.managed but
       MISSING from the cluster counts as EVALUATED -- absent is a subset of converging
       (childhealth.go:178). So this returns False for an all-absent composition, which is
       correct: it is genuinely converging, not unevaluable.
    2. Do NOT key on the Ready reason. evaluated == 0 does not fix Ready to ZeroEvidence: a
       blueprint projecting its own status.health ready=true reads Available on that projection
       with zero rollup evidence. unreadable > 0 with evaluated == 0 is ChildrenForbidden, and
       managed == 0 is InventoryNotRecorded. The scalars decide, not the reason.
    3. Do NOT pair these scalars with a timestamp from the same pass. They are written only on
       passes where the rollup actually ran (support.go:455, `if rollupRan`) and otherwise keep
       their previous values, so they describe the LAST rollup rather than this moment. This
       predicate therefore uses them ALONE and never alongside readyAt.

    managed == 0 returns None rather than True: with no inventory recorded there is no coverage
    evidence in either direction, and calling that "never evaluated" would state a fact about the
    composition from the absence of one.
    """
    cov = c.get("coverage") or {}
    total = cov.get("managedChildrenCount")
    evaluated = cov.get("healthEvaluatedChildren")
    unread = cov.get("unreadableChildrenCount")
    if total is None or evaluated is None or unread is None:
        return None
    if total <= 0:
        return None
    return evaluated == 0 and unread == 0


def cd_stuck_converging(row, budget_s=CONVERGING_BUDGET_S, now=None):
    """The DEFINITION-scope counterpart to stuck_converging(): for ONE compositionDefinition row
    whose Ready reason is in CD_CONVERGING_REASONS, return "<Ready> for <age>s" once it has been
    in that state longer than budget_s, else None. stuck_converging() reads COMPOSITIONS and cannot
    see definitions; this is the detector for a definition at a converging reason.

    No readyAt means None (NEITHER late nor on time): a gap in the capture must not become a
    finding about the cluster. Same rule as stuck_converging(). The caller has already checked the
    reason is converging; this does not re-classify.
    """
    age = _age_seconds(row.get("readyAt"), now)
    if age is not None and age > budget_s:
        return "%s for %.0fs" % (row.get("Ready"), age)
    return None


def stuck_converging(snap, budget_s=CONVERGING_BUDGET_S, now=None, prior=None):
    """Not-converged compositions, split into (stalled, never_evaluated).

    Each list holds (key, Ready, readyAt, age_seconds). A composition is NEVER EVALUATED when
    never_evaluated_by_coverage() says so from core-provider's coverage scalars; only when those
    cannot answer does it fall back to the old heuristic, readyAt within NEVER_EVALUATED_GRACE_S
    of createdAt. The scalars are evidence, the window was a guess.

    Without a createdAt it is classed STALLED -- the conservative side on purpose, because
    under-reporting a real stall is the failure this bound exists to prevent, and a snapshot taken
    before createdAt was captured (anything before installer#1017) has none.

    A composition with no readyAt is in NEITHER list: absence of the field is not evidence of
    staleness, and guessing would turn a gap in the capture into a false finding about the cluster.

    PRIOR carries the age forward. Pass the pre-roll snapshot's compositions and, for any
    composition whose Ready VALUE is unchanged, the EARLIER readyAt is used. See the block in the
    body for why; the direction is deliberate -- it can only ever lengthen a measured age.
    """
    import datetime as _dt

    def _parse(v):
        try:
            return _dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None

    now = now or _dt.datetime.now(_dt.timezone.utc)
    stalled, never = [], []
    for key, c in sorted((snap.get("compositions") or {}).items()):
        ready = c.get("Ready")
        if _ready_is_settled(ready):
            continue
        at = c.get("readyAt")
        t = _parse(at)
        # CARRY THE AGE FORWARD when Ready's VALUE is unchanged since the prior snapshot.
        #
        # Measured on 057's 0.3.673 roll: 52 of 90 compositions had readyAt MOVE while Ready stayed
        # byte-identical. agentiko-mcp-server spotted it; I measured the scale and concluded "the
        # cdc rewrites lastTransitionTime", which was WRONG. core-provider traced it (#577):
        # chart-inspector becomes unreachable during a core-provider roll, the cdc's Observe fails
        # and writes Ready=False/Unavailable (cdc assessedfailure.go:30), and it recovers ~35 s
        # later. unstructured-runtime's condition.Upsert (v1.27.1 condition.go:297-305) PRESERVES
        # lastTransitionTime on a same-status write, so a moved LTT is proof of a real transition,
        # not of a rewrite -- I had that inference exactly backwards.
        #
        # Either way the consequence for THIS bound is the same and is why the fix stays: a brief
        # dip RESETS the age without the composition having made any progress. A nine-day stall
        # reads as four minutes old immediately after the roll most likely to have wedged it --
        # the check is blind at precisely the moment it exists for.
        #
        # Take the EARLIER of the two timestamps, so this can only ever LENGTHEN a measured age.
        # Under-reporting a real stall is the failure this bound exists to prevent.
        if prior is not None and ready is not None:
            p = (prior or {}).get(key) or {}
            if p.get("Ready") == ready:
                pt = _parse(p.get("readyAt"))
                if pt is not None and (t is None or pt < t):
                    t, at = pt, p.get("readyAt")
        if t is None:
            continue
        age = (now - t).total_seconds()
        if age <= budget_s:
            continue
        row = (key, ready, at, age)
        # THE SCALARS DECIDE WHEN THEY CAN. They are direct evidence about whether the rollup
        # assessed anything; the timestamp comparison below is a heuristic that stood in for them
        # and got selfservice-status wrong by nine days. Fallback order, not a blend.
        by_cov = never_evaluated_by_coverage(c)
        if by_cov is True:
            never.append(row)
            continue
        if by_cov is False:
            stalled.append(row)
            continue
        born = _parse(c.get("createdAt"))
        if born is not None and abs((t - born).total_seconds()) <= NEVER_EVALUATED_GRACE_S:
            never.append(row)
        else:
            stalled.append(row)
    return stalled, never


# COVERAGE SCALARS. ADDED 2026-11-17, and the reason is that `Ready` CANNOT carry this.
# core-provider's childhealth.go is explicit about the rollup's direction of failure:
#
#     "The rollup is itself fail-safe (unreadable / unmodeled children count healthy), so this
#      can only surface failures it can positively observe -- it never flips a working
#      composition to NotReady."
#
# So a composition whose ServiceAccount was REFUSED a read of some of its children still reads
# Ready=True/Available. childhealth.go calls that refusal "a DEFECT IN GENERATED RBAC -- ours,
# and actionable", which is exactly the class a green roll verification must not swallow. The
# count reaches consumers as a STRUCTURED FIELD rather than prose, for the reason their own
# comment gives: "because prose is not an" API.
#
# WHAT I HAD WRONG BEFORE THIS. I had been carrying a held item called `UnmodelledKeysPresent`,
# believing it a condition reason I watched nothing for. It does not exist. `unmodelled` in
# core-provider means a child KIND with no readiness model, which falls through to
# existence-is-health -- a rollup concept, nothing to do with schema keys. The thing I actually
# wanted was never a condition at all: these three scalars are.
def _coverage(st):
    """The rollup's coverage scalars, PRESERVING ABSENCE.

    ABSENT IS NOT ZERO, and this is the trap core-provider's own test guards. They assert these
    fields are NOT written when the rollup never ran, with the reason spelled out:

        "a zero here is a fact about the instrument published as a fact about the composition,
         and a consumer reading healthEvaluatedChildren == managedChildrenCount would conclude
         FULL COVERAGE from 0 == 0"

    So a missing field stays None here and is never defaulted. Reading it as 0 would make a
    never-assessed composition look fully covered -- the precise inversion of what this capture
    is for.
    """
    return {k: st.get(k) for k in ("managedChildrenCount",
                                   "healthEvaluatedChildren",
                                   "unreadableChildrenCount")}


def coverage_problems(snap):
    """Compositions the rollup could not fully see: (unreadable, unevaluated, broken).

    unreadable   children the rollup was REFUSED a read of. A FINDING: fail-open by design,
                 so the composition reads green, and the cause is our own generated RBAC.
    unevaluated  children neither evaluated nor unreadable, derived with core-provider's OWN
                 invariant, which their test states as
                 managedChildrenCount - healthEvaluatedChildren - unreadableChildrenCount.
                 REPORTED, NOT A FINDING: these are kinds with no readiness model, and they are
                 EXCLUDED from the rollup rather than counted as converging -- which I got
                 backwards earlier today and told two sessions.
    broken       the invariant goes NEGATIVE. A FINDING about THIS SCRIPT or the contract, not
                 about the cluster; the other two lists are untrustworthy until it is resolved.

    A composition missing any of the three fields appears in NONE of the lists -- the same rule
    stuck_converging() uses for a missing readyAt: absence of a field is not evidence of a state.
    """
    unreadable, unevaluated, broken = [], [], []
    for key, c in sorted((snap.get("compositions") or {}).items()):
        cov = c.get("coverage") or {}
        total = cov.get("managedChildrenCount")
        evaluated = cov.get("healthEvaluatedChildren")
        unread = cov.get("unreadableChildrenCount")
        if total is None or evaluated is None or unread is None:
            continue
        gap = total - evaluated - unread
        if gap < 0:
            broken.append((key, total, evaluated, unread))
            continue
        if unread > 0:
            unreadable.append((key, unread, total, c.get("Ready")))
        if gap > 0:
            unevaluated.append((key, gap, total, c.get("Ready")))
    return unreadable, unevaluated, broken


TOOL_SHA_LEN = 16


def tool_identity():
    """This script's own sha256, so a snapshot names the instrument that produced it.

    WHY A SNAPSHOT MUST CARRY THIS. Measured 2026-11-25: three snapshot files in one scratchpad
    were byte-identical (sha256 881a39bf...), and I concluded they were copies of one capture. Then
    I measured the cluster for the window they spanned -- 0 helm releases updated, 0 objects created
    -- so a deterministic capture at ANY two times inside it would be byte-identical. The matching
    bytes were therefore expected from a WORKING instrument on a frozen cluster, and a real capture
    could not be distinguished from a copy IN EITHER DIRECTION. A filename and an mtime are not
    provenance: `cp` resets both.

    AND THE TOOL ITSELF MOVES. installer#1165 added observedGeneration rows and changed this file's
    sha from 3183c8cb to fcbfb7fe the same morning a peer was holding a baseline taken with the old
    one. Diffing across that boundary would have shown dozens of "new" fields that are the tool
    changing, not the cluster. The peer caught it only because they named the sha they expected.
    """
    try:
        with io.open(os.path.abspath(__file__), "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:TOOL_SHA_LEN]
    except (IOError, OSError, NameError):
        return "unknown"


def provenance(ctx):
    return {
        "captured_at": datetime.datetime.now(datetime.timezone.utc)
                               .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool_sha256": tool_identity(),
        "context": ctx,
    }


CRD_SENTINELS = ("_read_failed", "_unparseable")
"""Keys a crds capture writes INSTEAD of rows when the one `get crd` could not be used.

A CRD's name is `<plural>.<group>`, a DNS subdomain, which cannot begin with `_` -- so no real row
can ever collide with a sentinel and the diff can filter them by that one character.
"""


def _crd_rows(raw):
    """CRD name -> a SMALL, STABLE record, or a sentinel row when the list could not be read.

    Pure, so the self-test drives it without a cluster -- the same reason `diff` is pure.

    WHAT IS STORED AND WHY IT IS ONLY FOUR FIELDS. A live CRD is dominated by its openAPIV3Schema:
    the 46 widget CRDs in frontend-crds 1.8.89 are 667,278 bytes of manifest, ~14.5 KB each, and a
    served object adds managedFields on top. Storing them would make a snapshot an order of
    magnitude larger than the cluster state it is meant to summarise and would diff as schema churn
    on every bump, which is the shape of output a reader stops reading. So each row answers exactly
    three questions a roll raises and nothing else:

        did THIS roll create it      creationTimestamp  (see the label caveat below)
        did its API surface move     servedVersions, storedVersions
        who owns it now              the krateo.io/composition-* labels

    THE LABEL IS NOT AN ATTRIBUTION. Measured on krateo-057 on 2026-11-29 after 0.3.731 moved
    frontend-crd 1.8.97 -> 1.8.132: all 50 widgets.templates.krateo.io CRDs carry
    `krateo.io/composition-installed-version: v1-8-132`, but 46 of them have
    `creationTimestamp: 2026-08-24T15:53:50Z`. A version bump REWRITES that label on CRDs it did
    not create, so the label means "currently owned by the composition at version X" and never
    "created by version X". Anything attributing a CRD to a roll must use creationTimestamp -- and
    the label is still stored, because a rewrite is a real event and the only question is what it
    is evidence OF.

    WHY servedVersions AND storedVersions. A served version set is the client-visible API surface,
    so losing one breaks callers; `status.storedVersions` says whether the version just removed
    still has objects written at it, which is what separates a safe prune from a lossy one. Both
    are a handful of short strings.
    """
    if not raw:
        # NOT silently empty, the same rule the RBAC capture follows: a failed read and a cluster
        # with no CRDs are indistinguishable once the rows are gone, and "0 CRDs" would read as a
        # measurement. Recorded as a gap so the diff can refuse rather than report quiet.
        return {"_read_failed": {"readFailed": True}}
    try:
        items = json.loads(raw).get("items", [])
    except ValueError:
        return {"_unparseable": {"readFailed": True}}
    rows = {}
    for obj in items:
        meta = obj.get("metadata") or {}
        name = meta.get("name") or ""
        if not name:
            continue
        spec = obj.get("spec") or {}
        rows[name] = {
            "creationTimestamp": meta.get("creationTimestamp"),
            "servedVersions": sorted(v.get("name") for v in (spec.get("versions") or [])
                                     if v.get("served") and v.get("name")),
            "storedVersions": sorted((obj.get("status") or {}).get("storedVersions") or []),
            "krateoLabels": dict((k, v) for k, v in (meta.get("labels") or {}).items()
                                 if k.startswith("krateo.io/composition-")),
        }
    return rows



def _first_ready_time_declared(crd, api_version):
    """Does this composition CRD's SERVED schema for `api_version` declare status.firstReadyTime?

    True / False, or None when the schema cannot be read (no such version, or no openAPIV3Schema).
    None is its own answer and is never folded into False: "the schema was not readable" is a
    statement about this instrument, "the schema does not declare it" is a statement about the
    cluster, and collapsing them is the defect this exists to prevent.

    Read from the CRD this capture already holds in memory, so it costs no second cluster read.

    WHAT True/False MEAN, per UPSTREAM'S MEASUREMENT AND INTENT (core-provider's reading of its own
    code plus a cluster measurement it ran; NOT something this tool or its author verified, and
    core-provider#828 was not read). Served composition schemas are not preserve-unknown, so the
    API server PRUNES status.firstReadyTime until the CRD has been regenerated with the field.
    "Declared" is therefore the PRECONDITION for the value persisting at all, a stronger statement
    than attribution: Declared False means the field CANNOT PERSIST on this object yet -- a write
    would be accepted and silently pruned. Upstream also intends the write to be IDEMPOTENT
    (re-written whenever the field is absent and Ready=True), so a write pruned before the CRD
    update heals on a later pass: Declared False + absent is a TRANSIENT state expected to
    resolve itself, not a permanent gap. If it does not resolve after the CRD gains the field and
    the composition is Ready, that is a finding.

    NAMED LIMITATION -- SOUND ONLY WHILE SERVED SCHEMAS DO NOT PRESERVE UNKNOWN FIELDS. If a served
    composition CRD set `x-kubernetes-preserve-unknown-fields: true` on `status` (or an ancestor),
    the field could be stored while `properties` never lists it; this would return False and an
    absence that is really cause 1 or 2 would read as cause 3. Upstream measured, on one live
    cluster, 163 of 163 SERVED versions with explicit status.properties and no preserve-unknown, so
    it holds today -- but that is a property of the generator, not of this code, and it could
    change; the helper does not look at the flag. The only versions measured WITH preserve-unknown
    on status and no properties were two `vacuum` versions: the unserved STORAGE version. That is
    why this matches on the OBJECT's apiVersion and never on `storage: true` or list order -- an
    object cannot carry an unserved apiVersion, and reading `vacuum` would return False for a
    CRD that does declare the field. (The same trap, a placeholder storage version with no
    properties, has caught a different gate in this repo.) A self-test case holds this.
    """
    ver = (api_version or "").rsplit("/", 1)[-1]
    for v in (crd.get("spec") or {}).get("versions") or []:
        if v.get("name") != ver:
            continue
        schema = ((v.get("schema") or {}).get("openAPIV3Schema"))
        if not isinstance(schema, dict):
            return None
        props = ((schema.get("properties") or {}).get("status") or {}).get("properties")
        if not isinstance(props, dict):
            return None
        return "firstReadyTime" in props
    return None


def capture(ctx, secrets=()):
    snap = {"context": ctx, "releases": {}, "compositions": {},
            "definitions": {}, "secrets": {}, "rbac": {}, "crds": {},
            # STAMPED FIRST, before any cluster read, so the time is the capture's START. A time
            # written afterwards would date a snapshot by when its slowest query returned, which on
            # a large cluster is minutes later and on a failed query is never.
            "provenance": provenance(ctx)}

    for rel in json.loads(_run(["helm", "--kube-context", ctx, "list", "-A", "-o", "json"]) or "[]"):
        snap["releases"]["%s/%s" % (rel["namespace"], rel["name"])] = {
            "chart": rel.get("chart"),
            "revision": str(rel.get("revision")),
            "status": rel.get("status"),
        }

    # ---- CRDs, 2026-11-29 ----------------------------------------------------------------------
    # ADDED BECAUSE A -crds COMPONENT'S ENTIRE PURPOSE IS CLUSTER-SCOPED OBJECTS AND THIS TOOL
    # RECORDED NONE OF THEM. Measured on krateo-057: tag 0.3.731 moved frontend-crd 1.8.97 ->
    # 1.8.132 among 21 pins and CREATED FOUR CRDs that nothing in the roll measurement saw --
    #
    #     frontend-crds 1.8.97   46 distinct widgets.templates.krateo.io CRDs
    #     frontend-crds 1.8.132  50   (4 added, 0 removed)
    #     ADDED: segmenteds, splitters, timelines, trees  (.widgets.templates.krateo.io)
    #     created on 057 at 2026-11-29T19:50:04Z, 108 s after helm start
    #
    # capture() wrote compositions, definitions, releases, secrets, rbac, provenance and context,
    # so four new cluster-scoped kinds appeared inside the declared window and the before/after was
    # BYTE-SILENT about them -- truthful about every object this tool knew, silent about the ones
    # the bumped component exists to install. It was found only because another session counts CRDs
    # in its own baselines, which is the same way the RBAC gap above was found: by someone else's
    # instrument, not this one.
    #
    # ONE READ, SHARED. This is the SAME `get crd` the composition loop below already makes, kept
    # as one call so the capture does not pay twice; the composition loop's own parse is unchanged
    # on purpose.
    _crd_raw = _run(["kubectl", "--context", ctx, "get", "crd", "-o", "json"])
    snap["crds"] = _crd_rows(_crd_raw)

    crds = json.loads(_crd_raw or '{"items":[]}')["items"]
    for c in crds:
        if c["spec"]["group"] != "composition.krateo.io":
            continue
        plural = c["spec"]["names"]["plural"]
        if not [v for v in c["spec"]["versions"] if v.get("served")]:
            continue
        out = _run(["kubectl", "--context", ctx, "get",
                    "%s.composition.krateo.io" % plural, "-A", "-o", "json"])
        if not out:
            continue
        for o in json.loads(out).get("items", []):
            st = o.get("status") or {}
            cmap = {x["type"]: x for x in (st.get("conditions") or [])}
            conds = {t: "%s/%s" % (x["status"], x.get("reason", ""))
                     for t, x in cmap.items()}
            key = "%s/%s/%s" % (plural, o["metadata"]["namespace"], o["metadata"]["name"])
            # krateo.io/hooks-unverified (an RFC 3339 time) is what HooksMayNotHaveRun is set
            # FROM, and it outlives the condition: a human or the next real helm install/upgrade
            # clears the reason, and the annotation is the only record that the hooks were never
            # verified. Captured as a value, not a boolean, so a pre/post pair shows whether it is
            # the SAME unverified episode or a new one.
            hooks_unverified = (o["metadata"].get("annotations") or {}).get(
                "krateo.io/hooks-unverified")
            # apiVersion IS NOT THE GVK-ARRIVAL FIELD, and this capture stored only it until
            # 2026-11-21. In a response `apiVersion` is whatever SERVED version the client
            # negotiated, not a property of the stored object -- so it can move with no change to
            # the composition at all, purely because the set of served versions changed under a
            # roll. The field that tracks arrival is the `krateo.io/composition-version` LABEL,
            # stamped at admission and rewritten when the parent re-renders the CR at the new
            # apiVersion (core-provider, measured read-only on 057 2026-11-21).
            #
            # MEASURED CONSEQUENCE, which is why both are now stored. On 0.3.697 I read
            # `apiVersion` by hand four minutes after the charts had migrated, got v1-8-141 while
            # the CDs served v1-8-154, and reported to another session that the instances had not
            # arrived. Two errors at once: the wrong field, AND read during the handover window
            # while both versions were still served. The portal CRDs now serve only v1-8-154 and
            # all 17 read label == apiVersion == v1-8-154, so nothing was wrong with the cluster.
            #
            # With both stored the diff can tell three cases apart instead of two:
            #   label moved                  the GVK genuinely arrived
            #   apiVersion moved, label not  a READ ARTIFACT -- negotiation, or a served-version
            #                                prune between the two captures
            #   both moved, same uid         an in-place update (the existing falsifier)
            snap["compositions"][key] = {
                "apiVersion": o["apiVersion"],
                # The composition controller writes its own status.observedGeneration on a
                # successful pass (it predates core-provider#644), so unlike a definition this is
                # expected to be present. A PAUSED composition legitimately stays behind.
                "generation": o["metadata"].get("generation"),
                "observedGeneration": st.get("observedGeneration"),
                "compositionVersion": (o["metadata"].get("labels") or {}).get(
                    "krateo.io/composition-version"),
                "hooksUnverified": hooks_unverified,
                "coverage": _coverage(st),
                # Only the KRATEO-GROUP refs, which are the ones carrying a `Synced`
                # condition. A Deployment or Role has none, so storing them would add rows that
                # can never produce a finding. On demo's realm composition this is 13 of 15.
                "managedRefs": [
                    {"apiVersion": m.get("apiVersion"), "resource": m.get("resource"),
                     "namespace": m.get("namespace"), "name": m.get("name")}
                    for m in (st.get("managed") or [])
                    if "/" in (m.get("apiVersion") or "")
                    and (m["apiVersion"].split("/", 1)[0]).endswith(KRATEO_GROUP_SUFFIX)
                ],
                "managed": len(st.get("managed") or []) if st.get("managed") is not None else None,
                "Ready": conds.get("Ready"),
                # readyAt, ADDED 2026-11-17, for the same reason it was added to definitions on
                # 2026-11-16 and which I failed to apply here at the time: Ready status+reason says
                # what a composition reads AT SNAPSHOT TIME; lastTransitionTime says WHEN it last
                # changed, and that is the only thing that can bound how long it has been stuck.
                "readyAt": (cmap.get("Ready") or {}).get("lastTransitionTime"),
                # createdAt, so NEVER EVALUATED can be told from STALLED. See
                # stuck_converging(): a readyAt within seconds of creation means the Ready
                # condition has not moved since the object appeared, so its age measures the
                # object's lifetime and not a stall. installer#1017.
                "createdAt": o["metadata"].get("creationTimestamp"),
                "Synced": conds.get("Synced"),
                # firstReadyTime + firstReadyTimeDeclared, ADDED 2026-12-05, ahead of the upstream
                # release that writes the field (core-provider#828, not merged when this was
                # written). Upstream stamps status.firstReadyTime ONCE at the first Ready=True and
                # never clears it; it is a reserved status field, so a chart's statusDataTemplate
                # cannot project over it.
                #
                # AN ABSENT firstReadyTime HAS THREE CAUSES AND THE VALUE ALONE CANNOT SEPARATE
                # THEM:
                #   1. NEVER READY. The composition has not reached Ready=True, so nothing has
                #      ever written it.
                #   2. READY, THE CRD DECLARES THE FIELD, AND IT HAS NOT BEEN WRITTEN YET. The
                #      controller writes it whenever it finds it absent on a Ready composition
                #      (upstream's idempotent write, upstream's wording, not verified here), so
                #      this state is TRANSIENT AND SELF-RESOLVING on a later pass.
                #   3. DECLARED FALSE. The CRD does not carry the field, so a write is PRUNED and
                #      the value cannot persist yet -- a pre-release controller, or a CRD not yet
                #      regenerated. This says NOTHING about readiness.
                # Reading any of these as a fact about the composition's history is a reading of
                # this instrument, not of the world.
                #
                # CAUSE 2 NEEDS A LIVENESS ARM OR IT IS A STATE THAT CAN NEVER BE WRONG. If
                # absent + Ready True + Declared True PERSISTS across several passes, that is a
                # FINDING (the controller is not writing it, or something is clearing it), not a
                # waiting state. HOW LONG IS TOO LONG IS DELIBERATELY UNSTATED: nothing here times
                # it out, and this tool records no reconcile interval to measure "several passes"
                # against, so any number written here would be invented. The reader must judge it
                # from two or more snapshots taken further apart than a reconcile, and must not
                # read a single snapshot's cause-2 row as either healthy or broken.
                #
                # THE DISCRIMINATOR IS firstReadyTimeDeclared: whether this composition's own CRD,
                # at the SERVED version the object was read at, declares status.firstReadyTime. It
                # comes from the CRD already in hand above, so it needs no second read. Chosen over
                # the alternatives because:
                #   - `readyAt` already captured: a readyAt with no firstReadyTime proves case 2 or
                #     3 and never 1, but it cannot separate 2 from 3 -- the pair that matters for
                #     "can the field persist yet". It also moves on every Ready transition.
                #   - recording the core-provider version: needs a second read (the Deployment),
                #     and the image tag is what is deployed, not what the CRD the composition is
                #     served under actually carries. Declared-in-the-CRD is the property whose
                #     absence makes persisting the field impossible, read from the object's own side.
                #
                # WHAT EACH COMBINATION PROVES
                #   firstReadyTime set                                  Ready at least once, and a
                #                                                       writing controller ran.
                #   absent, Declared False                              cause 3: cannot persist yet.
                #                                                       Says nothing about
                #                                                       readiness.
                #   absent, Declared True, Ready not True               cause 1 (or Ready dropped
                #                                                       and the field was never
                #                                                       written).
                #   absent, Declared True, Ready True                   cause 2: transient; a
                #                                                       finding if it persists.
                #   absent, Declared None                               schema unreadable: UNKNOWN,
                #                                                       attribute to nothing.
                # WHAT AN ABSENT VALUE NEVER PROVES: that the composition was never Ready (cause 3
                # and cause 2 are both compatible with a long-Ready composition).
                # firstReadyTimeDeclared is a property of the CRD, so a CRD-only roll can flip it
                # without touching the object.
                # BOTH KEYS ARE DIFFED (see diff(), including the old-snapshot guard).
                "firstReadyTime": st.get("firstReadyTime"),
                "firstReadyTimeDeclared": _first_ready_time_declared(c, o.get("apiVersion")),
                # syncedAt + syncedMessage, ADDED 2026-11-18 for a measurement that cannot be taken
                # without them. core-provider#579 keeps a composition's Ready at its last value for
                # up to 5 minutes while chart-inspector gives no answer, and signals the grace on
                # SYNCED: status False, reason ReconcileError, and a MESSAGE ending
                # "Ready is kept as last assessed until <RFC3339>".
                #
                # Status+reason alone cannot distinguish that grace from an ordinary
                # False/ReconcileError -- the reason string is deliberately unchanged, because
                # core-provider did not want a new reason consumers would have to learn. The
                # DEADLINE in the message is the only thing that separates "deliberately holding
                # the last known Ready until T" from "this reconcile failed". So a capture that
                # keeps reason but drops message can see the grace and not know it is the grace.
                #
                # syncedAt matters for the same reason readyAt does on the line above: it tells a
                # fresh dip from a stale error. A composition sitting at False/ReconcileError for
                # nine days and one that entered it 30 seconds ago read identically without it --
                # and during a roll that difference is the whole question.
                "syncedAt": (cmap.get("Synced") or {}).get("lastTransitionTime"),
                "syncedMessage": (cmap.get("Synced") or {}).get("message"),
                "uid": o["metadata"].get("uid"),
            }

    # CompositionDefinitions. ADDED 2026-11-16, and the reason is specific: a chart-version bump is
    # a NEW CRD version, so Observe finds the version not yet served and writes
    # Ready=False/Unavailable; Update adds it and succeeds; the runtime then requeues after the poll
    # interval (3m default, and 057's Deployment sets no override) before the next Observe can write
    # Available. core-provider is explicit that this is a READING OF 2.13.105's CODE, NOT A
    # MEASUREMENT -- they have not observed it on 057, and neither have I.
    #
    # IT MATTERS BECAUSE THE UMBRELLA READS IT. cdc childhealth.go:801 routes any *.krateo.io group
    # through krateoEval, a CD's group is core.krateo.io, and krateoEval maps Unavailable -> FAILED.
    # On 057, 69 of 76 CDs carry release-name=installer-platform, so they are children of the
    # umbrella composition. A tag that bumps 21 components therefore makes the umbrella read failed
    # children for the length of that window -- and check-ready-gate BLOCKS on
    # Ready=False/Unavailable. Without this section neither the transient nor its clearing is
    # recorded, so a verification could not tell a settling roll from a broken one.
    #
    # readyAt IS THE FIELD THAT MAKES THE WINDOW MEASURABLE. Ready status+reason alone says what a
    # CD reads at snapshot time; lastTransitionTime says WHEN it changed, which is the only way a
    # pre/post pair bounds the window rather than merely sampling it.
    for o in json.loads(_run(["kubectl", "--context", ctx, "get",
                              "compositiondefinitions.core.krateo.io", "-A",
                              "-o", "json"]) or '{"items":[]}').get("items", []):
        st = o.get("status") or {}
        conds = {x["type"]: x for x in (st.get("conditions") or [])}
        r = conds.get("Ready") or {}
        s = conds.get("Synced") or {}
        m = o["metadata"]
        ann = m.get("annotations") or {}
        lab = m.get("labels") or {}
        snap["definitions"]["%s/%s" % (m["namespace"], m["name"])] = {
            "chartVersion": ((o.get("spec") or {}).get("chart") or {}).get("version"),
            "Ready": "%s/%s" % (r.get("status"), r.get("reason", "")) if r else None,
            "readyAt": r.get("lastTransitionTime"),
            "Synced": "%s/%s" % (s.get("status"), s.get("reason", "")) if s else None,
            "uid": m.get("uid"),
            # Which parent rolls this up, so an umbrella child is distinguishable from a stray.
            "parent": ann.get("meta.helm.sh/release-name"),
            "compositionId": lab.get("krateo.io/composition-id") or ann.get("krateo.io/composition-id"),
            # core-provider#614 / PR #622, 2.13.125. After a version migration core-provider
            # dry-run-creates each instance through the NEW version and names those it refuses.
            # EVERY INSTALLER PIN BUMP IS ONE OF THOSE MIGRATIONS, so this condition reports a
            # thing this tool's own rolls cause -- which is why it is captured rather than left to
            # a later sweep.
            #
            # ABSENT IS NOT VALID. core-provider's words: the condition appears only once a
            # migration has moved at least one instance. So None here means "no migration since the
            # release", and a reader treating it as healthy would credit every un-migrated
            # definition with a check that never ran. Captured as None rather than defaulted, and
            # classify_migrated() below refuses to call None a pass.
            "MigratedValuesValid": ("%s/%s" % (mv.get("status"), mv.get("reason", ""))
                                    if (mv := conds.get("MigratedValuesValid")) else None),
            # generation vs status.observedGeneration. FOUND BY ACCIDENT 2026-11-25: I used
            # `observedGeneration` as the POSITIVE CONTROL for an unrelated grep and got ZERO hits
            # across hack/ and .github/scripts/ -- this tool had never read it, while keycloak's
            # rows report "58/58 observedGeneration == generation" and I had been relaying that
            # figure as part of what cleared a core-provider release.
            #
            # BOTH ARE CAPTURED AS-IS, INCLUDING None. core-provider: the field exists on a
            # CompositionDefinition only from 2.13.130, and 057 runs 2.13.129 -- so ABSENT MEANS
            # UNKNOWN, NOT BEHIND. A check that read None as 0 would report every definition on
            # 057 as a finding on its first run.
            "generation": m.get("generation"),
            "observedGeneration": st.get("observedGeneration"),
            # metadata.deletionTimestamp, core-provider#785. THE SECOND FIELD THE
            # TeardownAwaitingDecision EXCLUSION KEYS ON -- that reason is an expected terminal
            # state only on a definition being deleted, and without this field the classifier
            # cannot tell that case from the same reason on a live definition, which is a genuine
            # failure. Captured as-is INCLUDING None, which means NOT BEING DELETED: the one
            # reading that must never be inferred from the reason itself.
            #
            # IT IS ALSO THE FIELD THAT MAKES A TEARDOWN VISIBLE AT ALL. A definition whose
            # deletion is held by a finalizer is alive in every other row this tool captures, so
            # before this key a pre/post pair could not distinguish one from a healthy definition.
            "deletionTimestamp": m.get("deletionTimestamp"),
        }

    # Secrets: metadata only. Never a value, and the data KEY NAMES only so a key appearing or
    # disappearing is visible.
    # CHILDREN'S OWN `Synced`. One LIST per distinct (group, resource), then attribute by
    # namespace+name -- tens of calls rather than ~1800. A kind that cannot be listed leaves its
    # children with synced=None, which unsynced_children() counts as UNKNOWN and never as healthy:
    # a read that failed is not a fact about the cluster.
    _index = {}
    for group, resource in _child_kinds(snap["compositions"]):
        out = _run(["kubectl", "--context", ctx, "get",
                    "%s.%s" % (resource, group), "-A", "-o", "json"])
        if out is None:
            continue
        try:
            items = json.loads(out).get("items", [])
        except ValueError:
            continue
        for o in items:
            conds = {c["type"]: "%s/%s" % (c["status"], c.get("reason", ""))
                     for c in ((o.get("status") or {}).get("conditions") or [])}
            # NO_SYNCED is NOT the same as unresolved. Measured on demo 2026-11-17: 768 of 953
            # krateo-group children came back "unknown", and almost all were portal WIDGET kinds
            # -- flexes, cards, buttons, paragraphs, listies, tables, pageheaders -- which are
            # rendered objects carrying no `Synced` condition at all. Folding those into "unknown"
            # made the check read 80% blind when it was in fact fully sighted on every kind that
            # has the condition. A kind without the condition is a FACT about the kind; a kind that
            # could not be listed is a gap in the capture. They must not share a bucket.
            _index[(group, resource, o["metadata"].get("namespace"), o["metadata"]["name"])] = \
                conds.get("Synced") or NO_SYNCED
    for key, c in snap["compositions"].items():
        rows = []
        for m in (c.get("managedRefs") or []):
            av = m.get("apiVersion") or ""
            group = av.split("/", 1)[0] if "/" in av else ""
            k = (group, m.get("resource"), m.get("namespace"), m.get("name"))
            rows.append({"child": "%s/%s/%s" % (m.get("resource"), m.get("namespace"),
                                                m.get("name")),
                         "synced": _index.get(k)})
        c["childrenSynced"] = rows
        # managedRefs served their purpose; dropping them keeps the snapshot small and leaves
        # exactly one place where a child's state lives.
        c.pop("managedRefs", None)

    for ref in secrets:
        ns, _, name = ref.partition("/")
        out = _run(["kubectl", "--context", ctx, "get", "secret", name, "-n", ns,
                    "--show-managed-fields", "-o", "json"])
        if not out:
            snap["secrets"][ref] = {"present": False}
            continue
        s = json.loads(out)
        m = s["metadata"]
        snap["secrets"][ref] = {
            "present": True,
            "dataKeys": sorted((s.get("data") or {}).keys()),
            "resourceVersion": m.get("resourceVersion"),
            "writes": [{"manager": f.get("manager"), "op": f.get("operation"),
                        "time": f.get("time"), "fields": sorted((f.get("fieldsV1") or {}).keys())}
                       for f in (m.get("managedFields") or [])],
        }

    # ---- RBAC ----------------------------------------------------------------------------------
    # ADDED 2026-11-25 because this tool was BLIND to a permission change, and a peer's release made
    # that blindness load-bearing: core-provider 2.13.132's chart adds `get/list/watch` on
    # `coordination.k8s.io` leases to its ClusterRole. With only releases/compositions/definitions/
    # secrets captured, a roll that widens a ClusterRole produces a BYTE-IDENTICAL snapshot -- so
    # "nothing changed outside the declared scope" would have been emitted across a cluster-wide
    # permission grant: truthful about every object this tool knew, silent about the one that
    # mattered.
    #
    # WHY TRIPLES AND NOT resourceVersion. A ClusterRole's resourceVersion moves on any write,
    # including an identical re-apply, so it reports churn rather than change. What a reader needs is
    # whether the set of permitted (apiGroup, resource, verb) triples GREW -- so rules are normalised
    # into sorted triples and diffed as sets. An identical re-apply is then silent and an added verb
    # is loud.
    #
    # WHY BOTH SCOPES FROM THE START. A ClusterRole is the wide case and the one that bit here. But
    # core-provider#677 proposes moving exactly this grant to a NAMESPACED Role, which would make a
    # ClusterRole-only capture miss the next change -- so Roles and RoleBindings are captured too,
    # rather than learning the same lesson twice.
    for scope, kind, args in (
            ("clusterroles", "ClusterRole",
             ["kubectl", "--context", ctx, "get", "clusterroles", "-o", "json"]),
            ("clusterrolebindings", "ClusterRoleBinding",
             ["kubectl", "--context", ctx, "get", "clusterrolebindings", "-o", "json"]),
            ("roles", "Role",
             ["kubectl", "--context", ctx, "get", "roles", "-A", "-o", "json"]),
            ("rolebindings", "RoleBinding",
             ["kubectl", "--context", ctx, "get", "rolebindings", "-A", "-o", "json"]),
    ):
        raw = _run(args)
        if not raw:
            # NOT silently empty. A failed read and an empty cluster are indistinguishable once the
            # rows are gone, and "0 ClusterRoles" would read as a measurement. Recorded as a gap so
            # the diff can refuse rather than report quiet.
            snap["rbac"]["%s/_read_failed" % scope] = {"kind": kind, "readFailed": True}
            continue
        try:
            items = json.loads(raw).get("items", [])
        except ValueError:
            snap["rbac"]["%s/_unparseable" % scope] = {"kind": kind, "readFailed": True}
            continue
        for obj in items:
            meta = obj.get("metadata") or {}
            name = meta.get("name") or ""
            ns = meta.get("namespace") or ""
            # CLUSTER-SCOPED (clusterroles, clusterrolebindings): captured UNFILTERED. Until
            # 2026-11-28 this was a name allowlist for all four scopes; it is now applied to the
            # NAMESPACED scopes only (below), which are unchanged.
            #
            # WHAT THE NAME FILTER ACTUALLY COST, measured on krateo-057 on 2026-11-28 (#1218):
            #
            #   unfiltered cluster-scoped RBAC   840 objects (445 ClusterRoles + 395 bindings)
            #   present in a capture             425
            #   MISSED                           415   (49%)
            #   version-named objects            88 of 174 captured (51%) -- the invisible half
            #
            # The invisible half includes Krateo's OWN version-named objects that rotate on every
            # roll (acmefeedbacks-v0-1-0, auditpages-v1-8-187, clickhousemcpservers-v0-1-15,
            # blueprintspages-v1-8-187 and 82 more). #1190's version-rotation pairing in diff() was
            # therefore running on a population missing half the version-named objects. The object
            # that exposed it: clusterroles/internalcabundles-v0-16-0-restaction, no labels (so
            # neither a name search nor a label search reaches it), rules restactions:get and
            # bundles:get.
            #
            # A NAME IS THE WRONG AXIS because a name is the one attribute a new component CHOOSES
            # and this tool does not. Every entry in the old list existed because something was
            # nearly missed, and the next one would have been too. The cluster-scoped half is also
            # the PRIVILEGED half, so it is the last place to be blind.
            #
            # IF SIZE EVER BINDS AGAIN, filter on CONTENT -- does the rule set mention a Krateo API
            # group -- never on the name.
            #
            # NAMESPACED scopes keep the name/namespace match below, measured on 2026-11-25:
            #   roles 458 of 496 (92%), rolebindings 458 of 500 (92%) -- NEARLY VACUOUS by
            #   construction, since the match runs over "<name> <namespace>" and almost every Role
            #   lives in krateo-system. The namespaced capture (920 objects) is believed complete.
            #
            # SIZE: rows are normalised triples rather than raw rules -- raw rules would be several
            # times larger and diff as churn.
            hay = ("%s %s" % (name, ns)).lower()
            if scope in ("roles", "rolebindings") and not any(t in hay for t in ("krateo", "core-provider", "installer", "composition",
                                          "cdc", "snowplow", "kagent", "agentgateway",
                                          "clickstack", "oasgen",
                                          # ADDED 2026-11-25, within an hour of the list being
                                          # written, because a peer about to install a probe named
                                          # its two CLUSTER-SCOPED objects for me -- ClusterRole and
                                          # ClusterRoleBinding `agentiko-prompt-probe` -- and
                                          # "agentiko" was not a pattern. Their objects would have
                                          # been invisible and the diff would have shown no RBAC
                                          # change, which reads as "nothing left behind".
                                          #
                                          # THE LESSON IS ABOUT THE FILTER'S SHAPE, not this entry.
                                          # A name-pattern allowlist fails CLOSED-BLIND: an object
                                          # it does not match is absent from the snapshot and
                                          # therefore absent from the diff, with nothing saying the
                                          # filter declined it. Every addition below exists because
                                          # something was nearly missed, and the next one will too.
                                          # Prefer asking the owner what their objects are CALLED
                                          # over assuming this list covers them -- which is how this
                                          # entry got here, and the only reason it did.
                                          "agentiko", "probe", "bench", "marketplace",
                                          "builder", "portal", "authn", "keycloak",
                                          "identity-lifecycle", "incident", "alert")):
                continue
            key = "%s/%s" % (scope, ("%s/%s" % (ns, name)) if ns else name)
            row = {"kind": kind}
            rules = obj.get("rules")
            if rules is not None:
                triples = set()
                for r in rules:
                    for g in (r.get("apiGroups") or [""]):
                        for res in (r.get("resources") or []):
                            for verb in (r.get("verbs") or []):
                                triples.add("%s/%s:%s" % (g or "core", res, verb))
                row["permits"] = sorted(triples)
                row["nonResourceURLs"] = sorted(
                    u for r in rules for u in (r.get("nonResourceURLs") or []))
            if obj.get("subjects") is not None:
                row["subjects"] = sorted(
                    "%s:%s/%s" % (sub.get("kind"), sub.get("namespace") or "-", sub.get("name"))
                    for sub in (obj.get("subjects") or []))
                ref = obj.get("roleRef") or {}
                row["roleRef"] = "%s/%s" % (ref.get("kind"), ref.get("name"))
            snap["rbac"][key] = row

    return snap


DEFINITION_DIFF_EXCLUDED = frozenset()
"""Captured definition keys that `diff` deliberately does NOT compare.

EMPTY ON PURPOSE, and it stays empty until there is a measured reason. Every name added here must
carry why, because an entry makes the diff blind to that key -- the exact failure this replaced.
`assert_diff_compares_every_captured_key()` in the self-test fails if a captured key is neither
compared nor listed here, so a future key cannot be forgotten the way MigratedValuesValid was.
"""


def provenance_problems(pre, post):
    """Reasons this PAIR cannot be diffed. Empty list means the pair is auditable.

    These are REFUSALS, not warnings, and there is deliberately no flag to bypass them. Every one
    describes a diff whose output would look plausible and mean something other than what the reader
    takes it to mean -- which is worse than no diff at all, because a gap is visible and a wrong
    attribution is not.
    """
    bad = []
    a, b = (pre or {}).get("provenance"), (post or {}).get("provenance")
    for label, prov in (("pre", a), ("post", b)):
        if not isinstance(prov, dict):
            bad.append(
                "the %s snapshot carries NO provenance block, so it cannot be dated or attributed "
                "to a tool version. Written by a roll-snapshot older than the provenance stamp; "
                "re-capture rather than diff it. An undatable snapshot is what let three identical "
                "files pass for three observations." % label)
    if bad:
        return bad
    if a.get("tool_sha256") != b.get("tool_sha256"):
        bad.append(
            "TOOL VERSIONS DIFFER: pre was captured by %s, post by %s. A field this tool started "
            "recording between those versions appears in the post snapshot only, and reads as a "
            "cluster change. Re-capture BOTH ends with one version." % (
                a.get("tool_sha256"), b.get("tool_sha256")))
    if a.get("context") != b.get("context"):
        bad.append(
            "DIFFERENT CLUSTERS: pre is %s, post is %s. Every row would differ and the diff would "
            "describe nothing." % (a.get("context"), b.get("context")))
    pa, pb = a.get("captured_at"), b.get("captured_at")
    if pa and pb and pb < pa:
        bad.append(
            "THE PAIR IS TRANSPOSED: post (%s) is EARLIER than pre (%s). Reversed, every bump reads "
            "as a rollback and every new object as a deletion." % (pb, pa))
    if pa and pb and pa == pb:
        bad.append(
            "BOTH ENDS CARRY THE SAME capture time (%s), so they are one observation used twice. "
            "The diff would be empty whatever the cluster did." % pa)
    return bad


_VER_RE = re.compile(r"^(?P<stem>.+)-(?P<ver>v\d+-\d+-\d+)$")


def _split_rbac_key(key):
    """('scope', 'ns', 'stem', 'ver') for an RBAC key whose NAME ends in -v<d>-<d>-<d>, else None.
    Keys are `scope/name` (cluster-scoped) or `scope/ns/name`; the version is matched on the NAME
    only, never the namespace."""
    parts = key.split("/")
    if len(parts) == 2:
        scope, ns, name = parts[0], "", parts[1]
    elif len(parts) == 3:
        scope, ns, name = parts
    else:
        return None
    m = _VER_RE.match(name)
    if not m:
        return None
    return scope, ns, m.group("stem"), m.group("ver")


def _rotate_ref(a, b, old_v, new_v):
    """True when `a` (a pre-side ref such as `ServiceAccount:ns/<stem>-v<old>` or
    `ClusterRole/<stem>-v<old>`) and `b` are the SAME reference with only the binding's own version
    moved old -> new: same kind, same namespace, same stem, and a -> b carries exactly old_v -> new_v."""
    def split(x):
        head, _, name = x.rpartition("/")
        m = _VER_RE.match(name)
        return (head, m.group("stem"), m.group("ver")) if m else None
    sa, sb = split(a), split(b)
    return bool(sa and sb and sa[0] == sb[0] and sa[1] == sb[1]
                and sa[2] == old_v and sb[2] == new_v)


def diff(pre, post, expect_delta=None, matching=None):
    """Pure, so the self-test drives it without a cluster."""
    out = {"releases": {}, "compositions": {}, "definitions": {},
           "secrets": {}, "rbac": {}, "crds": {}, "problems": []}

    # BEFORE anything is compared. A provenance refusal is not one problem among many: it says the
    # rows below cannot be attributed, so reporting them next to it would invite reading them anyway.
    _prov = provenance_problems(pre, post)
    if _prov:
        out["problems"].extend("UNAUDITABLE PAIR: %s" % p for p in _prov)
        out["refused"] = True
        return out

    pr, po = pre.get("releases", {}), post.get("releases", {})
    out["releases"]["gone"] = sorted(set(pr) - set(po))
    out["releases"]["new"] = sorted(set(po) - set(pr))
    moved = {}
    for k in sorted(set(pr) & set(po)):
        a, b = pr[k], po[k]
        if a != b:
            moved[k] = {f: [a.get(f), b.get(f)] for f in ("chart", "revision", "status")
                        if a.get(f) != b.get(f)}
    out["releases"]["moved"] = moved
    _stalled, _never = stuck_converging(post, prior=pre.get("compositions"))
    for key, ready, at, age in _stalled:
        out["problems"].append(
            "STUCK CONVERGING: %s reads %s since %s (%.1f h). Converging is not converged; a "
            "crash-looping workload child caps at converging, so this never becomes a failure "
            "on its own." % (key, ready, at, age / 3600.0))
    # NEVER EVALUATED is reported, not a problem: its age is the object's lifetime. Putting it in
    # problems would fire on every roll for ever and teach the reader to skip the list.
    for key, ready, at, age in _never:
        out.setdefault("never_evaluated", []).append(
            "%s reads %s and has not moved since creation (%.1f h)" % (key, ready, age / 3600.0))
    _unreadable, _unevaluated, _broken = coverage_problems(post)
    _unsynced, _ch_checked, _ch_nocond, _ch_unknown = unsynced_children(post)
    # ABSOLUTE, not a delta: a child that cannot reconcile is a problem whatever the pre-state
    # said. And the denominator goes in the output so a zero can be told from a blind run.
    out["child_synced"] = {"checked": _ch_checked, "no_condition": _ch_nocond,
                           "unresolved": _ch_unknown}
    for key, child, st in _unsynced:
        out["problems"].append(
            "CHILD NOT SYNCED: %s reads %s, under composition %s which reads %s. The parent's "
            "rollup EXCLUDES a child it never health-evaluated, so this does not surface there."
            % (child, st, key, (post.get("compositions", {}).get(key) or {}).get("Ready")))
    if _ch_unknown:
        out["problems"].append(
            "CHILD SYNCED INCOMPLETE: %d managed child(ren) could not be resolved, so the "
            "child-synced result above is not complete." % _ch_unknown)
    for key, total, evaluated, unread in _broken:
        out["problems"].append(
            "COVERAGE INVARIANT BROKEN: %s has managed=%d evaluated=%d unreadable=%d, so "
            "managed-evaluated-unreadable is negative. A finding about this script or about "
            "core-provider's contract, not about the cluster." % (key, total, evaluated, unread))
    for key, n, total, ready in _unreadable:
        out["problems"].append(
            "CHILDREN UNREADABLE: %s reads %s with %d of %d children the rollup was refused a "
            "read of. The rollup is fail-safe, so this reads green; core-provider calls the "
            "refusal a defect in generated RBAC." % (key, ready, n, total))
    # GROWTH ONLY. The absolute count is a steady state on a healthy cluster (32 of 89
    # compositions on 057), so reporting it per object every time is noise. A count that GREW
    # across the window is the informative case: children appeared that the rollup cannot assess.
    # Reported, not a problem -- new children of an unmodelled kind are normal.
    _pre_gap = {}
    for key, c in (pre.get("compositions") or {}).items():
        cov = c.get("coverage") or {}
        t, e, u = (cov.get("managedChildrenCount"), cov.get("healthEvaluatedChildren"),
                   cov.get("unreadableChildrenCount"))
        if None not in (t, e, u):
            _pre_gap[key] = t - e - u
    for key, n, total, ready in _unevaluated:
        was = _pre_gap.get(key)
        if was is not None and n > was:
            out.setdefault("partial_coverage", []).append(
                "%s reads %s with %d of %d children never health-evaluated, up from %d"
                % (key, ready, n, total, was))
    if out["releases"]["gone"]:
        out["problems"].append("RELEASES DISAPPEARED: %s" % out["releases"]["gone"])
    bad_status = {k: v["status"] for k, v in po.items() if v.get("status") != "deployed"}
    if bad_status:
        out["problems"].append("RELEASES NOT deployed: %s" % json.dumps(bad_status, sort_keys=True))

    if expect_delta is not None:
        off = {}
        for k in sorted(set(pr) & set(po)):
            if matching and matching not in k:
                continue
            try:
                a, b = int(pr[k]["revision"]), int(po[k]["revision"])
            except (TypeError, ValueError):
                off[k] = ["unparseable", pr[k].get("revision"), po[k].get("revision")]
                continue
            if b - a != expect_delta:
                off[k] = [b - a, pr[k]["revision"], po[k]["revision"]]
        out["releases"]["revision_delta_not_%d" % expect_delta] = off
        if off:
            out["problems"].append(
                "REVISION DELTA != %d for %d release(s): %s"
                % (expect_delta, len(off), json.dumps(off, sort_keys=True)))

    pc, poc = pre.get("compositions", {}), post.get("compositions", {})
    out["compositions"]["gone"] = sorted(set(pc) - set(poc))
    out["compositions"]["new"] = sorted(set(poc) - set(pc))
    ch = {}
    frt_uncompared = 0
    for k in sorted(set(pc) & set(poc)):
        a, b = pc[k], poc[k]
        # syncedAt AND syncedMessage ARE CAPTURED BUT DELIBERATELY NOT DIFFED. Both move on every
        # real transition, and core-provider#579's grace message embeds an RFC3339 deadline -- so a
        # message that advances by one reconcile would read as a CHANGE on every affected
        # composition. That is the 52-of-90 noise the agentiko-mcp-server session had to filter out
        # of this very diff: lastTransitionTime-keyed rows swamping three real state changes.
        #
        # So the split is by purpose rather than by availability. The diff's verdict stays keyed on
        # status+reason, which is the granularity a roll is pass/fail at. The two new fields are
        # FORENSICS, read out of the JSON when a specific question needs them -- "is this
        # False/ReconcileError the #579 grace, and until when?" cannot be answered from the reason,
        # because core-provider deliberately did not mint a new reason string for it.
        d = {f: [a.get(f), b.get(f)]
             for f in ("apiVersion", "compositionVersion", "managed", "Ready", "Synced", "uid")
             if a.get(f) != b.get(f)}
        # firstReadyTime AND firstReadyTimeDeclared ARE DIFFED, deliberately, 2026-12-05, and the
        # cost is accepted in advance. Upstream (core-provider#828) writes firstReadyTime ONCE at
        # the first Ready=True and never clears it, so a value that CHANGES after being set is a
        # real defect (a second writer, a clear, a re-stamp), and an instrument that cannot see
        # that is worse than one that is noisy once.
        #
        # THE COST: the first pair that spans the upstream release reports unset -> set on the
        # compositions that were Ready at upgrade (the backfill). Upstream documents that in its
        # release notes, so it is expected and attributable. Suppressing the comparison to avoid
        # known one-time noise would be a workaround, and it would also blind the diff to the
        # defect above.
        #
        # THE BACKFILL IS NOT STRICTLY ONE-SHOT (upstream's wording, not verified here): with the
        # idempotent write, any Ready composition still lacking the field -- e.g. its CRD not yet
        # regenerated, so the write was pruned -- gets it on a LATER pass. What IS one-shot PER
        # COMPOSITION is the moment the field FIRST APPEARS. So the fleet-wide wave can arrive
        # spread across several passes as CRDs are regenerated, and consecutive snapshots may
        # report the field appearing on DIFFERENT compositions each time. A second wave of
        # appearances after the first roll is that, not a controller rewriting the field; a
        # composition whose value CHANGES, or whose appeared value later disappears, is the defect.
        #
        # firstReadyTimeDeclared IS DIFFED TOO, and the choice is not symmetrical with the above.
        # It belongs to the CRD, so a CRD-only roll flips False -> True on every composition at
        # once with nothing wrong on any object. That is a fleet-wide row, but it is the one
        # transition that says "the CRD can now carry the writer's field" -- the moment the
        # absent-value attribution above changes meaning -- so a reader needs it beside the value,
        # not inferred. True -> False is the unwelcome direction: a CRD DOWNGRADE, after which
        # writes are pruned again. Unlike the False -> True wave it is a genuine ALARM, not
        # expected noise, and a fleet-wide row of it is the signal.
        #
        # ONLY WHEN BOTH ROWS CAPTURED THE KEY. A snapshot written before this change has no such
        # key at all; comparing its missing key with a captured None would report a "change" on
        # every composition that is a fact about the OLD TOOL, not the cluster. Those rows are
        # counted in compositions.firstReadyTimeUncompared, written even when 0, so a reader can
        # tell "nothing moved" from "nothing was comparable".
        _frt_fields = ("firstReadyTime", "firstReadyTimeDeclared")
        if all(f in a and f in b for f in _frt_fields):
            d.update({f: [a[f], b[f]] for f in _frt_fields if a[f] != b[f]})
        else:
            frt_uncompared += 1   # per COMPOSITION, not per key
        if d:
            ch[k] = d
    out["compositions"]["changed"] = ch
    out["compositions"]["firstReadyTimeUncompared"] = frt_uncompared
    recreated = {k: v["uid"] for k, v in ch.items() if "uid" in v}
    if recreated:
        out["problems"].append(
            "COMPOSITIONS RECREATED (uid changed -- NOT an in-place update): %s"
            % json.dumps(recreated, sort_keys=True))
    if out["compositions"]["gone"]:
        out["problems"].append("COMPOSITIONS DISAPPEARED: %s" % out["compositions"]["gone"])
    # The composition counterpart of the definitions check below, which existed while this one did
    # not. A composition whose Ready reason is in the FAILED class is the state krateoEval maps to
    # failed, which the umbrella inherits.
    #
    # CORRECTED 2026-11-17, same day it was written. I first said this is "not a state that
    # settles on its own". core-provider then read the Deployment controller's source
    # (k8s.io/kubernetes v1.36.4 pkg/controller/deployment/progress.go:40-100) and one arm of it
    # DOES settle: the progress switch runs on every sync while the rollout is incomplete, and
    # DeploymentProgressing -- any gain in updated, ready or available replicas -- is evaluated
    # BEFORE DeploymentTimedOut. So ProgressDeadlineExceeded flaps back to Progressing=True on
    # the next bit of progress, even before completion. A slow rollout therefore produces a
    # TRANSIENT failed reading inside the very window a roll samples.
    #
    # AND THE TWO LAYERS DISAGREE FOR UP TO ONE RESYNC, neither being wrong -- BUT ONLY FROM A
    # VERSION NOTHING RUNS YET. core-provider corrected this after I first wrote it, and the
    # correction matters because the sentence states a behaviour BY VERSION:
    #
    #   core-provider#557 (7da7248) is on their MAIN and in NO RELEASE. 057 runs 2.13.105 and
    #   tag 1 carries 2.13.107; NEITHER has the CD Deployment watch, the rollout rule, or the pod
    #   cause. The requirement is "core-provider >= the first release containing 7da7248", and
    #   that version does not exist yet -- it is held behind this repo's roll and frontend's #457.
    #
    # FROM that release: a CD's controller watches its Deployment, so the CD heals on the
    # Deployment's own event while a COMPOSITION heals only at its next reconcile (3m default).
    # Expect a CD Available while its composition still reads failed, and do not treat it as a
    # contradiction.
    #
    # BEFORE that release, which is TODAY on both clusters, the asymmetry is WORSE and in the
    # opposite direction: a CD reads Available from DECLARED REPLICAS and only re-checks at its
    # 3m poll, so **a CD can read Available while its own controller is not up at all**. So on
    # 2.13.105 and 2.13.107 a green CD is not evidence that its controller is running, and the
    # composition is the better of the two signals -- the reverse of the advice above.
    # THREE-WAY, not a membership filter. Until 2026-11-24 this was a bare comprehension over
    # FAILED_REASONS with NO else, so a composition reading an UNRECOGNISED reason was neither
    # reported as failed nor reported at all -- silently dropped. The definitions classifier below
    # has had an `else -> unclassified` bucket all along; compositions did not, and the asymmetry
    # was invisible because every reason core-provider had shipped was already in the tuple.
    # Found 2026-11-23 when core-provider announced `InstallFailing` BEFORE merging it: a component
    # whose install hooks never pass would have produced NO FINDING AT ALL on this path.
    # Fixing the CLASS, not the instance: adding one string to the tuple would leave the next new
    # reason equally silent. Same shape as the blind diff shipped in #1136 and fixed in #1139.
    comps = (post.get("compositions") or {})
    failed, comp_other = {}, {}
    for k, v in comps.items():
        ready = str(v.get("Ready", ""))
        if ready == "True/Available":
            continue
        reason = ready.split("/", 1)[-1]
        if reason in FAILED_REASONS:
            failed[k] = v.get("Ready")
        elif reason in COMP_CONVERGING_REASONS or reason in COMP_CONVERGED_REASONS \
                or reason in COMP_UNEVALUATED_REASONS:
            continue            # owned by stuck_converging() / never_evaluated(), or healthy
        elif ready in ("", "None") or reason in ("", "None"):
            continue            # a gap in the capture is not a finding about the cluster
        else:
            comp_other[k] = v.get("Ready")
    if failed:
        out["problems"].append(
            "COMPOSITIONS FAILED: %d -- %s. The umbrella inherits these. RE-SNAPSHOT BEFORE "
            "CONCLUDING: after core-provider #498 one arm of Unavailable HEALS ON ITS OWN. A "
            "workload that overran its progressDeadlineSeconds (600s default) reads Unavailable "
            "until its next pod becomes ready, then Creating, then Available -- Kubernetes' "
            "Deployment controller re-evaluates Progressing on ANY gain in updated, ready or "
            "available replicas, so ProgressDeadlineExceeded does NOT latch. The other arm, "
            "availability lost after a COMPLETED rollout, is the crash loop and does not heal. "
            "Only the child message distinguishes them and this tool does not read messages, so "
            "the rule is a SECOND SNAPSHOT after the composition's resync interval (3m default) "
            "plus slack -- the 900s stuck bound above is that slack."
            % (len(failed), json.dumps(failed, sort_keys=True)))

    if comp_other:
        out["problems"].append(
            "COMPOSITIONS with an UNCLASSIFIED reason: %d of %d -- %s. Not True/Available, not a "
            "known failed reason, and not a known converging one. This bucket exists because a "
            "membership filter silently DROPS a reason nobody has taught it: core-provider ships "
            "new Ready reasons (InstallFailing is one), and an unrecognised reason must be LOUD "
            "rather than absent. Classify it -- if it is a failure add it to FAILED_REASONS and to "
            "hack/ready-reasons.yaml, if it is transient add it to COMP_CONVERGING_REASONS."
            % (len(comp_other), len(comps), json.dumps(comp_other, sort_keys=True)))

    pd, pod = pre.get("definitions", {}), post.get("definitions", {})
    out["definitions"]["gone"] = sorted(set(pd) - set(pod))
    out["definitions"]["new"] = sorted(set(pod) - set(pd))
    dch = {}
    for k in sorted(set(pd) & set(pod)):
        a, b = pd[k], pod[k]
        # EVERY captured key is compared, MINUS an explicit exclusion list. It was an INCLUDE
        # list of six names until 2026-11-23, and that shape fails silently: #1136 added
        # `MigratedValuesValid` to the capture and to the classifier, the self-test went 61 -> 73
        # cases, CI was green, and the diff did not compare the new key at all. Found by planting
        # None -> "False/MigrationFailed" on cert-manager/cert-manager and getting an EMPTY diff.
        # `compositionId` had been uncompared the same way, with no comment claiming it was meant to
        # be -- a changed compositionId on the same definition key means it now belongs to a
        # DIFFERENT composition, which is exactly the silent re-parenting a roll can cause.
        #
        # An include list fails CLOSED-BLIND (a new key is silently uncompared); an exclusion list
        # fails OPEN-NOISY (a new key is compared, perhaps spuriously). For an instrument whose job
        # is to report change, noisy is strictly safer than blind: noise is visible and gets fixed,
        # blindness reads exactly like "nothing happened".
        #
        # Measured before switching, on a quiet pre/post pair from 057 (79 definitions, nothing
        # between the two captures): 0 of 79 rows would differ on compositionId and 0 of 79 on
        # MigratedValuesValid. So neither addition brings noise with it.
        d = {f: [a.get(f), b.get(f)]
             for f in sorted(set(a) | set(b))
             if f not in DEFINITION_DIFF_EXCLUDED and a.get(f) != b.get(f)}
        if d:
            dch[k] = d
    out["definitions"]["changed"] = dch
    if out["definitions"]["gone"]:
        out["problems"].append("COMPOSITIONDEFINITIONS DISAPPEARED: %s" % out["definitions"]["gone"])

    # observedGeneration LAGGING generation, at the END of the window. Added 2026-11-25 after a
    # reader control exposed that this tool had never read the field at all: I used
    # `observedGeneration` as the POSITIVE CONTROL for an unrelated grep, got ZERO hits across
    # hack/ and .github/scripts/, and found that keycloak's rows report "58/58
    # observedGeneration == generation" while my own converged/not-converged verdict ignored it.
    #
    # THREE WAYS THIS WOULD HAVE MISFIRED, all named by core-provider BEFORE I wrote it:
    #   (1) ON A CompositionDefinition THE FIELD EXISTS ONLY FROM core-provider 2.13.130. 057 runs
    #       2.13.129, so it is ABSENT there -- and ABSENT MEANS UNKNOWN, NOT BEHIND. Gating on
    #       presence is why this does not report all 79 definitions on 057 on its first run.
    #   (2) IT CAN BE BEHIND LEGITIMATELY: during a version bump's update (Ready kept from the old
    #       version), while paused, under a withheld update, or while Observe errors
    #       (NotObserved). So "any pair disagrees" would fire at EVERY chart bump -- which is what
    #       a roll IS. This runs in `diff`, which the caller invokes AFTER the window closes, and
    #       it reports the Ready reason beside each lag so a legitimate one is recognisable.
    #   (3) ON A COMPOSITION the composition controller writes its own observedGeneration on a
    #       successful pass (predating core-provider#644), and a PAUSED composition legitimately
    #       stays behind -- so the converged/paused reasons are excluded here too.
    #
    # A check that fires on every roll is worse than no check, because it trains the reader to
    # skip the line. That is the same reason AvailablePartialCoverage is not in FAILED_REASONS.
    lag = {}
    for scope, rows in (("definition", pod), ("composition", post.get("compositions", {}))):
        for k, v in sorted(rows.items()):
            g, og = v.get("generation"), v.get("observedGeneration")
            if g is None or og is None:
                continue  # (1) absent means unknown
            if og >= g:
                continue
            ready = v.get("Ready") or "<none>"
            reason = str(ready).split("/", 1)[-1]
            # (2)/(3) a lag with a converged-or-paused reason is the legitimate case
            if reason in ("ReconcilePaused", "ReconcileGracefullyPaused", "UpdateWithheldByPolicy",
                          "NotObserved"):
                continue
            lag["%s %s" % (scope, k)] = {"generation": g, "observedGeneration": og, "Ready": ready}
    if lag:
        out["problems"].append(
            "observedGeneration BEHIND generation on %d object(s) at the END of the window -- %s. "
            "The controller has not yet acknowledged the spec it was given, so a Ready condition "
            "here may describe the PREVIOUS generation. Absent observedGeneration is NOT reported "
            "(on a CompositionDefinition the field exists only from core-provider 2.13.130), and a "
            "lag whose Ready reason is paused/withheld/NotObserved is NOT reported either, because "
            "those lag legitimately."
            % (len(lag), json.dumps(lag, sort_keys=True)))
    # observedGeneration == generation AND Ready=False: OBSERVED AND REFUSED. A third state, distinct
    # from "behind" (og < gen, above) and from healthy (og == gen, Ready=True). The lag arm's
    # `og >= g: continue` is correct for what it measures -- the controller has acknowledged the
    # spec -- but it makes this tool SILENT on a controller that acknowledged the spec, concluded it
    # cannot proceed, and set Ready=False. core-provider 2.13.161 is the release whose refusal
    # states make this reachable. Not gated on a version: an absent og is skipped (unknown), exactly
    # as above, so a cluster without the field reports nothing here.
    #
    # THE SAME MISFIRE RULE AS THE LAG ARM. Ready=False with og == gen is also the NORMAL state of
    # every object mid-roll (Creating, HelmOperationInProgress, Deleting ...), and of a paused or
    # withheld one, so reporting every False would fire on every roll. Reasons owned by another arm
    # (converging, unevaluated, paused/withheld) are skipped; a FAILED or UNCLASSIFIED reason is
    # reported -- an unrecognised reason must be loud here as well. Those same objects may ALSO
    # appear under COMPOSITIONS FAILED / the CD checks; this arm adds the fact that the controller
    # had already observed the current spec, which is what separates a refusal from a lag.
    # Only Ready is captured per row (plus Synced / MigratedValuesValid on a definition), so this
    # reads Ready's status+reason as captured and adds NO capture field.
    _quiet = (set(COMP_CONVERGING_REASONS) | set(COMP_CONVERGED_REASONS)
              | set(COMP_UNEVALUATED_REASONS) | set(CD_CONVERGING_REASONS)
              | {"ReconcilePaused", "ReconcileGracefullyPaused", "UpdateWithheldByPolicy",
                 "NotObserved"})
    refused = {}
    for scope, rows in (("definition", pod), ("composition", post.get("compositions", {}))):
        for k, v in sorted(rows.items()):
            g, og = v.get("generation"), v.get("observedGeneration")
            if g is None or og is None or og != g:
                continue
            ready = str(v.get("Ready") or "")
            status, _, reason = ready.partition("/")
            if status != "False" or reason in _quiet:
                continue
            if (scope == "definition" and reason in CD_EXPECTED_WHILE_DELETING
                    and v.get("deletionTimestamp")):
                continue
            refused["%s %s" % (scope, k)] = {"generation": g, "observedGeneration": og,
                                             "Ready": ready}
    if refused:
        out["problems"].append(
            "observedGeneration == generation AND Ready=False on %d object(s) -- %s. The controller "
            "has already observed the current spec and still reports not-Ready: a REFUSAL, not a "
            "lag. Re-snapshotting will not clear it by waiting for the controller to catch up. "
            "Converging (Creating/Deleting/HelmOperationInProgress ...), paused/withheld and "
            "unevaluated reasons are NOT reported here -- other checks own them."
            % (len(refused), json.dumps(refused, sort_keys=True)))
    # THE ONE THAT PROTECTS THE ROLL VERIFICATION. A CD still reading False/Unavailable after the
    # roll is the state krateoEval maps to FAILED, which the umbrella inherits and
    # check-ready-gate blocks on. Not-yet-settled and genuinely broken look identical in a single
    # sample, so this is reported as a problem and the caller re-snapshots rather than treating it
    # as a verdict. readyAt is in the changed set above so the window is bounded, not just sampled.
    # CLASSIFIED BY REASON, AND CONVERGING IS BOUNDED BY TIME RATHER THAN REPORTED OUTRIGHT.
    # Changed 2026-11-17, and the previous behaviour was defensible rather than wrong: it reported
    # every CD not reading True/Available, because Creating has NO DEADLINE and a CD stuck in it
    # forever would otherwise be invisible. That is still true. What changed is the base rate --
    # from core-provider 2.13.108 `Available` requires a COMPLETED ROLLOUT, so Creating is the
    # normal state of every CD whose controller Deployment is rolling. Reporting it outright would
    # make the list ~70 long on a healthy roll, and a list that is always long is never read.
    #
    # So the three buckets differ in what they mean, not just in wording:
    #   failed       classified `failed` by the registry -> a problem NOW, do not wait it out
    #   converging   Creating/Deleting -> a problem ONLY past CONVERGING_BUDGET_S, measured from
    #                readyAt, the same bound stuck_converging() applies to compositions. This is
    #                what keeps the old concern (no deadline) without the new noise.
    #   unclassified neither Available nor either of the above -> a problem, because an unknown
    #                reason is where this file having drifted from core-provider's table shows up
    cd_failed, cd_conv_late, cd_other, cd_teardown = {}, {}, {}, {}
    for k, v in pod.items():
        ready = str(v.get("Ready", ""))
        if ready == "True/Available":
            continue
        reason = ready.split("/", 1)[-1]
        if reason in CD_FAILED_REASONS:
            # THE ONE EXCLUSION, AND IT REQUIRES BOTH FIELDS -- see CD_EXPECTED_WHILE_DELETING.
            # A definition being DELETED whose remote target cannot be reached is the expected
            # terminal state of a teardown, so it is counted apart and quiet (the same shape as
            # crds.relabelledOnly) rather than reported as a roll regression. The same reason with
            # NO deletionTimestamp falls through to cd_failed and stays loud: this narrows WHEN the
            # exclusion applies, never WHETHER the reason is a failure. The test is nested inside
            # the failed branch deliberately -- if the reason were ever dropped from
            # CD_FAILED_REASONS it would land in the UNCLASSIFIED bucket and be loud, which is the
            # safe direction for a classifier to fail in.
            if reason in CD_EXPECTED_WHILE_DELETING and v.get("deletionTimestamp"):
                cd_teardown[k] = v.get("Ready")
                continue
            cd_failed[k] = v.get("Ready")
        elif reason in CD_CONVERGING_REASONS:
            late = cd_stuck_converging(v)
            if late is not None:
                cd_conv_late[k] = late
        else:
            cd_other[k] = v.get("Ready")
    # COUNTED APART AND QUIET, and WRITTEN ALWAYS -- including empty, which is the denominator rule
    # this file keeps applying: "nothing was excluded" and "this tool does not exclude" are
    # different claims, and an ABSENT key here means a snapshot taken before #785 was vendored
    # rather than a teardown-free cluster. The rows name the definitions, not just a count, because
    # a definition whose finalizer is held pending a human decision is something an operator wants
    # to read AFTER the roll even though it is not attributable to the roll.
    out["definitions"]["failedExpectedWhileDeleting"] = cd_teardown
    # MigratedValuesValid, reported SEPARATELY from the Ready classification because it is a
    # different condition type and core-provider confirmed it never touches Ready. A definition can
    # be Ready=True/Available and still hold instances the served version refuses.
    mv_failed, mv_unver = {}, {}
    for k, v in pod.items():
        raw = v.get("MigratedValuesValid")
        if not raw:
            continue  # ABSENT means no migration since the release -- NOT a pass. Never counted.
        reason = str(raw).split("/", 1)[-1]
        if reason in MV_FAILED_REASONS:
            mv_failed[k] = raw
        elif reason in MV_UNVERIFIED_REASONS:
            mv_unver[k] = raw
    if mv_failed:
        out["problems"].append(
            "MIGRATED VALUES REFUSED: %d definition(s) hold instances the served version REFUSES"
            " -- %s. Validation ratcheting let those instances migrate, so they are STORED and"
            " nothing is broken yet: the failure lands on the next write that touches a refused"
            " field, which may be a controller's and may be days later. A pin bump is one of these"
            " migrations, so this is attributable to the roll."
            % (len(mv_failed), json.dumps(mv_failed, sort_keys=True)))
    if mv_unver:
        out["problems"].append(
            "MIGRATED VALUES NOT JUDGED: %d definition(s) read Unknown/ValidationIncomplete -- %s."
            " NOTHING WAS REFUSED; the dry run could not complete for some instances. That is a gap"
            " in the check, not a finding about the values, and it must not be read either way."
            % (len(mv_unver), json.dumps(mv_unver, sort_keys=True)))

    if cd_failed:
        out["problems"].append(
            "COMPOSITIONDEFINITIONS FAILED: %d of %d -- %s. These reasons are classified `failed`"
            " in ready-reasons.yaml's compositionDefinition namespace, so this is NOT a settling"
            " roll and waiting will not clear it. The %d definition(s) held in a TEARDOWN awaiting"
            " a human decision are NOT counted here -- see definitions.failedExpectedWhileDeleting."
            % (len(cd_failed), len(pod), json.dumps(cd_failed, sort_keys=True), len(cd_teardown)))
    if cd_conv_late:
        out["problems"].append(
            "COMPOSITIONDEFINITIONS CONVERGING PAST %ds: %d of %d -- %s. Creating/Deleting is"
            " EXPECTED during a roll (from 2.13.108 `Available` requires a completed rollout), so"
            " this is reported only past the budget. Creating has no deadline of its own, which is"
            " why the bound exists at all."
            % (CONVERGING_BUDGET_S, len(cd_conv_late), len(pod),
               json.dumps(cd_conv_late, sort_keys=True)))
    if cd_other:
        out["problems"].append(
            "COMPOSITIONDEFINITIONS with an UNCLASSIFIED reason: %d of %d -- %s. Not Available,"
            " not a known failure, not a known converging state -- so check it against"
            " core-provider's docs/cd-ready-reasons.md rather than assuming it is benign. This is"
            " where a drift between that table and ready-reasons.yaml surfaces."
            % (len(cd_other), len(pod), json.dumps(cd_other, sort_keys=True)))

    ps, pos = pre.get("secrets", {}), post.get("secrets", {})
    # THE WATCHED SET IS THE KEY SET, and an absent key means NEVER WATCHED, not deleted.
    # capture() writes an entry for EVERY ref passed in --secret, including {"present": False}
    # for one that does not exist. So a ref missing from a side's `secrets` map was never asked
    # for on that side, and the two sides are then answering different questions.
    #
    # WITHOUT THIS CHECK BOTH DIRECTIONS INVENT A PROBLEM, which is how I found it: a pre
    # captured with --secret A and a post with --secret A --secret B reported
    # "SECRET KEY SET CHANGED: B None -> [...]", and the reverse reported
    # "SECRET DISAPPEARED: B" for a Secret that was alive and simply unwatched. Both read as a
    # roll having destroyed a credential.
    #
    # IT REFUSES RATHER THAN SKIPPING THE ASYMMETRIC REFS. Skipping would compare fewer Secrets
    # than the operator asked about and report success, which is the failure this whole tool
    # exists to avoid -- a narrowed comparison that says nothing about having narrowed. A diff
    # whose two sides watched different sets is not a weaker answer, it is a different question.
    if set(ps) != set(pos):
        only_pre, only_post = sorted(set(ps) - set(pos)), sorted(set(pos) - set(ps))
        out["problems"].append(
            "REFUSING THE SECRET DIFF: the two snapshots watched DIFFERENT --secret sets, so no"
            " comparison between them is meaningful. pre watched %d, post watched %d;"
            " only in pre: %s; only in post: %s. Re-capture both sides with the same --secret"
            " arguments. Nothing about these Secrets is being asserted either way."
            % (len(ps), len(pos), json.dumps(only_pre), json.dumps(only_post)))
    else:
        for k in sorted(ps):
            a, b = ps.get(k, {}), pos.get(k, {})
            if a.get("present") and not b.get("present"):
                out["problems"].append("SECRET DISAPPEARED: %s" % k)
                continue
            if a.get("dataKeys") != b.get("dataKeys"):
                out["problems"].append("SECRET KEY SET CHANGED: %s %s -> %s"
                                       % (k, a.get("dataKeys"), b.get("dataKeys")))
            if a.get("resourceVersion") != b.get("resourceVersion"):
                out["secrets"][k] = {
                    "written": True,
                    "note": ("resourceVersion moved, so it WAS written. This does NOT establish "
                             "that any VALUE changed -- a controller re-applying identical bytes "
                             "produces the same trace. Only a functional test with the credential "
                             "can answer that, and this tool never reads one."),
                    "writes": b.get("writes"),
                }

    # ---- RBAC, 2026-11-25 ----------------------------------------------------------------------
    # A PERMISSION GRANT IS A PROBLEM, not an informational row. Every other section here reports
    # movement and lets the reader judge; a widened grant is reported as a PROBLEM because the
    # whole reason this section exists is that its absence let "nothing changed" stand across one.
    pr, po = pre.get("rbac", {}) or {}, post.get("rbac", {}) or {}
    blind = sorted(k for k in set(pr) | set(po) if k.endswith(("/_read_failed", "/_unparseable")))
    if blind:
        # A READ FAILURE IS NOT A QUIET DIFF. Without this, a cluster whose clusterroles could not be
        # listed reports no RBAC change -- the exact shape of false reassurance this section was
        # added to remove.
        out["problems"].append(
            "RBAC NOT READ on one or both ends (%s): this diff says NOTHING about permissions. "
            "A failed list and an unchanged cluster are indistinguishable once the rows are gone."
            % json.dumps(blind, sort_keys=True))
    out["rbac"]["gone"] = sorted(k for k in set(pr) - set(po) if not k.endswith(("/_read_failed", "/_unparseable")))
    out["rbac"]["new"] = sorted(k for k in set(po) - set(pr) if not k.endswith(("/_read_failed", "/_unparseable")))
    widened, narrowed, subj = {}, {}, {}
    for k in sorted(set(pr) & set(po)):
        a, b = pr[k] or {}, po[k] or {}
        pa, pb = set(a.get("permits") or []), set(b.get("permits") or [])
        gained, lost = sorted(pb - pa), sorted(pa - pb)
        if gained:
            widened[k] = gained
        if lost:
            narrowed[k] = lost
        sa, sb = set(a.get("subjects") or []), set(b.get("subjects") or [])
        if sa != sb or a.get("roleRef") != b.get("roleRef"):
            subj[k] = {"subjectsAdded": sorted(sb - sa), "subjectsRemoved": sorted(sa - sb),
                       "roleRef": [a.get("roleRef"), b.get("roleRef")]}
    # ---- VERSION-ROTATED RBAC PAIRING, 2026-11-28 -----------------------------------------------
    # Composition RBAC carries the composition version IN ITS NAME (installers-v0-3-712), so a bump
    # deletes one name and creates another. Matching by exact name alone reports every such object as
    # new/gone and never compares the permits against its predecessor. Measured on krateo-057 0.3.712
    # -> 0.3.713: a human had to pair the names by hand to learn nothing widened.
    #
    # PAIR only gone/new keys that differ ONLY by the trailing version of the NAME, in the same scope
    # (bucket) and namespace, with an IDENTICAL stem and EXACTLY ONE candidate on each side. Two or
    # more candidates on either side is NOT guessed at: they stay new/gone and a problem says so.
    gone_l, new_l = list(out["rbac"]["gone"]), list(out["rbac"]["new"])
    cand_g, cand_n = {}, {}
    for k in gone_l:
        sp = _split_rbac_key(k)
        if sp:
            cand_g.setdefault(sp[:3], []).append((k, sp[3]))
    for k in new_l:
        sp = _split_rbac_key(k)
        if sp:
            cand_n.setdefault(sp[:3], []).append((k, sp[3]))
    paired, rotated, declined = [], 0, []
    for sk in sorted(set(cand_g) & set(cand_n)):
        gs, ns_ = cand_g[sk], cand_n[sk]
        label = "%s/%s%s" % (sk[0], (sk[1] + "/") if sk[1] else "", sk[2])
        if len(gs) != 1 or len(ns_) != 1:
            declined.append(
                "RBAC VERSION PAIRING DECLINED for stem %s: %d pre candidate(s) %s vs %d post "
                "candidate(s) %s -- not guessing which replaces which, so these stay reported as "
                "gone/new and their permits were NOT compared."
                % (label, len(gs), json.dumps(sorted(k for k, _ in gs)),
                   len(ns_), json.dumps(sorted(k for k, _ in ns_))))
            continue
        (ko, vo), (kn, vn) = gs[0], ns_[0]
        a, b = pr[ko] or {}, po[kn] or {}
        pair_label = "%s: %s -> %s" % (label, vo, vn)
        bad = False
        gained = sorted(set(b.get("permits") or []) - set(a.get("permits") or []))
        gained_urls = sorted(set(b.get("nonResourceURLs") or []) - set(a.get("nonResourceURLs") or []))
        if gained or gained_urls:
            widened[pair_label] = gained + ["nonResourceURL:%s" % u for u in gained_urls]
            bad = True
        lost = sorted(set(a.get("permits") or []) - set(b.get("permits") or []))
        if lost:
            narrowed[pair_label] = lost
        if "subjects" in a or "subjects" in b or "roleRef" in a or "roleRef" in b:
            sa, sb = set(a.get("subjects") or []), set(b.get("subjects") or [])
            rem, add = sorted(sa - sb), sorted(sb - sa)
            # a subject that is just this binding's own version moving, same kind and namespace, is
            # the mechanical consequence of the bump. Anything else is a real subject change.
            for r in list(rem):
                for ad in list(add):
                    if _rotate_ref(r, ad, vo, vn):
                        rem.remove(r)
                        add.remove(ad)
                        break
            ra, rb_ = a.get("roleRef"), b.get("roleRef")
            ref_changed = ra != rb_ and not (ra and rb_ and _rotate_ref(ra, rb_, vo, vn))
            if rem or add or ref_changed:
                subj[pair_label] = {"subjectsAdded": add, "subjectsRemoved": rem,
                                    "roleRef": [ra, rb_]}
                bad = True
        paired.append((ko, kn))
        if not bad:
            rotated += 1
    done_g, done_n = set(k for k, _ in paired), set(k for _, k in paired)
    out["rbac"]["gone"] = [k for k in gone_l if k not in done_g]
    out["rbac"]["new"] = [k for k in new_l if k not in done_n]
    out["rbac"]["versionPaired"] = len(paired)
    out["rbac"]["versionRotated"] = rotated
    out["problems"].extend(declined)
    out["rbac"]["widened"] = widened
    out["rbac"]["narrowed"] = narrowed
    out["rbac"]["subjectsChanged"] = subj
    if out["rbac"]["new"]:
        out["problems"].append(
            "NEW RBAC OBJECT(S): %s" % json.dumps(out["rbac"]["new"], sort_keys=True))
    if widened:
        out["problems"].append(
            "PERMISSIONS WIDENED on %d object(s): %s -- each entry is an (apiGroup/resource:verb) "
            "triple the subject could NOT exercise before this roll."
            % (len(widened), json.dumps(widened, sort_keys=True)))
    if subj:
        out["problems"].append(
            "RBAC SUBJECTS OR roleRef CHANGED on %d binding(s): %s -- a binding whose subject moved "
            "grants an existing role to someone new, which no permits diff would show."
            % (len(subj), json.dumps(subj, sort_keys=True)))
    # narrowed is NOT a problem: removing a permission is the safe direction, and reporting it as one
    # would train the reader to ignore this section during a deliberate tightening (core-provider#677
    # moves exactly one grant from a ClusterRole to a namespaced Role, which will narrow here).

    # ---- CRDs, 2026-11-29 ----------------------------------------------------------------------
    # SAME SHAPE AS RBAC ABOVE -- gone / new / changed over keyed rows, with the read-failure
    # sentinels filtered out of the sets and reported as a refusal instead.
    #
    # WHICH ROWS ARE PROBLEMS:
    #
    #   NEW                     a cluster-scoped kind this roll created. SEE BELOW -- this one was
    #                           argued both ways and the decision is deliberate.
    #   GONE                    deleting a CRD cascades to every custom resource of that kind, so
    #                           this is data loss, not churn, and a pin bump has no business doing
    #                           it. Almost never expected.
    #   served version REMOVED  the client-visible API surface shrank. Clients pinned to that
    #                           version start failing, and storedVersions says whether objects were
    #                           written at it. ADDING one is the both-served arm and is safe.
    #   creationTimestamp MOVED the name is the same object to a reader and a DIFFERENT object to
    #                           the API server: the CRD was deleted and recreated inside the
    #                           window, with the cascade that implies.
    #
    # WHY A NEW CRD IS LOUD, written out because the next person will reasonably disagree. The
    # tempting argument is "nothing was lost, so nothing is a problem" -- a -crds bump adding kinds
    # is the component doing its job, and a section that fires on every bump teaches the reader to
    # skip it, which is exactly why `narrowed` RBAC and NEVER EVALUATED are reported rather than
    # flagged. That argument is the right default for most sections and it FAILS FOR THIS ONE,
    # because of why the section exists:
    #
    #   On 0.3.731 four cluster-scoped CRDs appeared on krateo-057 and went unnoticed. Reading that
    #   roll's diff afterwards, the reader saw "3 PROBLEM(S) -- see above", read those three, and
    #   stopped. If NEW CRDs are rows-but-not-problems the same failure recurs with the data
    #   present and unread. A section added BECAUSE something went unnoticed must not make its
    #   central finding quiet.
    #
    # AND THE NOISE OBJECTION DOES NOT SURVIVE THIS TOOL'S OWN PRECEDENT: the RBAC section reported
    # 86 NEW Roles and RoleBindings on that same roll as a problem, and that was useful rather than
    # annoying -- it was read, understood as expected churn, and written into the tag message. So
    # expected-but-significant churn is already loud here. CRDs earn it more than RBAC does: they
    # are cluster-scoped, effectively permanent, outlive the release that created them, and a -crds
    # bump is rare -- a handful of rolls a month, not every one. A GONE CRD is loud already, and a
    # NEW one is the same class of event seen from the other side.
    #
    # A LABEL REWRITE IS NOT A CREATION, AND THAT IS WHAT MAKES "NEW IS LOUD" TOLERABLE. 46 of the
    # 50 widget CRDs on 057 moved to composition-installed-version v1-8-132 while keeping
    # creationTimestamp 2026-08-24T15:53:50Z. Those rows are counted as relabelledOnly and stay
    # QUIET: they genuinely are noise, and without the creationTimestamp distinction every -crds
    # bump would report 50 "new" CRDs and the loudness would be worthless.
    pr, po = pre.get("crds"), post.get("crds")
    absent = [label for label, v in (("pre", pr), ("post", po)) if not isinstance(v, dict)]
    if absent:
        # EVERY SNAPSHOT TAKEN BEFORE 2026-11-29 LACKS THIS KEY, so the missing-key case is the
        # common one, not an edge. It is reported in the output and NOT as a problem when BOTH ends
        # lack it: the pair is auditable for everything it did capture, the verdict it reached when
        # it was taken still stands, and a problem line here would fire on every archived pair
        # while being the one case nothing can be done about. What it must never do is read as
        # quiet -- `"crds": {"notCaptured": ["pre", "post"]}` cannot be mistaken for "no CRD
        # changed", which is the whole failure this section exists to remove.
        #
        # ONE END ONLY is different and IS a problem: every CRD on the captured end would otherwise
        # read as created or deleted by the roll. In practice the provenance refusal catches it
        # first, since the two ends must then have been written by different tool versions -- but
        # this does not depend on that, because a hand-assembled or truncated snapshot reaches here
        # with matching provenance and no rows.
        out["crds"]["notCaptured"] = absent
        if len(absent) == 1:
            out["problems"].append(
                "CRDS CAPTURED ON ONE END ONLY (%s has no `crds` key): this diff says NOTHING "
                "about CustomResourceDefinitions, and comparing the ends would report every CRD on "
                "the captured side as created or deleted by the roll." % absent[0])
    elif sorted(k for k in set(pr) | set(po) if k.startswith("_")):
        # A READ FAILURE IS NOT AN EMPTY CLUSTER. Without this, a `get crd` that failed on one end
        # reports no CRD change at all -- and a -crds pin bump would read as having installed
        # nothing, which is the most reassuring thing a broken capture can say.
        #
        # AND THE COMPARISON IS SUPPRESSED, which is where this deliberately departs from the RBAC
        # block above. RBAC filters the sentinel keys out of its sets but still takes the set
        # difference, so a failed `get clusterroles` on the pre end reports the post end's ENTIRE
        # ClusterRole population as NEW. That is exactly the empty-set reading the sentinel exists
        # to prevent, with the true line buried under hundreds of fabricated ones. A blind end
        # supports no row here: the refusal is the whole output. It is also why the comparison
        # below needs no sentinel filter -- it is unreachable while one is present.
        blind = sorted(k for k in set(pr) | set(po) if k.startswith("_"))
        out["crds"]["blind"] = blind
        out["problems"].append(
            "CRDS NOT READ on one or both ends (%s): this diff says NOTHING about "
            "CustomResourceDefinitions. A failed list and an unchanged cluster are "
            "indistinguishable once the rows are gone, so nothing is reported as new, gone or "
            "changed -- a set difference against a failed read would name the sighted end's whole "
            "CRD population as created or deleted by this roll."
            % json.dumps(blind, sort_keys=True))
    else:
        out["crds"]["gone"] = sorted(set(pr) - set(po))
        out["crds"]["new"] = sorted(set(po) - set(pr))
        changed, relabelled_only = {}, 0
        served_lost, recreated = {}, {}
        for k in sorted(set(pr) & set(po)):
            a, b = pr[k] or {}, po[k] or {}
            row = {}
            sa, sb = set(a.get("servedVersions") or []), set(b.get("servedVersions") or [])
            if sa != sb:
                row["servedVersionsAdded"] = sorted(sb - sa)
                row["servedVersionsRemoved"] = sorted(sa - sb)
                if sa - sb:
                    served_lost[k] = {"removed": sorted(sa - sb),
                                      "stillStored": sorted(set(b.get("storedVersions") or [])
                                                            & (sa - sb))}
            ta, tb = set(a.get("storedVersions") or []), set(b.get("storedVersions") or [])
            if ta != tb:
                row["storedVersions"] = [sorted(ta), sorted(tb)]
            if a.get("creationTimestamp") != b.get("creationTimestamp"):
                row["creationTimestamp"] = [a.get("creationTimestamp"), b.get("creationTimestamp")]
                recreated[k] = [a.get("creationTimestamp"), b.get("creationTimestamp")]
            if (a.get("krateoLabels") or {}) != (b.get("krateoLabels") or {}):
                row["krateoLabels"] = [a.get("krateoLabels") or {}, b.get("krateoLabels") or {}]
            if row:
                changed[k] = row
                if list(row) == ["krateoLabels"]:
                    relabelled_only += 1
        out["crds"]["changed"] = changed
        # THE DENOMINATOR GOES IN THE OUTPUT, as it does for child_synced: "no CRD changed" and
        # "no CRD was examined" are different claims and this is the only place that tells them
        # apart. `relabelledOnly` names the composition-version rewrite population explicitly so
        # its size is read as ownership churn rather than as 46 modified kinds.
        out["crds"]["examined"] = len(set(pr) & set(po))
        out["crds"]["relabelledOnly"] = relabelled_only
        if out["crds"]["new"]:
            out["problems"].append(
                "NEW CRD(S) on %d kind(s): %s -- cluster-scoped, effectively permanent, and they "
                "outlive the release that created them. Usually EXPECTED on a -crds bump and "
                "reported anyway, because this section exists for a roll whose four new CRDs went "
                "unnoticed. The %d CRD(s) merely RELABELLED to a new composition version are NOT "
                "counted here -- see crds.relabelledOnly."
                % (len(out["crds"]["new"]), json.dumps(out["crds"]["new"], sort_keys=True),
                   relabelled_only))
        if out["crds"]["gone"]:
            out["problems"].append(
                "CRD(S) GONE: %s -- deleting a CustomResourceDefinition deletes every custom "
                "resource of that kind, so this is data loss and not churn."
                % json.dumps(out["crds"]["gone"], sort_keys=True))
        if served_lost:
            out["problems"].append(
                "CRD SERVED VERSION(S) REMOVED on %d CRD(s): %s -- the client-visible API surface "
                "shrank. `stillStored` lists removed versions still in status.storedVersions, "
                "where objects were written at a version the server no longer serves."
                % (len(served_lost), json.dumps(served_lost, sort_keys=True)))
        if recreated:
            out["problems"].append(
                "CRD(S) RECREATED inside the window on %d CRD(s): %s -- same name, a different "
                "creationTimestamp, so the object was deleted and recreated and every custom "
                "resource of that kind went with it."
                % (len(recreated), json.dumps(recreated, sort_keys=True)))

    return out


def _ago(seconds):
    """An RFC3339 timestamp `seconds` in the past. Self-test timestamps are RELATIVE so the cases
    exercise the real `stuck_converging` against the real clock rather than a frozen one -- a
    fixed date would silently stop testing the budget as it receded into the past, which is the
    same class of rot as a gate whose fixture outlives the thing it describes."""
    import datetime as _dt
    return (_dt.datetime.now(_dt.timezone.utc)
            - _dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _excl_probe():
    """With an EMPTY exclusion list, prove the mechanism anyway by excluding one key locally.

    The list is empty on purpose, so there is no real entry to test. Rather than skip the case --
    a skipped case prints as nothing and reads as a pass -- this temporarily excludes `Ready`,
    asserts the diff goes quiet on a Ready change, and restores it. If the mechanism ever stops
    working, an author adding a genuine exclusion would otherwise find it silently ignored.
    """
    global DEFINITION_DIFF_EXCLUDED
    keep = DEFINITION_DIFF_EXCLUDED
    try:
        DEFINITION_DIFF_EXCLUDED = frozenset({"Ready"})
        # PROVENANCE ON BOTH ENDS, with a later time on the post. Without it diff() refuses the
        # pair and `changed` is absent -- which this probe would read as "the exclusion worked",
        # since an absent row and an excluded row look identical from here. That is the shape of
        # false pass this probe exists to prevent, so it must not be vulnerable to it itself.
        _pv = lambda t: {"captured_at": t, "tool_sha256": "exclprobe000000", "context": "probe"}
        pre = {"definitions": {"x/y": {"Ready": "a"}}, "compositions": {}, "releases": {},
               "secrets": {}, "provenance": _pv("2026-11-25T10:00:00Z")}
        post = {"definitions": {"x/y": {"Ready": "b"}}, "compositions": {}, "releases": {},
                "secrets": {}, "provenance": _pv("2026-11-25T11:00:00Z")}
        quiet = not (diff(pre, post).get("definitions", {}).get("changed", {}) or {})
        DEFINITION_DIFF_EXCLUDED = frozenset()
        loud = bool(diff(pre, post).get("definitions", {}).get("changed", {}) or {})
        return quiet and loud
    finally:
        DEFINITION_DIFF_EXCLUDED = keep


def _self_test():
    import datetime as _dt_mod

    # THE FIXTURES CARRY PROVENANCE BECAUSE REAL SNAPSHOTS DO. When _diff() began refusing a pair it
    # cannot attribute, all 95 cases here failed -- they modelled snapshots with no capture time and
    # no tool identity, which is exactly the artifact that caused installer#1165's baseline
    # confusion. The fix is the fixtures, not an exemption: a test corpus that cannot reach the new
    # refusal would leave it unexercised, and a gate nothing exercises is a gate nobody can trust.
    _TOOL = "testtool00000000"

    def _prov(when, tool=_TOOL, ctx="test-ctx"):
        return {"captured_at": when, "tool_sha256": tool, "context": ctx}

    def _stamp(snap, when, **kw):
        """Return snap with a provenance block, so a case can build a POST from a dict literal."""
        out = dict(snap)
        out["provenance"] = _prov(when, **kw)
        return out

    _real_diff = diff

    def _diff(pre, post, *a, **kw):
        """_diff() with the fixtures stamped as capture() would stamp them.

        The cases hold POST snapshots as dict literals, which real snapshots never are. This gives
        an unstamped one the provenance capture() would have written -- same tool, a LATER time --
        so the cases exercise the comparison logic they were written for. The refusal itself is
        exercised by the dedicated prov_unit cases below, which call the real _diff() directly, so
        nothing here hides it.
        """
        if isinstance(pre, dict) and "provenance" not in pre:
            pre = _stamp(pre, "2026-11-25T10:00:00Z")
        if isinstance(post, dict) and "provenance" not in post:
            post = _stamp(post, "2026-11-25T11:00:00Z")
        return _real_diff(pre, post, *a, **kw)

    PRE = {
        "provenance": _prov("2026-11-25T10:00:00Z"),
        "releases": {
            "krateo-system/publish-a": {"chart": "builder-publish-1.8.128", "revision": "72", "status": "deployed"},
            "krateo-system/publish-b": {"chart": "builder-publish-1.8.128", "revision": "80", "status": "deployed"},
            "krateo-system/installer": {"chart": "installer-0.3.670", "revision": "579", "status": "deployed"},
        },
        "compositions": {
            "portals/krateo-system/portal": {"apiVersion": "composition.krateo.io/v1-8-128",
                                             "managed": 64, "Ready": "True/Available",
                                             "childrenSynced": [
                                                 {"child": "keycloakclients/krateo-system/a",
                                                  "synced": "True/ReconcileSuccess"},
                                                 {"child": "flexes/krateo-system/w",
                                                  "synced": "<no-synced-condition>"}],
                                             "coverage": {"managedChildrenCount": 64,
                                                          "healthEvaluatedChildren": 64,
                                                          "unreadableChildrenCount": 0},
                                             "Synced": "True/ReconcileSuccess", "uid": "u-portal",
                                             "compositionVersion": "v1-8-128"},
        },
        "definitions": {
            "krateo-system/portal": {"chartVersion": "1.8.129", "Ready": "True/Available",
                                     "readyAt": "2026-11-16T10:00:00Z",
                                     "Synced": "True/ReconcileSuccess", "uid": "d-portal",
                                     "parent": "installer-platform",
                                     "compositionId": "58e2c59a"},
            "krateo-system/authn": {"chartVersion": "0.52.0", "Ready": "True/Available",
                                    "readyAt": "2026-11-16T10:00:00Z",
                                    "Synced": "True/ReconcileSuccess", "uid": "d-authn",
                                    "parent": "installer-platform",
                                    "compositionId": "58e2c59a"},
        },
        "secrets": {"krateo-system/cj": {"present": True, "dataKeys": ["password"],
                                         "resourceVersion": "100", "writes": []}},
    }
    # The fixture's composition must be CONVERGED and carry a readyAt, or every case below
    # inherits a missing field and the new falsifiers would pass for the wrong reason.
    PRE["compositions"]["portals/krateo-system/portal"]["Ready"] = "True/Available"
    PRE["compositions"]["portals/krateo-system/portal"]["readyAt"] = _ago(3600)

    def post(**kw):
        import copy
        p = copy.deepcopy(PRE)
        # A SECOND OBSERVATION HAS A LATER TIME. deepcopy(PRE) inherits PRE's provenance verbatim,
        # which diff() refuses as "one observation used twice" -- correctly, because that is what it
        # would be on a real cluster. Advancing the clock here is what makes the fixture a POST
        # rather than a relabelled PRE, and it is the one line that was missing from every snapshot
        # taken before 2026-11-25.
        p["provenance"] = _prov("2026-11-25T11:00:00Z")
        for k, v in kw.items():
            if k == "rev_a": p["releases"]["krateo-system/publish-a"]["revision"] = v
            if k == "rev_b": p["releases"]["krateo-system/publish-b"]["revision"] = v
            if k == "drop_a": del p["releases"]["krateo-system/publish-a"]
            # the three --secret asymmetry knobs. drop_secret = that ref was never watched in the
            # POST capture (key absent); extra_secret = watched only in the post; secret_gone =
            # watched on BOTH sides and genuinely deleted, which must still report DISAPPEARED.
            # observedGeneration knobs. cd_* act on the definition row, comp_* on the composition.
            if k == "cd_gen": p["definitions"]["krateo-system/portal"]["generation"] = v
            if k == "cd_og": p["definitions"]["krateo-system/portal"]["observedGeneration"] = v
            if k == "comp_gen": p["compositions"]["portals/krateo-system/portal"]["generation"] = v
            if k == "comp_og": p["compositions"]["portals/krateo-system/portal"]["observedGeneration"] = v
            if k == "comp_ready": p["compositions"]["portals/krateo-system/portal"]["Ready"] = v
            if k == "drop_secret": del p["secrets"]["krateo-system/cj"]
            if k == "extra_secret": p["secrets"]["krateo-system/other"] = {
                "present": True, "dataKeys": ["k"], "resourceVersion": "9", "writes": []}
            if k == "secret_gone": p["secrets"]["krateo-system/cj"] = {"present": False}
            if k == "uid": p["compositions"]["portals/krateo-system/portal"]["uid"] = v
            if k == "av": p["compositions"]["portals/krateo-system/portal"]["apiVersion"] = v
            if k == "cv": p["compositions"]["portals/krateo-system/portal"]["compositionVersion"] = v
            if k == "managed": p["compositions"]["portals/krateo-system/portal"]["managed"] = v
            if k == "cov": p["compositions"]["portals/krateo-system/portal"]["coverage"] = v
            if k == "kids": p["compositions"]["portals/krateo-system/portal"]["childrenSynced"] = v
            if k == "cd_ready": p["definitions"]["krateo-system/portal"]["Ready"] = v
            if k == "cd_readyat": p["definitions"]["krateo-system/portal"]["readyAt"] = v
            if k == "cd_chart": p["definitions"]["krateo-system/portal"]["chartVersion"] = v
            if k == "cd_drop": del p["definitions"]["krateo-system/portal"]
            if k == "comp_readyat":
                p["compositions"]["portals/krateo-system/portal"]["readyAt"] = v
            if k == "comp_createdat":
                p["compositions"]["portals/krateo-system/portal"]["createdAt"] = v
            if k == "secret_rv": p["secrets"]["krateo-system/cj"]["resourceVersion"] = v
            if k == "secret_keys": p["secrets"]["krateo-system/cj"]["dataKeys"] = v
        return p

    cases = [
        # SPLIT 2026-11-25. This case used to pass PRE as its own POST and assert "no problems",
        # which conflated two different properties: that the comparison logic is quiet on equal
        # CONTENT, and that a snapshot diffed against ITSELF is acceptable. The second is false and
        # is exactly the degenerate case that let three copies of one capture pass for three
        # observations -- an empty diff from one observation used twice is indistinguishable from an
        # empty diff from a cluster that did not move. `post()` now advances the capture time, so
        # this case tests ONLY the first property: a real second observation of an unchanged cluster
        # reports nothing. The second property is tested as a REFUSAL in prov_unit below.
        ("a SECOND observation of an unchanged cluster -> no problems", post(), None, None, 0),
        # CHILD-SYNCED CASES, 2026-11-17. The gap: demo's KeycloakServiceAccountRoleMapping sat
        # at Synced=False/ReconcileError under a parent reading Ready=True/AvailablePartialCoverage,
        # because the rollup EXCLUDES a child it never health-evaluated. Validated end-to-end
        # against that live object before these were written.
        ("a managed child at Synced=False/ReconcileError IS a problem, whatever the parent reads",
         post(kids=[{"child": "keycloakserviceaccountrolemappings/krateo-system/r",
                     "synced": "False/ReconcileError"}]), None, None, 1),
        ("a child at Synced=True/ReconcileSuccess is NOT a problem",
         post(kids=[{"child": "keycloakclients/krateo-system/a",
                     "synced": "True/ReconcileSuccess"}]), None, None, 0),
        # THE LOAD-BEARING DISTINCTION. A kind with no `Synced` condition and a child that could
        # not be READ are both "not True", and treating them alike made the first run against demo
        # report 768 of 953 children as unknown -- 80% blind -- when every kind that actually
        # carries the condition had resolved. Without BOTH cases, one bucket could silently absorb
        # the other.
        ("a child of a kind with NO `Synced` condition is NOT a problem -- portal widgets are "
         "rendered objects and never carry one",
         post(kids=[{"child": "flexes/krateo-system/w", "synced": "<no-synced-condition>"}]),
         None, None, 0),
        ("a child the capture could NOT RESOLVE is a problem -- not because the child is broken "
         "but because the result is INCOMPLETE and must not read as a clean pass",
         post(kids=[{"child": "keycloakclients/krateo-system/a", "synced": None}]),
         None, None, 1),
        # COVERAGE CASES, 2026-11-17. `coverage` is deliberately NOT in the compared field list
        # above, so these exercise the coverage checks and nothing else -- a case that passed
        # because the dict differed would prove nothing about the checks.
        #
        # The checks are ABSOLUTE, not deltas: unreadable>0 is a finding whatever the pre-state
        # said. A delta would attribute the condition to the window, and children legitimately
        # come and go across a roll.
        ("coverage: 3 of 64 children UNREADABLE while Ready reads True/Available -> problem, "
         "because the rollup is fail-open and this is the state it hides",
         post(cov={"managedChildrenCount": 64, "healthEvaluatedChildren": 61,
                   "unreadableChildrenCount": 3}), None, None, 1),
        ("coverage: 5 of 64 never health-evaluated -> NO problem; reported, not a finding, "
         "because a kind with no readiness model is a permanent state",
         post(cov={"managedChildrenCount": 64, "healthEvaluatedChildren": 59,
                   "unreadableChildrenCount": 0}), None, None, 0),
        ("coverage: full (64 = 64 + 0) -> no problem",
         post(cov={"managedChildrenCount": 64, "healthEvaluatedChildren": 64,
                   "unreadableChildrenCount": 0}), None, None, 0),
        # unread is 0 DELIBERATELY. My first version of this case used unreadable=5, which
        # reported via the unreadable path instead -- so deleting the invariant branch entirely
        # left the case passing. Measured, not reasoned: mutation testing caught it.
        ("coverage: invariant NEGATIVE (5 - 8 - 0) with NO unreadable children -> problem ABOUT "
         "THIS SCRIPT or about core-provider's contract, not about the cluster",
         post(cov={"managedChildrenCount": 5, "healthEvaluatedChildren": 8,
                   "unreadableChildrenCount": 0}), None, None, 1),
        ("coverage: all three fields ABSENT (the rollup never ran) -> NO problem",
         post(cov={}), None, None, 0),
        # THE CASE THAT DISCRIMINATES. The all-absent case above passes identically whether
        # absence is preserved or defaulted to 0 (0-0-0 is a clean full-coverage read), so on its
        # own it proves nothing. Here unreadable=3 is present while managedChildrenCount is NOT:
        # preserving absence skips the object, while defaulting to 0 computes 0-0-3 = -3 and
        # reports a FALSE broken invariant. This is the case that fails if _coverage() ever grows
        # a `or 0`.
        ("CONTROL: unreadableChildrenCount present but managedChildrenCount ABSENT -> NO "
         "problem. Defaulting absence to 0 would compute 0-0-3 and report a FALSE broken "
         "invariant, so this case is what makes ABSENT-IS-NOT-ZERO testable",
         post(cov={"healthEvaluatedChildren": 0, "unreadableChildrenCount": 3}),
         None, None, 0),
        ("both releases +1, expect 1 -> PASS", post(rev_a="73", rev_b="81"), 1, "publish-", 0),
        ("one release +2, expect 1 -> REFUSED", post(rev_a="74", rev_b="81"), 1, "publish-", 1),
        ("one release unmoved, expect 1 -> REFUSED", post(rev_a="72", rev_b="81"), 1, "publish-", 1),
        ("FALSIFIER: the installer release is EXCLUDED by the matching filter, so its own "
         "revision not moving by 1 is not a finding",
         post(rev_a="73", rev_b="81"), 1, "publish-", 0),
        ("a release DISAPPEARING is always a problem, with no expectation set",
         post(drop_a=True), None, None, 1),
        ("a composition's uid changing = RECREATED, not updated in place",
         post(uid="u-NEW"), None, None, 1),
        ("FALSIFIER: an apiVersion move with the SAME uid is an in-place update, not a problem",
         post(av="composition.krateo.io/v1-8-129"), None, None, 0),
        # THE THREE-WAY DISTINCTION, added 2026-11-21 with compositionVersion. apiVersion in a
        # response is whatever SERVED version the client negotiated; the arrival field is the
        # krateo.io/composition-version label. Storing only apiVersion cannot tell a real GVK
        # arrival from a read artifact, and on 0.3.697 I read apiVersion by hand and reported that
        # 17 compositions had not arrived when they had. None of these three is a "problem" -- the
        # point is that the diff now REPORTS them distinguishably instead of collapsing them.
        ("apiVersion moved AND the label moved: a real GVK arrival",
         post(av="composition.krateo.io/v1-8-154", cv="v1-8-154"), None, None, 0),
        ("apiVersion moved but the LABEL did NOT: a read artifact, not an arrival",
         post(av="composition.krateo.io/v1-8-154"), None, None, 0),
        ("FALSIFIER: the label moving with apiVersion UNCHANGED is also reported, so the field is "
         "compared and not merely captured",
         post(cv="v1-8-154"), None, None, 0),
        ("FALSIFIER: managed count changing is REPORTED but is not by itself a problem",
         post(managed=65), None, None, 0),
        ("a Secret's resourceVersion moving is reported as WRITTEN, not as a problem",
         post(secret_rv="200"), None, None, 0),
        ("a Secret's KEY SET changing IS a problem", post(secret_keys=["password", "token"]), None, None, 1),
        # --- observedGeneration lag. The FOUR cases that matter are the three misfire guards and
        # the real one; without the guards this check would fire on every roll.
        ("observedGeneration BEHIND generation on a definition IS a problem",
         post(cd_gen=7, cd_og=6), None, None, 1, "observedGeneration BEHIND generation"),
        ("GUARD 1: observedGeneration ABSENT is NOT reported -- 057 runs core-provider 2.13.129 "
         "where the field does not exist on a CompositionDefinition, and absent means UNKNOWN",
         post(cd_gen=7), None, None, 0),
        # want=1 because changing Ready also trips the CD-not-Available check; the SIXTH field
        # asserts the observedGeneration problem specifically did NOT fire.
        ("GUARD 2: a lag whose Ready reason is ReconcilePaused does not raise an "
         "observedGeneration problem -- a paused object legitimately stays behind",
         post(cd_gen=7, cd_og=6, cd_ready="True/ReconcilePaused"), None, None, 1,
         "!observedGeneration BEHIND generation"),
        ("GUARD 3: observedGeneration AHEAD of or EQUAL to generation is NOT reported",
         post(cd_gen=7, cd_og=7), None, None, 0),
        ("FALSIFIER: a lag on a COMPOSITION is reported too, so the check is not definition-only",
         post(comp_gen=4, comp_og=3), None, None, 1, "observedGeneration BEHIND generation"),
        # --- observed-and-refused arm (og == gen AND Ready=False). Positive, negative, and the
        # category separation. Every negative asserts the ARM'S text absent, not a total count, because
        # a Ready change also trips unrelated checks.
        ("REFUSED: og == gen with Ready=False/<failed reason> on a composition IS reported",
         post(comp_gen=4, comp_og=4, comp_ready="False/Unavailable"), None, None, 1,
         "observedGeneration == generation AND Ready=False"),
        ("REFUSED: og == gen with Ready=False on a DEFINITION is reported too",
         post(cd_gen=7, cd_og=7, cd_ready="False/SchemaDefaultContradiction"), None, None, 1,
         "observedGeneration == generation AND Ready=False"),
        ("REFUSED unclassified reason is loud here too",
         post(comp_gen=4, comp_og=4, comp_ready="False/SomeBrandNewRefusal"), None, None, 1,
         "observedGeneration == generation AND Ready=False"),
        ("MUST NOT FIRE: og == gen with Ready=True stays silent",
         post(comp_gen=4, comp_og=4), None, None, 0, "!AND Ready=False"),
        ("MUST NOT FIRE: og == gen, Ready=False/Creating (normal mid-roll): the arm stays silent (STUCK CONVERGING owns it, want=1)",
         post(comp_gen=4, comp_og=4, comp_ready="False/Creating"), None, None, 1, "!AND Ready=False"),
        ("MUST NOT FIRE: og == gen, Ready=False/ReconcilePaused stays silent",
         post(comp_gen=4, comp_og=4, comp_ready="False/ReconcilePaused"), None, None, 1,
         "!AND Ready=False"),
        ("MUST NOT FIRE: og ABSENT with Ready=False is unknown, not a refusal",
         post(comp_gen=4, comp_og=None, comp_ready="False/Unavailable"), None, None, 1,
         "!AND Ready=False"),
        ("MUST NOT FIRE: og AHEAD of gen with Ready=False is not 'equal' and is not reported here",
         post(comp_gen=4, comp_og=5, comp_ready="False/Unavailable"), None, None, 1,
         "!AND Ready=False"),
        ("CATEGORY: og < gen with Ready=False is the LAG category and NOT the refusal one",
         post(comp_gen=4, comp_og=3, comp_ready="False/Unavailable"), None, None, 1,
         "!AND Ready=False"),
        ("CATEGORY: og < gen with Ready=False is still reported as observedGeneration BEHIND",
         post(comp_gen=4, comp_og=3, comp_ready="False/Unavailable"), None, None, 1,
         "observedGeneration BEHIND generation"),
        # --- asymmetric --secret sets. Both directions used to INVENT a problem: an unwatched
        # Secret read as deleted one way and as a key-set change the other. The watched set is
        # the key set, because capture() writes an entry for every --secret including an absent
        # one as {"present": False}.
        # BOTH of these name the expected TEXT, not just a count, and the first one is why.
        # Written with `want=1` alone it PASSED with the fix disabled: the old code reported
        # "SECRET DISAPPEARED" for the unwatched ref, which is also exactly one problem. A case
        # that cannot fail is not a test, and only running the falsifier revealed it.
        ("a Secret watched only in PRE is REFUSED, not reported as DISAPPEARED",
         post(drop_secret=True), None, None, 1, "REFUSING THE SECRET DIFF"),
        ("a Secret watched only in POST is REFUSED, not reported as a KEY SET change",
         post(extra_secret=True), None, None, 1, "REFUSING THE SECRET DIFF"),
        ("FALSIFIER: the refusal names the ASYMMETRY and NOT a disappearance, so the two causes "
         "stay distinguishable in the output an operator reads",
         post(drop_secret=True), None, None, 1, "REFUSING THE SECRET DIFF"),
        ("FALSIFIER: a genuinely DELETED Secret -- watched on BOTH sides, present on one -- is "
         "still reported as DISAPPEARED, so the refusal did not swallow the real finding",
         post(secret_gone=True), None, None, 1, "SECRET DISAPPEARED"),
        # CompositionDefinitions. The first case is the one that protects a roll verification:
        # a CD left at False/Unavailable is what krateoEval maps to FAILED and the umbrella
        # inherits, so it must be REPORTED rather than passed over.
        ("a composition left at False/Unavailable IS a problem -- the post-#498 crash-loop signal",
         post(comp_ready="False/Unavailable"), None, None, 1),
        # core-provider 2.13.162 reclassified CreateOutcomeUnknown failed -> converging. It used to
        # be reported AT ONCE ("COMPOSITIONS FAILED"); now it is the converging budget's to report.
        ("a composition at False/CreateOutcomeUnknown is CONVERGING (2.13.162): the default fixture's "
         "old readyAt is reported as STUCK CONVERGING, and NOT as COMPOSITIONS FAILED (which is what "
         "it was while the reason was in FAILED_REASONS)",
         post(comp_ready="False/CreateOutcomeUnknown"), None, None, 1, "STUCK CONVERGING"),
        ("a composition at False/CreateOutcomeUnknown is NOT in COMPOSITIONS FAILED (2.13.162)",
         post(comp_ready="False/CreateOutcomeUnknown"), None, None, 1, "!COMPOSITIONS FAILED"),
        ("a composition at False/CreateOutcomeUnknown INSIDE the budget is QUIET",
         post(comp_ready="False/CreateOutcomeUnknown", comp_readyat=_ago(60)), None, None, 0),
        ("MUST STILL FIRE: False/CreateOutcomeUnknown PAST the budget (stuck_converging owns it now)",
         post(comp_ready="False/CreateOutcomeUnknown", comp_readyat=_ago(7200)), None, None, 1),
        ("COVERAGE HOLE, ASSERTED SO IT CANNOT BE FORGOTTEN: False/CreateOutcomeUnknown with an "
         "UNPARSEABLE readyAt is reported NOWHERE (_age_seconds is None); it was loud before 2.13.162",
         post(comp_ready="False/CreateOutcomeUnknown", comp_readyat="not-a-timestamp"), None, None, 0),
        ("False/CreateOutcomeUnresolved (the 15-minute escalation) is FAILED and loud at once",
         post(comp_ready="False/CreateOutcomeUnresolved"), None, None, 1),
        ("FALSIFIER: AvailablePartialCoverage is CONVERGED, not failed -- 15 of 86 on 057 read "
         "this, and firing on them would train the reader to ignore the check",
         post(comp_ready="True/AvailablePartialCoverage"), None, None, 0),
        ("FALSIFIER: ReconcilePaused is CONVERGED too -- healthy-but-paused is not failed",
         post(comp_ready="True/ReconcilePaused"), None, None, 0),
        # --- paused-with-a-pending-edit (core-provider#836). Unknown/<paused> is deliberate.
        ("MUST NOT FIRE: Unknown/ReconcilePaused past the budget -- paused WITH a spec change pending",
         post(comp_ready="Unknown/ReconcilePaused", comp_readyat=_ago(7200)), None, None, 0),
        ("MUST NOT FIRE: Unknown/ReconcileGracefullyPaused past the budget",
         post(comp_ready="Unknown/ReconcileGracefullyPaused", comp_readyat=_ago(7200)), None, None, 0),
        # want=1: TerminalByDesign has no shipped writer, so the SEPARATE unclassified-reason
        # bucket (COMP_*_REASONS, gated against hack/ready-reasons.yaml) still names it. That is
        # outside this change; the sixth field asserts STUCK CONVERGING specifically is silent.
        ("MUST NOT FIRE: False/TerminalByDesign past the budget -- STUCK CONVERGING stays silent",
         post(comp_ready="False/TerminalByDesign", comp_readyat=_ago(7200)), None, None, 1,
         "!STUCK CONVERGING"),
        ("MUST NOT FIRE: Unknown/ZeroEvidence past the budget (owned by never_evaluated, not a problem)",
         post(comp_ready="Unknown/ZeroEvidence", comp_readyat=_ago(7200),
              comp_createdat=_ago(7206),
              cov={"managedChildrenCount": 1, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 0}), None, None, 0),
        ("MUST STILL FIRE: False/Unavailable past the budget",
         post(comp_ready="False/Unavailable", comp_readyat=_ago(7200)), None, None, 1),
        ("MUST STILL FIRE: Unknown/NotObserved past the budget -- a persistent one is a real bug",
         post(comp_ready="Unknown/NotObserved", comp_readyat=_ago(7200)), None, None, 1),
        ("MUST STILL FIRE: an unrecognised reason, False/SomeBrandNewThing, past the budget",
         post(comp_ready="False/SomeBrandNewThing", comp_readyat=_ago(7200)), None, None, 1),
        ("a composition converging for 2h IS a problem -- the demo OOM case",
         post(comp_ready="False/Creating", comp_readyat=_ago(7200)), None, None, 1),
        # THE FIXTURE CARRIED FULL COVERAGE while describing a never-evaluated composition, so
        # once the scalars took precedence it failed. The fixture was incoherent, not the code:
        # a composition the rollup never assessed reads evaluated == 0, not 64 of 64.
        ("a composition converging 2h but born 2h ago is NEVER EVALUATED, not a problem -- the "
         "internal-ca-bundle case, installer#1017",
         post(comp_ready="Unknown/ZeroEvidence", comp_readyat=_ago(7200),
              comp_createdat=_ago(7206),
              cov={"managedChildrenCount": 1, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 0}), None, None, 0),
        # THE TWO CASES THAT PROVE THE PRECEDENCE, one per direction. Without them the fallback
        # order is untested and either signal could silently become the only one consulted.
        ("PRECEDENCE: timestamps say STALLED (born 2h before Ready moved) but the scalars say the "
         "rollup assessed NOTHING -> NEVER EVALUATED, not a problem. This is selfservice-status "
         "on demo: 111 s outside a 60 s window, reported as a 226-hour stall that never happened",
         post(comp_ready="Unknown/ZeroEvidence", comp_readyat=_ago(7200),
              comp_createdat=_ago(14400),
              cov={"managedChildrenCount": 1, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 0}), None, None, 0),
        ("PRECEDENCE, the other way: timestamps say NEVER EVALUATED (born with Ready) but the "
         "scalars say children WERE evaluated -> a problem. Evidence beats the heuristic in both "
         "directions, and per core-provider evaluated>0 can be all-ABSENT children, since absent "
         "is a subset of converging -- which is a real stall, not an unevaluable composition",
         post(comp_ready="False/Creating", comp_readyat=_ago(7200),
              comp_createdat=_ago(7206),
              cov={"managedChildrenCount": 64, "healthEvaluatedChildren": 64, "unreadableChildrenCount": 0}), None, None, 1),
        ("the SAME age, but born long before Ready moved, IS a problem -- it converged once and "
         "regressed",
         post(comp_ready="False/Creating", comp_readyat=_ago(7200),
              comp_createdat=_ago(600000)), None, None, 1),
        ("FALSIFIER: no createdAt -> classed STALLED, the conservative side, so a pre-#1017 "
         "snapshot still reports real stalls",
         post(comp_ready="False/Creating", comp_readyat=_ago(7200)), None, None, 1),
        ("FALSIFIER: never-evaluated but WITHIN the budget is in neither list",
         post(comp_ready="Unknown/ZeroEvidence", comp_readyat=_ago(60),
              comp_createdat=_ago(66)), None, None, 0),
        ("FALSIFIER: converging for 60s is a NORMAL bump and must NOT trip",
         post(comp_ready="False/Creating", comp_readyat=_ago(60)), None, None, 0),
        ("FALSIFIER: an OLD readyAt while CONVERGED is not a problem -- age alone proves nothing",
         post(comp_ready="True/Available", comp_readyat=_ago(4000000)), None, None, 0),
        ("FALSIFIER: converging with NO readyAt is NOT reported -- a gap in the capture must not "
         "become a false finding about the cluster",
         post(comp_ready="False/Creating", comp_readyat=None), None, None, 0),
        ("a CD left at False/Unavailable IS a problem",
         post(cd_ready="False/Unavailable"), None, None, 1),
        # The four cases below are a SET. Creating alone no longer decides anything: from
        # core-provider 2.13.108 `Available` requires a completed rollout, so Creating is the
        # normal state of a CD whose controller is rolling. What decides is the reason's verdict
        # and, for converging, how long it has been there.
        ("a CD at False/Creating PAST the budget is a problem -- the fixture's readyAt is a day\n          old, so this is the time bound catching it, not Creating by itself",
         post(cd_ready="False/Creating"), None, None, 1),
        ("a CD at False/Creating WITHIN the budget is NOT a problem -- without this case the one\n          above would pass equally if Creating were still reported outright, which is the noise\n          this change exists to remove",
         post(cd_ready="False/Creating", cd_readyat=_ago(60)), None, None, 0),
        ("a CD at False/ValuesSchemaMissing is a problem IMMEDIATELY, with no budget -- it is\n          classified `failed`, and waiting cannot clear a chart that ships no root schema",
         post(cd_ready="False/ValuesSchemaMissing", cd_readyat=_ago(5)), None, None, 1),
        ("a CD at an UNCLASSIFIED reason is a problem even when fresh -- an unknown reason is\n          where drift from core-provider's table shows up, so it must not be read as benign",
         post(cd_ready="False/SomeReasonNobodyClassified", cd_readyat=_ago(5)), None, None, 1),
        ("a CD DISAPPEARING is always a problem", post(cd_drop=True), None, None, 1),
        ("FALSIFIER: a CD chartVersion moving is REPORTED but is not by itself a problem --\n          that is exactly what a pin bump is supposed to do",
         post(cd_chart="1.8.130"), None, None, 0),
        ("FALSIFIER: readyAt moving while Ready stays True/Available is a re-transition, not a\n          failure -- it is the field that BOUNDS the bump window, so it must not raise on its own",
         post(cd_readyat="2026-11-16T21:00:00Z"), None, None, 0),
        ("FALSIFIER: identical definitions raise nothing, so the check above is not raising\n          unconditionally",
         post(), None, None, 0),
    ]
    # _coverage() IS NOT REACHED BY THE CASES ABOVE. It runs only inside capture(), against live
    # status; the fixtures set `coverage` directly. I discovered that by mutating _coverage() to
    # default absence to 0 and watching all 38 cases still pass -- the mutation could not reach
    # them. So the layer where an `or 0` would actually be written needs its own assertion.
    cov_unit = [
        ("absent stays None, never 0",
         {"unreadableChildrenCount": 3},
         {"managedChildrenCount": None, "healthEvaluatedChildren": None,
          "unreadableChildrenCount": 3}),
        ("a REAL zero is preserved as 0, not confused with absence",
         {"managedChildrenCount": 7, "healthEvaluatedChildren": 7, "unreadableChildrenCount": 0},
         {"managedChildrenCount": 7, "healthEvaluatedChildren": 7, "unreadableChildrenCount": 0}),
        ("an empty status yields all three as None",
         {},
         {"managedChildrenCount": None, "healthEvaluatedChildren": None,
          "unreadableChildrenCount": None}),
    ]
    # never_evaluated_by_coverage() NEEDS ITS OWN ASSERTIONS. Mutation testing showed the case
    # list cannot reach its `unread == 0` guard: dropping that guard left all 43 cases passing,
    # because a composition with unreadable children raises the CHILDREN UNREADABLE problem
    # independently, and the runner judges only problems>0 vs ==0. So the misclassification was
    # invisible at that level. These assert the predicate directly.
    ne_unit = [
        ("managed>0, evaluated 0, unreadable 0 -> True (the rollup assessed nothing)",
         {"managedChildrenCount": 1, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 0},
         True),
        ("evaluated 0 but unreadable 5 -> FALSE. core-provider: that is ChildrenForbidden, an "
         "actionable RBAC defect, NOT an unevaluable composition. THE GUARD.",
         {"managedChildrenCount": 5, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 5},
         False),
        ("evaluated 64 of 64 -> False",
         {"managedChildrenCount": 64, "healthEvaluatedChildren": 64, "unreadableChildrenCount": 0},
         False),
        ("evaluated>0 may be ALL-ABSENT children (absent is a subset of converging) -> still "
         "False: genuinely converging, not unevaluable",
         {"managedChildrenCount": 3, "healthEvaluatedChildren": 3, "unreadableChildrenCount": 0},
         False),
        ("managed 0 -> None, not True. InventoryNotRecorded carries no coverage evidence either "
         "way, and calling it never-evaluated would state a fact from the absence of one.",
         {"managedChildrenCount": 0, "healthEvaluatedChildren": 0, "unreadableChildrenCount": 0},
         None),
        ("a missing scalar -> None (absent is not zero, same rule as _coverage)",
         {"managedChildrenCount": 5, "healthEvaluatedChildren": 0},
         None),
    ]
    bad_ne = 0
    # THE CARRY-FORWARD NEEDS DIRECT ASSERTIONS, for the reason the ne_unit block above records:
    # the case runner judges only problems>0 vs ==0, so a composition can be misclassified
    # invisibly. Each case below is a separate claim about stuck_converging(prior=...), and each was
    # mutation-tested by reverting the carry-forward -- case 1 FAILS without it, which is the point.
    _T0 = "2026-11-08T10:00:00Z"   # nine days before the frozen clock: a real stall
    _T1 = "2026-11-17T23:14:51Z"   # the dip: readyAt reset to the roll moment
    _NOW = _dt_mod.datetime(2026, 11, 17, 23, 24, 51, tzinfo=_dt_mod.timezone.utc)

    def _snap(ready, at):
        return {"compositions": {"krateo-system/x": {"Ready": ready, "readyAt": at,
                                                     "coverage": {"managedChildrenCount": 4,
                                                                  "healthEvaluatedChildren": 4,
                                                                  "unreadableChildrenCount": 0}}}}
    cf_unit = [
        ("Ready value UNCHANGED and readyAt reset by a dip -> the NINE-DAY age survives",
         _snap("False/Creating", _T1), _snap("False/Creating", _T0)["compositions"], True),
        ("Ready value CHANGED -> prior is ignored, the new age stands (600 s, under the 900 s budget)",
         _snap("False/Creating", _T1), _snap("False/Unavailable", _T0)["compositions"], False),
        ("prior readyAt is NEWER -> the EARLIER post value is kept; never shortens an age",
         _snap("False/Creating", _T0), _snap("False/Creating", _T1)["compositions"], True),
        ("key absent from prior -> post value used, so a NEW composition is not aged falsely",
         _snap("False/Creating", _T1), {"krateo-system/other": {"Ready": "False/Creating",
                                                                "readyAt": _T0}}, False),
        ("prior=None -> the single-snapshot behaviour is unchanged (regression guard)",
         _snap("False/Creating", _T1), None, False),
    ]
    # cv_unit, 2026-11-22. THE `cases` LIST ABOVE CANNOT TEST FIELD COMPARISON AT ALL. Its runner
    # asserts only `(len(problems) > 0) == (want > 0)`, so every case expecting 0 problems passes
    # whether or not a field is compared -- including the three added with compositionVersion and
    # the one of them labelled FALSIFIER, which claimed the field was "compared and not merely
    # captured" while asserting nothing of the kind. Measured: deleting "compositionVersion" from
    # the compared tuple left all 61 cases GREEN. These assert on the `changed` ROW, which is the
    # observable the field actually moves, and the last one is the real falsifier.
    _CVK = "portals/krateo-system/portal"
    _CVA = "composition.krateo.io/v1-8-128"
    _CVB = "composition.krateo.io/v1-8-154"
    cv_unit = [
        ("the LABEL moving alone puts compositionVersion in the changed row",
         post(cv="v1-8-154"), {"compositionVersion": ["v1-8-128", "v1-8-154"]}),
        ("apiVersion moving alone puts ONLY apiVersion there -- a read artifact stays "
         "distinguishable from an arrival",
         post(av=_CVB), {"apiVersion": [_CVA, _CVB]}),
        ("both moving puts BOTH there, which is a real GVK arrival",
         post(av=_CVB, cv="v1-8-154"),
         {"apiVersion": [_CVA, _CVB], "compositionVersion": ["v1-8-128", "v1-8-154"]}),
        ("FALSIFIER: with nothing moved there is NO row, so the three above are not rows the "
         "diff emits unconditionally",
         post(), None),
    ]
    # cdr_unit, 2026-11-22. THE CONSTANT ALONE IS NOT GUARDED BY ANYTHING ABOVE. Adding
    # "CreateRefusedPersistently" to CD_FAILED_REASONS changes how a CD's condition is CLASSIFIED,
    # and no case in `cases`, cov_unit, ne_unit, cf_unit or cv_unit reads that classification --
    # so deleting the reason again would leave all 65 of them green while a real failure silently
    # became "unclassified". Same shape as the compositionVersion mistake cv_unit exists for.
    #
    # These assert the OBSERVABLE: which bucket the reason lands in, via the problem text. A reason
    # in CD_FAILED_REASONS produces "COMPOSITIONDEFINITIONS FAILED"; an unknown one produces the
    # unclassified bucket instead. The last case is the falsifier -- an invented reason MUST NOT be
    # classified as failed, or the check would pass for any string at all.
    def _cd_snap(reason, deleting=None, ready_at="2026-11-22T10:00:00Z"):
        row = {"Ready": "False/%s" % reason, "readyAt": ready_at}
        if ready_at is None:
            del row["readyAt"]  # ABSENT, as a capture without the field would be
        # ABSENT, not None, when the definition is not being deleted: that is what a real capture
        # of a live definition carries, so the fixture must not hand the classifier a key the
        # cluster would not.
        if deleting:
            row["deletionTimestamp"] = deleting
        return {"compositions": {}, "definitions": {"krateo-system/x": row},
                "releases": {}, "secrets": {}}

    # THE EXCLUDED CASE IS ASSERTED ON THE OUTPUT ROW, NOT ON SILENCE. "no problem was raised" is
    # satisfied by a classifier that dropped the definition on the floor, by one that never looked,
    # and by the exclusion working -- three outcomes behind one reading. So the teardown verdict
    # requires the row to NAME the definition in definitions.failedExpectedWhileDeleting AND the
    # problem list to be empty, and `failed` is tested FIRST so a definition reported both ways
    # can never read as excluded.
    def _cd_problem_kind(reason, deleting=None, ready_at="2026-11-22T10:00:00Z"):
        d = _diff(_cd_snap(reason, deleting, ready_at), _cd_snap(reason, deleting, ready_at))
        probs = " ".join(d.get("problems", []))
        excl = (d.get("definitions") or {}).get("failedExpectedWhileDeleting") or {}
        if "COMPOSITIONDEFINITIONS FAILED" in probs:
            return "failed"
        if "COMPOSITIONDEFINITIONS CONVERGING PAST" in probs:
            return "converging-late"
        if not probs and "krateo-system/x" not in excl:
            return "quiet"
        if "krateo-system/x" in excl and not probs:
            return "teardown-excluded"
        if "COMPOSITIONDEFINITIONS" in probs and "classif" in probs.lower():
            return "unclassified"
        return "other:%s" % (probs[:40] or "<none>")

    cdr_unit = [
        ("CreateRefusedPersistently is classified FAILED (oasgen >= 0.85.0; 26 at 0.88.0 vs 0 at 0.84.0)",
         "CreateRefusedPersistently", "failed"),
        ("CONTROL: a pre-existing reason is still classified failed",
         "CreateWithheldByPolicy", "failed"),
        ("FALSIFIER: an INVENTED reason must NOT be classified failed",
         "NotARealReasonAtAll", "unclassified"),
        # core-provider#785. The two arms of the exclusion, plus the arm that keeps it from
        # degenerating into a deletionTimestamp-only excuse.
        ("core-provider#785: TeardownAwaitingDecision WITH a deletionTimestamp is EXCLUDED and\n"
         "          named in definitions.failedExpectedWhileDeleting -- the expected terminal\n"
         "          state of a teardown, not a roll regression",
         ("TeardownAwaitingDecision", "2026-12-02T09:00:00Z"), "teardown-excluded"),
        ("THE OTHER DIRECTION: the SAME reason with NO deletionTimestamp is STILL REPORTED as\n"
         "          FAILED -- core-provider only writes it while deleting, so this combination\n"
         "          should be impossible, which is exactly why it must stay loud",
         ("TeardownAwaitingDecision", None), "failed"),
        ("FALSIFIER: a deletionTimestamp does NOT excuse a DIFFERENT failed reason -- Unavailable\n"
         "          while deleting stays FAILED, so the exclusion is keyed on the reason too and\n"
         "          not on deletion alone",
         ("Unavailable", "2026-12-02T09:00:00Z"), "failed"),
        # core-provider#849. NotObserved is converging for a DEFINITION (CD_CONVERGING_REASONS), so
        # it is bounded by CONVERGING_BUDGET_S via cd_stuck_converging(), not reported at once.
        ("core-provider#849: a definition at NotObserved PAST the budget is reported as\n"
         "          CONVERGING PAST (it was UNCLASSIFIED before NotObserved joined\n"
         "          CD_CONVERGING_REASONS)",
         ("NotObserved", None, "2026-11-22T10:00:00Z"), "converging-late"),
        ("THE OTHER DIRECTION: a definition at NotObserved INSIDE the budget is QUIET",
         ("NotObserved", None, "NOW"), "quiet"),
        ("FALSIFIER: a definition at NotObserved with NO readyAt is in neither list (a gap in\n"
         "          the capture is not a finding)",
         ("NotObserved", None, None), "quiet"),
        ("CONTROL: Creating past the budget is still CONVERGING PAST",
         ("Creating", None, "2026-11-22T10:00:00Z"), "converging-late"),
    ]
    bad_cdr = 0
    for label, reason, want in cdr_unit:
        reason, deleting, *_ra = reason if isinstance(reason, tuple) else (reason, None)
        _ra = _ra[0] if _ra else "2026-11-22T10:00:00Z"
        if _ra == "NOW":
            import datetime as _dtn
            _ra = _dtn.datetime.now(_dtn.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        got = _cd_problem_kind(reason, deleting, _ra)
        ok = got == want
        bad_cdr += 0 if ok else 1
        print("  %-4s cd-reason: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%r got=%r" % (want, got))

    # prov_unit, 2026-11-25. THE REFUSAL HAS TO BE TESTED AGAINST THE REAL diff(), NOT _diff():
    # _diff stamps an unstamped fixture, which is right for the comparison cases and would hide
    # every case here. These call diff() directly.
    #
    # WHY THIS EXISTS AT ALL. Three snapshot files in one scratchpad were byte-identical, and the
    # cluster they described had not changed in the window they spanned -- 0 helm releases updated,
    # 0 objects created. So a working capture and a `cp` produce the same bytes, and neither the
    # filename nor the mtime distinguishes them, because `cp` resets both. Every refusal below
    # describes a diff whose output would look plausible and mean something else.
    def _pvx(t, tool="testtool00000000", ctx="test-ctx"):
        return {"captured_at": t, "tool_sha256": tool, "context": ctx}

    _ok_pre = {"releases": {}, "compositions": {}, "definitions": {}, "secrets": {},
               "provenance": _pvx("2026-11-25T10:00:00Z")}

    def _with(prov):
        d = dict(_ok_pre)
        if prov is None:
            d.pop("provenance", None)
        else:
            d["provenance"] = prov
        return d

    # rbac_unit, 2026-11-25. THE SECTION EXISTS BECAUSE ITS ABSENCE LET A VERDICT STAND ACROSS A
    # PERMISSION GRANT, so it needs cases that fail when the comparison is removed -- not just cases
    # that pass while it is there.
    #
    # The shape under test is core-provider 2.13.132's real change: its chart adds
    # get/list/watch on coordination.k8s.io leases to core-provider's ClusterRole. Before this
    # section, that roll produced a byte-identical snapshot.
    def _rb(permits=None, subjects=None, roleRef=None, kind="ClusterRole", failed=False):
        row = {"kind": kind}
        if failed:
            row["readFailed"] = True
            return row
        if permits is not None:
            row["permits"] = sorted(permits)
        if subjects is not None:
            row["subjects"] = sorted(subjects)
            row["roleRef"] = roleRef
        return row

    _LEASE = ["coordination.k8s.io/leases:get", "coordination.k8s.io/leases:list",
              "coordination.k8s.io/leases:watch"]
    _BASE = ["core/secrets:get", "core/secrets:list"]
    _CR = "clusterroles/installer-core-provider"
    _CRB = "clusterrolebindings/installer-core-provider"

    def _snap(rbac):
        return {"releases": {}, "compositions": {}, "definitions": {}, "secrets": {},
                "rbac": rbac, "provenance": _prov("2026-11-25T10:00:00Z")}

    def _snap2(rbac):
        d = _snap(rbac)
        d["provenance"] = _prov("2026-11-25T11:00:00Z")
        return d

    rbac_unit = [
        ("2.13.132's REAL change: three Lease verbs appear -> reported as WIDENED and a problem",
         _snap({_CR: _rb(_BASE)}), _snap2({_CR: _rb(_BASE + _LEASE)}),
         {"widened": True, "problem": "PERMISSIONS WIDENED"}),
        ("FALSIFIER: an IDENTICAL grant on both ends is silent, so the case above is not vacuous",
         _snap({_CR: _rb(_BASE + _LEASE)}), _snap2({_CR: _rb(_BASE + _LEASE)}),
         {"widened": False, "problem": None}),
        ("a grant REMOVED is narrowed and NOT a problem -- core-provider#677 will narrow here",
         _snap({_CR: _rb(_BASE + _LEASE)}), _snap2({_CR: _rb(_BASE)}),
         {"widened": False, "problem": None, "narrowed": True}),
        ("a WHOLLY NEW ClusterRole is a problem on its own",
         _snap({}), _snap2({_CR: _rb(_BASE)}),
         {"widened": False, "problem": "NEW RBAC OBJECT"}),
        ("A BINDING'S SUBJECT MOVING is a problem no permits diff would show",
         _snap({_CRB: _rb(subjects=["ServiceAccount:krateo-system/a"], roleRef="ClusterRole/x")}),
         _snap2({_CRB: _rb(subjects=["ServiceAccount:krateo-system/a",
                                     "ServiceAccount:krateo-system/b"], roleRef="ClusterRole/x")}),
         {"widened": False, "problem": "RBAC SUBJECTS OR roleRef CHANGED"}),
        ("A FAILED RBAC READ must say the diff is silent about permissions, not report quiet",
         _snap({"clusterroles/_read_failed": _rb(failed=True)}), _snap2({_CR: _rb(_BASE)}),
         {"widened": False, "problem": "RBAC NOT READ"}),
    ]
    bad_rbac = 0
    for label, _a, _b, want in rbac_unit:
        got = diff(_a, _b)
        rb = got.get("rbac") or {}
        probs = " || ".join(str(x) for x in got.get("problems", []))
        ok = bool(rb.get("widened")) == want["widened"]
        if want.get("narrowed"):
            ok = ok and bool(rb.get("narrowed"))
        if want["problem"]:
            ok = ok and (want["problem"] in probs)
        else:
            ok = ok and not any(t in probs for t in ("WIDENED", "NEW RBAC", "SUBJECTS OR roleRef",
                                                     "RBAC NOT READ"))
        bad_rbac += 0 if ok else 1
        print("  %-4s rbac: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        widened=%s narrowed=%s problems=%s"
                  % (bool(rb.get("widened")), bool(rb.get("narrowed")), probs[:150]))


    # ver_unit, 2026-11-28. Composition RBAC carries the composition version in its NAME, so a bump
    # deletes one name and creates another. Measured on krateo-057 0.3.712 -> 0.3.713: clusterroles
    # 58 -> 58 permits, roles 10 -> 10, nothing widened -- and the tool could only say "NEW RBAC
    # OBJECT" because it matched by exact name. These cases pin the pairing AND its refusals.
    _P = ["a.io/things:get", "a.io/things:list"]

    def _vr(name, ns=None):
        return "clusterroles/%s" % name if ns is None else "roles/%s/%s" % (ns, name)

    def _vprobs(a, b):
        got = diff(_snap(a), _snap2(b))
        return got, [str(x) for x in got.get("problems", [])]

    def _vcase_rotated():
        g, pr_ = _vprobs({_vr("installers-v0-3-712"): _rb(_P)}, {_vr("installers-v0-3-713"): _rb(_P)})
        return (pr_ == [] and g["rbac"].get("versionRotated") == 1
                and g["rbac"]["new"] == [] and g["rbac"]["gone"] == [])

    def _vcase_widened():
        g, pr_ = _vprobs({_vr("installers-v0-3-712"): _rb(_P)},
                         {_vr("installers-v0-3-713"): _rb(_P + ["a.io/secrets:delete"])})
        txt = " || ".join(pr_)
        return (len(pr_) == 1 and "PERMISSIONS WIDENED" in txt and "installers" in txt
                and "v0-3-712" in txt and "v0-3-713" in txt and "a.io/secrets:delete" in txt
                and g["rbac"].get("versionRotated") == 0)

    def _vcase_nonresource():
        a = _rb(_P)
        b = _rb(_P)
        b["nonResourceURLs"] = ["/metrics"]
        g, pr_ = _vprobs({_vr("installers-v0-3-712"): a}, {_vr("installers-v0-3-713"): b})
        return (len(pr_) == 1 and "PERMISSIONS WIDENED" in pr_[0] and "/metrics" in pr_[0])

    def _vcase_narrowed():
        g, pr_ = _vprobs({_vr("installers-v0-3-712"): _rb(_P)}, {_vr("installers-v0-3-713"): _rb(_P[:1])})
        return pr_ == [] and bool(g["rbac"]["narrowed"]) and g["rbac"].get("versionRotated") == 1

    _CB = lambda n: "clusterrolebindings/%s" % n
    _SAV = lambda v: "ServiceAccount:krateo-system/installers-%s" % v

    def _vcase_binding_rotated():
        g, pr_ = _vprobs(
            {_CB("installers-v0-1-0"): _rb(subjects=[_SAV("v0-1-0")], roleRef="ClusterRole/installers-v0-1-0")},
            {_CB("installers-v0-2-0"): _rb(subjects=[_SAV("v0-2-0")], roleRef="ClusterRole/installers-v0-2-0")})
        return pr_ == [] and g["rbac"].get("versionRotated") == 1 and g["rbac"]["subjectsChanged"] == {}

    def _vcase_binding_extra_subject():
        g, pr_ = _vprobs(
            {_CB("installers-v0-1-0"): _rb(subjects=[_SAV("v0-1-0")], roleRef="ClusterRole/installers-v0-1-0")},
            {_CB("installers-v0-2-0"): _rb(subjects=[_SAV("v0-2-0"), "ServiceAccount:krateo-system/intruder"],
                                           roleRef="ClusterRole/installers-v0-2-0")})
        return (len(pr_) == 1 and "RBAC SUBJECTS OR roleRef CHANGED" in pr_[0] and "intruder" in pr_[0]
                and g["rbac"].get("versionRotated") == 0)

    def _vcase_binding_other_ns():
        # same stem, but the subject moved to a DIFFERENT namespace: not the mechanical rotation
        g, pr_ = _vprobs(
            {_CB("installers-v0-1-0"): _rb(subjects=[_SAV("v0-1-0")], roleRef="ClusterRole/installers-v0-1-0")},
            {_CB("installers-v0-2-0"): _rb(subjects=["ServiceAccount:other-ns/installers-v0-2-0"],
                                           roleRef="ClusterRole/installers-v0-2-0")})
        return len(pr_) == 1 and "RBAC SUBJECTS OR roleRef CHANGED" in pr_[0]

    def _vcase_ambiguous():
        g, pr_ = _vprobs(
            {_vr("installers-v0-3-712"): _rb(_P)},
            {_vr("installers-v0-3-713"): _rb(_P), _vr("installers-v0-3-714"): _rb(_P)})
        txt = " || ".join(pr_)
        return ("PAIRING DECLINED" in txt and "NEW RBAC OBJECT" in txt
                and g["rbac"]["gone"] == [_vr("installers-v0-3-712")]
                and len(g["rbac"]["new"]) == 2 and g["rbac"].get("versionPaired") == 0)

    def _vcase_other_namespace():
        g, pr_ = _vprobs({_vr("installers-v0-3-712", "ns-a"): _rb(_P)},
                         {_vr("installers-v0-3-713", "ns-b"): _rb(_P)})
        return g["rbac"].get("versionPaired") == 0 and any("NEW RBAC OBJECT" in x for x in pr_)

    def _vcase_whole_set():
        # ONE fixture, the WHOLE problem list asserted -- not just that the new problem appears --
        # so a refactor that silently stops reporting something else fails here.
        pre = {
            _vr("installers-v0-3-712"): _rb(_P),                      # paired, identical
            _vr("agentgw-v0-3-3"): _rb(_P),                           # paired, widened
            _vr("amb-v0-1-0"): _rb(_P),                               # ambiguous
            _vr("exact"): _rb(_P),                                    # same name, widened
            _CB("cdc-v0-1-0"): _rb(subjects=[_SAV("v0-1-0")], roleRef="ClusterRole/cdc-v0-1-0"),
            _vr("gonly-v0-1-0"): _rb(_P),                             # no counterpart: gone
        }
        post = {
            _vr("installers-v0-3-713"): _rb(_P),
            _vr("agentgw-v0-3-4"): _rb(_P + ["a.io/pods:delete"]),
            _vr("amb-v0-1-1"): _rb(_P), _vr("amb-v0-1-2"): _rb(_P),
            _vr("exact"): _rb(_P + ["a.io/nodes:patch"]),
            _CB("cdc-v0-2-0"): _rb(subjects=[_SAV("v0-2-0"), "ServiceAccount:x/y"], roleRef="ClusterRole/cdc-v0-2-0"),
            _vr("brandnew"): _rb(_P),
        }
        g, pr_ = _vprobs(pre, post)
        want = ["NEW RBAC OBJECT(S)", "PERMISSIONS WIDENED on 2 object(s)", "RBAC SUBJECTS OR roleRef CHANGED on 1 binding(s)"]
        decl = [x for x in pr_ if x.startswith("RBAC VERSION PAIRING DECLINED for stem clusterroles/amb")]
        rest = [x for x in pr_ if x not in decl]
        return (len(pr_) == 4 and len(decl) == 1
                and [x[:len(w)] for x, w in zip(rest, want)] == want
                and g["rbac"]["gone"] == [_vr("amb-v0-1-0"), _vr("gonly-v0-1-0")]
                and g["rbac"]["new"] == [_vr("amb-v0-1-1"), _vr("amb-v0-1-2"), _vr("brandnew")]
                and g["rbac"]["versionPaired"] == 3 and g["rbac"]["versionRotated"] == 1
                and set(g["rbac"]["widened"]) == {"clusterroles/agentgw: v0-3-3 -> v0-3-4", _vr("exact")}
                and "a.io/nodes:patch" in " ".join(pr_) and "a.io/pods:delete" in " ".join(pr_))

    ver_unit = [
        ("version-rotated pair, identical permits: NO problem, counted versionRotated", _vcase_rotated),
        ("version-rotated pair that ADDS a permit: WIDENED, naming stem, both versions, the permit", _vcase_widened),
        ("version-rotated pair that adds a nonResourceURL: also WIDENED", _vcase_nonresource),
        ("version-rotated pair that REMOVES a permit: narrowed, NOT a problem", _vcase_narrowed),
        ("paired binding, subject + roleRef rotate in the same namespace: NO problem", _vcase_binding_rotated),
        ("paired binding that also gains an UNRELATED ServiceAccount: a problem", _vcase_binding_extra_subject),
        ("paired binding whose subject moves NAMESPACE is not the mechanical rotation: a problem", _vcase_binding_other_ns),
        ("AMBIGUOUS stem (two post candidates): NOT paired, still new/gone, problem says declined", _vcase_ambiguous),
        ("same stem in DIFFERENT namespaces is not paired", _vcase_other_namespace),
        ("WHOLE problem set for one mixed fixture is exactly what is expected", _vcase_whole_set),
    ]
    bad_ver = 0
    for label, fn in ver_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %s]" % (label, e)
        bad_ver += 0 if ok else 1
        print("  %-4s rbac-version: %s" % ("ok" if ok else "FAIL", label))

    # crd_unit, 2026-11-29. THE SECTION EXISTS BECAUSE ITS ABSENCE LET A VERDICT STAND ACROSS FOUR
    # NEW CLUSTER-SCOPED KINDS, so the cases must fail when the comparison is removed -- not merely
    # pass while it is there. The shapes under test are 0.3.731's real change (frontend-crd 1.8.97
    # -> 1.8.132 adding segmenteds/splitters/timelines/trees) and its real label rewrite (46 CRDs
    # relabelled to v1-8-132 with an August creationTimestamp).
    #
    # THE ROW BUILDER IS TESTED DIRECTLY, not only through diff(). A read failure that produced an
    # empty dict would make every case below pass and the tool blind, so `_crd_rows("")` and
    # `_crd_rows("{oops")` are asserted to return sentinels rather than no rows.
    def _crd(name="timelines.widgets.templates.krateo.io", created="2026-08-24T15:53:50Z",
             served=("v1beta1",), stored=("v1beta1",), ver="v1-8-97"):
        return {name: {"creationTimestamp": created,
                       "servedVersions": sorted(served),
                       "storedVersions": sorted(stored),
                       "krateoLabels": {"krateo.io/composition-installed-version": ver}}}

    _T = "timelines.widgets.templates.krateo.io"
    _TR = "trees.widgets.templates.krateo.io"

    def _csnap(crds, when="2026-11-25T10:00:00Z"):
        d = {"releases": {}, "compositions": {}, "definitions": {}, "secrets": {}, "rbac": {},
             "crds": crds, "provenance": _prov(when)}
        if crds is None:
            del d["crds"]
        return d

    def _csnap2(crds):
        return _csnap(crds, "2026-11-25T11:00:00Z")

    _CRD_LIVE = json.dumps({"items": [{
        "metadata": {"name": _T, "creationTimestamp": "2026-11-29T19:50:04Z", "resourceVersion": "9",
                     "labels": {"krateo.io/composition-installed-version": "v1-8-132",
                                "app.kubernetes.io/managed-by": "Helm"}},
        "spec": {"group": "widgets.templates.krateo.io", "scope": "Namespaced",
                 "names": {"plural": "timelines", "kind": "Timeline"},
                 "versions": [{"name": "v1beta1", "served": True, "storage": True,
                               "schema": {"openAPIV3Schema": {"type": "object",
                                                              "properties": {"spec": {"type": "object"}}}}},
                              {"name": "v1alpha1", "served": False, "storage": False,
                               "schema": {"openAPIV3Schema": {"type": "object"}}}]},
        "status": {"storedVersions": ["v1beta1"]}}]})

    def _rows_live():
        return _crd_rows(_CRD_LIVE)

    crd_unit = [
        # 0.3.731's REAL change. NEW IS A PROBLEM, not merely a row -- see the long comment in
        # diff(). The case asserts the LOUDNESS, because that is the property that was argued over
        # and the one a future simplification would quietly drop.
        ("0.3.731's REAL change: four widget CRDs appear -> reported NEW *and* a problem",
         lambda: (lambda g: g["crds"]["new"] == sorted([_T, _TR])
                  and "NEW CRD(S)" in " ".join(g["problems"])
                  and _T in " ".join(g["problems"])
                  and not any(t in " ".join(g["problems"]) for t in ("CRD(S) GONE", "RECREATED",
                                                                     "SERVED VERSION")))(
             diff(_csnap({}), _csnap2(dict(_crd(_T, ver="v1-8-132"), **_crd(_TR, ver="v1-8-132")))))),
        # THE WHOLE 0.3.731 SHAPE AT ONCE: 2 created + 1 relabelled must raise EXACTLY ONE problem,
        # the NEW one, and must report the relabel separately. This is the case that pins the
        # distinction making "NEW is loud" tolerable -- if a relabel ever counted as new, the
        # problem count here would be 3 and the loudness worthless.
        ("created and relabelled together: ONE problem (NEW), the relabel counted apart and quiet",
         lambda: (lambda g: len(g["problems"]) == 1 and "NEW CRD(S)" in g["problems"][0]
                  and g["crds"]["new"] == sorted([_T, _TR])
                  and g["crds"]["relabelledOnly"] == 1
                  and "relabelledOnly" in g["problems"][0])(
             diff(_csnap(_crd("cards.widgets.templates.krateo.io", ver="v1-8-97")),
                  _csnap2(dict(_crd("cards.widgets.templates.krateo.io", ver="v1-8-132"),
                               **dict(_crd(_T, created="2026-11-29T19:50:04Z", ver="v1-8-132"),
                                      **_crd(_TR, created="2026-11-29T19:50:04Z",
                                             ver="v1-8-132"))))))),
        ("FALSIFIER: an IDENTICAL pair reports no new/gone/changed, so the cases here are not vacuous",
         lambda: (lambda g: not g["crds"]["new"] and not g["crds"]["gone"]
                  and not g["crds"]["changed"] and g["crds"]["examined"] == 1
                  and not g["problems"])(diff(_csnap(_crd()), _csnap2(_crd())))),
        ("a CRD that DISAPPEARS is GONE and a problem: the cascade takes every CR of that kind",
         lambda: (lambda g: g["crds"]["gone"] == [_T] and "CRD(S) GONE" in " ".join(g["problems"]))(
             diff(_csnap(_crd()), _csnap2({})))),
        ("a SERVED VERSION ADDED is CHANGED and NOT a problem -- both-served is the safe arm",
         lambda: (lambda g: g["crds"]["changed"][_T]["servedVersionsAdded"] == ["v1beta2"]
                  and "SERVED VERSION" not in " ".join(g["problems"]))(
             diff(_csnap(_crd()), _csnap2(_crd(served=("v1beta1", "v1beta2")))))),
        ("a SERVED VERSION REMOVED is CHANGED and a problem, naming it as still stored",
         lambda: (lambda g: g["crds"]["changed"][_T]["servedVersionsRemoved"] == ["v1beta1"]
                  and "SERVED VERSION(S) REMOVED" in " ".join(g["problems"])
                  and '"stillStored": ["v1beta1"]' in " ".join(g["problems"]))(
             diff(_csnap(_crd(served=("v1beta1", "v1beta2"))),
                  _csnap2(_crd(served=("v1beta2",), stored=("v1beta1", "v1beta2")))))),
        # THE MEASURED LABEL CAVEAT. 46 of 50 widget CRDs moved to v1-8-132 keeping their August
        # creationTimestamp, so this row must be counted as a relabel and NOT as a creation.
        ("a LABEL-ONLY rewrite is CHANGED, counted relabelledOnly, and NOT a creation or a problem",
         lambda: (lambda g: list(g["crds"]["changed"][_T]) == ["krateoLabels"]
                  and g["crds"]["relabelledOnly"] == 1 and not g["crds"]["new"]
                  and not g["problems"])(
             diff(_csnap(_crd(ver="v1-8-97")), _csnap2(_crd(ver="v1-8-132"))))),
        ("a MOVED creationTimestamp under the SAME name is RECREATED and a problem",
         lambda: (lambda g: _T in g["crds"]["changed"]
                  and "CRD(S) RECREATED" in " ".join(g["problems"])
                  and g["crds"]["relabelledOnly"] == 0)(
             diff(_csnap(_crd()), _csnap2(_crd(created="2026-11-29T19:50:04Z"))))),
        # THE MOST IMPORTANT PROPERTY IN THIS SECTION: a failed read must not read as "no CRDs".
        ("A FAILED CRD READ must say the diff is silent about CRDs, not report quiet",
         lambda: (lambda g: "CRDS NOT READ" in " ".join(g["problems"]))(
             diff(_csnap({"_read_failed": {"readFailed": True}}), _csnap2(_crd())))),
        # THIS CASE FAILED WHEN FIRST WRITTEN, which is why the blind arm suppresses the sets. The
        # first implementation copied RBAC's shape -- filter the sentinels, still take the set
        # difference -- and reported the sighted end's CRD as NEW, i.e. attributed it to the roll
        # on the strength of a read that never happened.
        ("a failed read must NOT report the other end's CRDs as new, gone or changed",
         lambda: (lambda g: not g["crds"].get("new") and not g["crds"].get("gone")
                  and not g["crds"].get("changed") and g["crds"]["blind"] == ["_read_failed"])(
             diff(_csnap({"_read_failed": {"readFailed": True}}), _csnap2(_crd())))),
        ("an UNPARSEABLE CRD list is equally loud, on either end",
         lambda: (lambda g: "CRDS NOT READ" in " ".join(g["problems"]))(
             diff(_csnap(_crd()), _csnap2({"_unparseable": {"readFailed": True}})))),
        # BACKWARD COMPATIBILITY. Every snapshot written before 2026-11-29 lacks the key.
        ("BOTH ends missing the `crds` key diff CLEANLY: notCaptured is stated, no problem is added",
         lambda: (lambda g: g["crds"] == {"notCaptured": ["pre", "post"]} and not g["problems"])(
             diff(_csnap(None), _csnap2(None)))),
        ("ONE end missing the key IS a problem: every CRD on the other end would read as a change",
         lambda: (lambda g: g["crds"]["notCaptured"] == ["pre"]
                  and "CRDS CAPTURED ON ONE END ONLY" in " ".join(g["problems"])
                  and not g["crds"].get("new"))(diff(_csnap(None), _csnap2(_crd())))),
        # THE ROW BUILDER ITSELF.
        ("_crd_rows('') returns the _read_failed sentinel, NOT an empty set of CRDs",
         lambda: _crd_rows("") == {"_read_failed": {"readFailed": True}}),
        ("_crd_rows on unparseable bytes returns the _unparseable sentinel, NOT an empty set",
         lambda: _crd_rows("{oops") == {"_unparseable": {"readFailed": True}}),
        ("a real CRD object yields EXACTLY the four stored fields and no schema bytes",
         lambda: sorted(_rows_live()[_T]) == ["creationTimestamp", "krateoLabels",
                                              "servedVersions", "storedVersions"]
                 and "openAPIV3Schema" not in json.dumps(_rows_live())
                 and len(json.dumps(_rows_live()[_T])) < 300),
        ("servedVersions EXCLUDES an unserved version, and non-krateo labels are not stored",
         lambda: _rows_live()[_T]["servedVersions"] == ["v1beta1"]
                 and _rows_live()[_T]["storedVersions"] == ["v1beta1"]
                 and _rows_live()[_T]["krateoLabels"] == {
                     "krateo.io/composition-installed-version": "v1-8-132"}),
    ]
    bad_crd = 0
    for label, fn in crd_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %r]" % (label, e)
        bad_crd += 0 if ok else 1
        print("  %-4s crds: %s" % ("ok" if ok else "FAIL", label))

    prov_unit = [
        ("a well-formed pair is NOT refused -- so the refusals below are not unconditional",
         _ok_pre, _with(_pvx("2026-11-25T11:00:00Z")), False),
        ("a snapshot diffed against ITSELF is refused: one observation used twice",
         _ok_pre, _ok_pre, True),
        ("the SAME capture time on both ends is refused even for different content",
         _ok_pre, _with(_pvx("2026-11-25T10:00:00Z")), True),
        ("a TRANSPOSED pair is refused -- reversed, every bump reads as a rollback",
         _with(_pvx("2026-11-25T12:00:00Z")), _with(_pvx("2026-11-25T11:00:00Z")), True),
        ("DIFFERENT TOOL VERSIONS are refused: a field one version added reads as a cluster change",
         _ok_pre, _with(_pvx("2026-11-25T11:00:00Z", tool="otherversion0000")), True),
        ("DIFFERENT CLUSTERS are refused",
         _ok_pre, _with(_pvx("2026-11-25T11:00:00Z", ctx="other-ctx")), True),
        ("a PRE with no provenance at all is refused -- an old snapshot cannot be dated",
         _with(None), _with(_pvx("2026-11-25T11:00:00Z")), True),
        ("a POST with no provenance at all is refused",
         _ok_pre, _with(None), True),
    ]
    bad_prov = 0
    for label, _a, _b, want_refused in prov_unit:
        got = diff(_a, _b)
        refused = bool(got.get("refused"))
        # A refusal must also SAY why, and must not report rows alongside it: rows printed next to
        # "unauditable" get read anyway.
        said = any(str(x).startswith("UNAUDITABLE PAIR:") for x in got.get("problems", []))
        ok = (refused == want_refused) and (said == want_refused)
        bad_prov += 0 if ok else 1
        print("  %-4s provenance: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want_refused=%s got refused=%s explained=%s"
                  % (want_refused, refused, said))

    bad_cv = 0
    for label, _po, want_row in cv_unit:
        got_row = _diff(PRE, _po)["compositions"]["changed"].get(_CVK)
        ok = got_row == want_row
        bad_cv += 0 if ok else 1
        print("  %-4s composition-version: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%s got=%s" % (want_row, got_row))

    bad_cf = 0
    for label, snap, prior, want_stalled in cf_unit:
        st, _nv = stuck_converging(snap, now=_NOW, prior=prior)
        got = bool(st)
        ok = got is want_stalled
        bad_cf += 0 if ok else 1
        print("  %-4s carry-forward: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want stalled=%r got=%r rows=%r" % (want_stalled, got, st))

    for label, cov, want in ne_unit:
        got = never_evaluated_by_coverage({"coverage": cov})
        ok = got is want
        bad_ne += 0 if ok else 1
        print("  %-4s never_evaluated: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%r got=%r" % (want, got))
    bad_unit = 0
    for label, st, want in cov_unit:
        got = _coverage(st)
        ok = got == want
        bad_unit += 0 if ok else 1
        print("  %-4s _coverage: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%s got=%s" % (want, got))
    bad = 0
    # A case may carry a SIXTH field: a substring the problem text MUST contain. Counting problems
    # alone cannot tell two different causes apart -- an asymmetric --secret set and a genuinely
    # deleted Secret both produce exactly one problem, so without this the pair of falsifiers below
    # them would pass whichever message fired. The field is optional so the other cases are
    # untouched.
    for case in cases:
        label, po, delta, match, want = case[:5]
        want_text = case[5] if len(case) > 5 else None
        d = _diff(PRE, po, expect_delta=delta, matching=match)
        got = len(d["problems"])
        ok = (got > 0) == (want > 0)
        if ok and want_text is not None:
            # A leading "!" asserts the text is ABSENT. Added 2026-11-25: the observedGeneration
            # guards need "no observedGeneration problem fired", which is NOT the same as "no
            # problems at all" -- setting a Ready reason to prove a guard also trips the
            # unrelated CD-not-Available check, so a total count of 0 is the wrong assertion and
            # would have made me weaken the guard instead of the harness.
            if want_text.startswith("!"):
                ok = not any(want_text[1:] in str(x) for x in d["problems"])
            else:
                ok = any(want_text in str(x) for x in d["problems"])
        bad += 0 if ok else 1
        print("  %-4s %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want_problems=%s want_text=%r got=%s" % (want, want_text, d["problems"]))
    # mv_unit, 2026-11-22. The constants and the classification are otherwise UNGUARDED: nothing
    # above reads MigratedValuesValid, so deleting the whole block would leave all 68 cases green --
    # the same mistake cv_unit and cdr_unit exist for. These assert the OBSERVABLE: which problem
    # text a definition's MigratedValuesValid produces.
    #
    # THE THIRD CASE IS THE ONE THAT EARNS THE UNIT. Absent must produce NOTHING, because absent
    # means "no migration since the release" and a reader crediting it as a pass would report every
    # un-migrated definition as having passed a check that never ran.
    def _mv_snap(raw):
        d = {"compositions": {}, "releases": {}, "secrets": {},
             "definitions": {"krateo-system/x": {"Ready": "True/Available",
                                                 "readyAt": "2026-11-22T10:00:00Z"}}}
        if raw is not None:
            d["definitions"]["krateo-system/x"]["MigratedValuesValid"] = raw
        return d

    def _mv_kind(raw):
        probs = " ".join(_diff(_mv_snap(raw), _mv_snap(raw)).get("problems", []))
        if "MIGRATED VALUES REFUSED" in probs:
            return "refused"
        if "MIGRATED VALUES NOT JUDGED" in probs:
            return "not-judged"
        return "silent"

    mv_unit = [
        ("False/ValuesRefusedByNewVersion -> REFUSED", "False/ValuesRefusedByNewVersion", "refused"),
        ("Unknown/ValidationIncomplete -> NOT JUDGED", "Unknown/ValidationIncomplete", "not-judged"),
        ("ABSENT -> silent, and NOT a pass (the case that earns this unit)", None, "silent"),
        ("True/AllValid -> silent", "True/AllValid", "silent"),
        ("FALSIFIER: an invented reason is silent, not refused", "False/ZZMadeUp", "silent"),
    ]
    bad_mv = 0
    for label, raw, want in mv_unit:
        got = _mv_kind(raw)
        ok = got == want
        bad_mv += 0 if ok else 1
        print("  %-4s migrated-values: %s" % ("ok" if ok else "FAIL", label))
        if not ok:
            print("        want=%r got=%r" % (want, got))

    # ------------------------------------------------------------------ dk_unit
    # THE UNIT THAT WOULD HAVE CAUGHT 2026-11-23's BLIND DIFF.
    #
    # #1136 added `MigratedValuesValid` to the capture and to the classifier. The self-test went
    # 61 -> 73 cases and all 73 passed -- every one of the twelve new cases exercised the
    # CLASSIFIER, and none exercised `diff`. The diff's field list was a hardcoded tuple of six
    # names, so it never compared the new key: a definition going from absent to
    # "False/MigrationFailed" produced an EMPTY definitions.changed.
    #
    # Found by planting that exact transition on cert-manager/cert-manager in a real capture and
    # getting nothing back. Not by CI, and not by reading the diff code -- by falsifying a result
    # that had looked like a pass.
    #
    # So this unit asserts the PROPERTY, not the six names: a key nobody has thought of yet is
    # still compared. That is what makes it survive the next added field.
    def _defs_diff(a_row, b_row):
        pre = {"definitions": {"x/y": a_row}, "compositions": {}, "releases": {}, "secrets": {}}
        post = {"definitions": {"x/y": b_row}, "compositions": {}, "releases": {}, "secrets": {}}
        return (_diff(pre, post).get("definitions", {}).get("changed", {}) or {}).get("x/y", {})

    _BASE = {"Ready": "True/Available", "Synced": "True/", "chartVersion": "1.0.0",
             "compositionId": "abc123", "parent": "p", "readyAt": "t", "uid": "u",
             "MigratedValuesValid": None}

    def _moved(field, new):
        a = dict(_BASE)
        b = dict(_BASE)
        b[field] = new
        return field in _defs_diff(a, b)

    dk_unit = [
        ("MigratedValuesValid absent -> False/MigrationFailed is REPORTED (the 11-23 blind spot)",
         lambda: _moved("MigratedValuesValid", "False/MigrationFailed")),
        ("MigratedValuesValid True/AllValid -> False/... is REPORTED",
         lambda: (lambda a, b: "MigratedValuesValid" in _defs_diff(a, b))(
             dict(_BASE, MigratedValuesValid="True/AllValid"),
             dict(_BASE, MigratedValuesValid="False/ValuesRefusedByNewVersion"))),
        ("compositionId change is REPORTED -- silent re-parenting under the same key",
         lambda: _moved("compositionId", "zzz999")),
        ("A KEY THAT DOES NOT EXIST YET is compared: the property, not a name list",
         lambda: _moved("someFieldAddedNextMonth", "v")),
        ("an EXCLUDED key is NOT reported, so the exclusion list does what an author expects",
         lambda: not (lambda: (DEFINITION_DIFF_EXCLUDED
                               and "Ready" in _defs_diff(dict(_BASE), dict(_BASE, Ready="x"))))()
                 if DEFINITION_DIFF_EXCLUDED else _excl_probe()),
        ("FALSIFIER: an IDENTICAL pair reports nothing, so the above are not vacuous",
         lambda: _defs_diff(dict(_BASE), dict(_BASE)) == {}),
        # core-provider#785's DENOMINATOR, the same rule as crds.examined: the key is written on
        # every diff, so a reader can tell "nothing was excluded" from "this tool does not
        # exclude". Without this case an author could make the row conditional on being non-empty
        # and every other case here would stay green.
        ("core-provider#785: definitions.failedExpectedWhileDeleting is written EVEN WHEN EMPTY,\n"
         "          so an ABSENT key means a pre-#785 snapshot, never a teardown-free cluster",
         lambda: "failedExpectedWhileDeleting" in (_diff(
             {"definitions": {"x/y": dict(_BASE)}, "compositions": {}, "releases": {},
              "secrets": {}},
             {"definitions": {"x/y": dict(_BASE)}, "compositions": {}, "releases": {},
              "secrets": {}}).get("definitions") or {})),
    ]
    # co_unit, 2026-11-24. THE COMPOSITIONS UNCLASSIFIED BUCKET. Until today the compositions
    # classifier was a bare membership filter over FAILED_REASONS with no else, so a reason nobody
    # had taught it was silently dropped -- not failed, not reported. core-provider announced
    # `InstallFailing` before merging it, which is how the gap was found rather than discovered on
    # a cluster. These assert the OBSERVABLE (which bucket a reason lands in, via the problem text)
    # and the last two are the falsifiers: a KNOWN failed reason must not land in the unclassified
    # bucket, and a healthy composition must produce neither.
    def _co(ready):
        pre = {"compositions": {"k": {"Ready": "True/Available"}}, "definitions": {}, "releases": {}, "secrets": {}}
        post = {"compositions": {"k": {"Ready": ready}}, "definitions": {}, "releases": {}, "secrets": {}}
        probs = " ".join(_diff(pre, post).get("problems") or [])
        return ("UNCLASSIFIED" in probs, "COMPOSITIONS FAILED" in probs)
    co_unit = [
        # WAS `False/InstallFailing` UNTIL 2026-11-24, when that reason got CLASSIFIED (it is
        # core-provider#636 and now sits in FAILED_REASONS). The case then failed, correctly: its
        # subject had stopped being unknown. A real-but-unclassified reason makes a realistic
        # fixture and a self-invalidating test, so the unclassified case now uses a name nothing
        # will ever ship, and the reason that moved gets its own assertion below.
        ("an UNKNOWN reason lands in the unclassified bucket",
         lambda: _co("False/ReasonThatWillNeverBeShipped") == (True, False)),
        ("InstallFailing is now FAILED, not unclassified (core-provider#636, classified 11-24)",
         lambda: _co("False/InstallFailing") == (False, True)),
        ("Unknown/ChildrenForbidden is FAILED, not converging (krateo-platformops/core-provider#851, "
         "decided 2026-12-06): a defect in the generated RBAC that no later pass clears",
         lambda: _co("Unknown/ChildrenForbidden") == (False, True)),
        ("CreateOutcomeUnresolved is FAILED, not unclassified (core-provider 2.13.148)",
         lambda: _co("False/CreateOutcomeUnresolved") == (False, True)),
        ("DeletionWaitsOnCreateOutcome is FAILED, not unclassified (core-provider 2.13.148)",
         lambda: _co("False/DeletionWaitsOnCreateOutcome") == (False, True)),
        ("CreateOutcomeUnanswerable is FAILED, not unclassified (core-provider#737, staged for 2.13.151)",
         lambda: _co("False/CreateOutcomeUnanswerable") == (False, True)),
        ("CreateOutcomeUnknown is CONVERGING, not FAILED and not unclassified (core-provider 2.13.162 "
         "reclassified it; it escalates to CreateOutcomeUnresolved, which is FAILED)",
         lambda: _co("False/CreateOutcomeUnknown") == (False, False)),
        ("Unknown/ChildrenNotObserved is converging, not unclassified (core-provider 2.13.162)",
         lambda: _co("Unknown/ChildrenNotObserved") == (False, False)),
        ("Unknown/NotObserved is converging, not unclassified (core-provider 2.13.162, #842)",
         lambda: _co("Unknown/NotObserved") == (False, False)),
        ("a second unknown reason behaves the same (not special-cased)",
         lambda: _co("False/SomeReasonNobodyShippedYet") == (True, False)),
        ("FALSIFIER: a KNOWN failed reason is FAILED, not unclassified",
         lambda: _co("False/Unavailable") == (False, True)),
        ("FALSIFIER: a KNOWN converging reason is NEITHER",
         lambda: _co("False/Creating") == (False, False)),
        ("HelmOperationInProgress is converging, not unclassified",
         lambda: _co("False/HelmOperationInProgress") == (False, False)),
        ("FALSIFIER: True/Available produces NEITHER, so the bucket is not vacuous",
         lambda: _co("True/Available") == (False, False)),
    ]
    bad_co = 0
    for label, fn in co_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %s]" % (label, e)
        bad_co += 0 if ok else 1
        print("  %-4s comp-unclassified: %s" % ("ok" if ok else "FAIL", label))

    bad_dk = 0
    for label, fn in dk_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %s]" % (label, e)
        bad_dk += 0 if ok else 1
        print("  %-4s diff-keys: %s" % ("ok" if ok else "FAIL", label))

    # frt_unit, 2026-12-05. firstReadyTime + firstReadyTimeDeclared, driven through the REAL
    # capture() with `_run` replaced, because the helper alone cannot show the field reaches the
    # row (a key computed and never written passes a helper-only test). The fixture is one
    # composition and one CRD whose served schema is varied: that variation IS the claim, since
    # the whole point of firstReadyTimeDeclared is to tell "absent because the CRD cannot carry
    # it" (cause 3) from "absent because it was never stamped" (causes 1 and 2).
    def _frt_capture(declared, status, crd_version="v1-0-0", obj_version="v1-0-0"):
        status_props = {"observedGeneration": {"type": "integer"}}
        if declared:
            status_props["firstReadyTime"] = {"type": "string"}
        crd = {"items": [{"metadata": {"name": "widgets.composition.krateo.io"},
                          "spec": {"group": "composition.krateo.io",
                                   "names": {"plural": "widgets"},
                                   "versions": [{"name": crd_version, "served": True,
                                                 "schema": {"openAPIV3Schema": {
                                                     "properties": {"status": {
                                                         "properties": status_props}}}}}]}}]}
        objs = {"items": [{"apiVersion": "composition.krateo.io/" + obj_version,
                           "metadata": {"namespace": "ns", "name": "w", "uid": "u"},
                           "status": status}]}

        def fake(args):
            if args[3:5] == ["get", "crd"]:
                return json.dumps(crd)
            if len(args) > 4 and args[4].startswith("widgets."):
                return json.dumps(objs)
            return ""
        real = globals()["_run"]
        globals()["_run"] = fake
        try:
            return capture("ctx")["compositions"]["widgets/ns/w"]
        finally:
            globals()["_run"] = real

    _FRT = "2026-12-01T10:00:00Z"
    # vacuum is FIRST in the list and is the storage version, so a helper that takes versions[0] or
    # the `storage: true` entry reads the placeholder; the served version is second.
    _VACUUM_CRD = {"spec": {"versions": [
        {"name": "vacuum", "served": False, "storage": True,
         "schema": {"openAPIV3Schema": {"properties": {"status": {
             "x-kubernetes-preserve-unknown-fields": True}}}}},
        {"name": "v1-2-0", "served": True, "storage": False,
         "schema": {"openAPIV3Schema": {"properties": {"status": {
             "properties": {"firstReadyTime": {"type": "string"}}}}}}}]}}
    frt_unit = [
        ("firstReadyTime is CAPTURED as written when the CRD declares it",
         lambda: (lambda r: r["firstReadyTime"] == _FRT and r["firstReadyTimeDeclared"] is True)(
             _frt_capture(True, {"firstReadyTime": _FRT}))),
        ("cause 3: absent AND the CRD does not declare it -> Declared is False, not None",
         lambda: (lambda r: r["firstReadyTime"] is None and r["firstReadyTimeDeclared"] is False)(
             _frt_capture(False, {}))),
        ("causes 1/2: absent but the CRD DECLARES it -> Declared True, so it is NOT cause 3",
         lambda: (lambda r: r["firstReadyTime"] is None and r["firstReadyTimeDeclared"] is True)(
             _frt_capture(True, {}))),
        ("the two absences are told apart: same value, different Declared",
         lambda: _frt_capture(True, {})["firstReadyTimeDeclared"]
                 != _frt_capture(False, {})["firstReadyTimeDeclared"]),
        ("an unreadable schema (no such served version) is None, NEVER folded into False",
         lambda: _frt_capture(True, {}, crd_version="v9")["firstReadyTimeDeclared"] is None),
        ("the CRD is read at the OBJECT's apiVersion, not at whichever version is listed first",
         lambda: _first_ready_time_declared(
             {"spec": {"versions": [
                 {"name": "v1", "schema": {"openAPIV3Schema": {"properties": {"status": {
                     "properties": {}}}}}},
                 {"name": "v2", "schema": {"openAPIV3Schema": {"properties": {"status": {
                     "properties": {"firstReadyTime": {}}}}}}}]}},
             "composition.krateo.io/v2") is True),
        ("a served version with NO openAPIV3Schema is None (unreadable), not False",
         lambda: _first_ready_time_declared(
             {"spec": {"versions": [{"name": "v1"}]}}, "composition.krateo.io/v1") is None),
        ("a schema with NO status.properties is None (unreadable), not False",
         lambda: _first_ready_time_declared(
             {"spec": {"versions": [{"name": "v1", "schema": {"openAPIV3Schema": {
                 "properties": {"status": {"type": "object"}}}}}]}},
             "composition.krateo.io/v1") is None),
        ("an unserved STORAGE `vacuum` (preserve-unknown, no properties) is NOT read: Declared True",
         lambda: _first_ready_time_declared(_VACUUM_CRD, "composition.krateo.io/v1-2-0") is True),
        ("FALSIFIER: the same CRD read AT the vacuum's own name is None (no properties), not True",
         lambda: _first_ready_time_declared(_VACUUM_CRD, "composition.krateo.io/vacuum") is None),
        ("FALSIFIER: the same pair read at v1 is False, so the case above is not vacuous",
         lambda: _first_ready_time_declared(
             {"spec": {"versions": [
                 {"name": "v1", "schema": {"openAPIV3Schema": {"properties": {"status": {
                     "properties": {}}}}}},
                 {"name": "v2", "schema": {"openAPIV3Schema": {"properties": {"status": {
                     "properties": {"firstReadyTime": {}}}}}}}]}},
             "composition.krateo.io/v1") is False),
    ]
    def _frt_pair(a_extra, b_extra):
        base = {"Ready": "True/Available", "Synced": "True/", "uid": "u", "apiVersion": "x/v1",
                "compositionVersion": "v1", "managed": 1}
        # A row from the CURRENT capture carries BOTH keys; the pre-key case passes {} for one
        # side explicitly and removes them below.
        cur = {"firstReadyTime": None, "firstReadyTimeDeclared": True}
        a_extra, b_extra = dict(cur, **a_extra), dict(cur, **b_extra)
        if a_extra.pop("_old", False):
            for k in cur:
                a_extra.pop(k)
        pre = {"compositions": {"x/y": dict(base, **a_extra)}, "definitions": {},
               "releases": {}, "secrets": {}}
        post = {"compositions": {"x/y": dict(base, **b_extra)}, "definitions": {},
                "releases": {}, "secrets": {}}
        return _diff(pre, post)

    def _frt_changed(a_extra, b_extra):
        return _frt_pair(a_extra, b_extra)["compositions"]["changed"].get("x/y", {})

    frt_unit += [
        ("diff: firstReadyTime unset -> set IS REPORTED (the backfill, expected and attributable)",
         lambda: _frt_changed({"firstReadyTime": None}, {"firstReadyTime": _FRT}).get(
             "firstReadyTime") == [None, _FRT]),
        ("diff: firstReadyTime set -> DIFFERENT value is REPORTED (it is write-once: a defect)",
         lambda: "firstReadyTime" in _frt_changed({"firstReadyTime": _FRT},
                                                  {"firstReadyTime": "2026-12-02T00:00:00Z"})),
        ("diff: firstReadyTime set -> cleared is REPORTED (it is never cleared: a defect)",
         lambda: "firstReadyTime" in _frt_changed({"firstReadyTime": _FRT},
                                                  {"firstReadyTime": None})),
        ("diff: firstReadyTimeDeclared False -> True IS REPORTED (a CRD-only roll)",
         lambda: _frt_changed({"firstReadyTimeDeclared": False},
                              {"firstReadyTimeDeclared": True}).get(
             "firstReadyTimeDeclared") == [False, True]),
        ("FALSIFIER: an IDENTICAL set pair reports no firstReadyTime change",
         lambda: _frt_changed({"firstReadyTime": _FRT, "firstReadyTimeDeclared": True},
                              {"firstReadyTime": _FRT, "firstReadyTimeDeclared": True}) == {}),
        ("FALSIFIER: an IDENTICAL unset pair reports nothing either",
         lambda: _frt_changed({"firstReadyTime": None, "firstReadyTimeDeclared": False},
                              {"firstReadyTime": None, "firstReadyTimeDeclared": False}) == {}),
        ("a snapshot from BEFORE the key existed is NOT reported as a change, but is COUNTED",
         lambda: (lambda r: r["compositions"]["changed"].get("x/y", {}) == {}
                  and r["compositions"]["firstReadyTimeUncompared"] == 1)(
             _frt_pair({"_old": True}, {"firstReadyTime": _FRT}))),
        ("firstReadyTimeUncompared is written EVEN WHEN 0, so absent means a pre-key diff",
         lambda: _frt_pair({"firstReadyTime": None, "firstReadyTimeDeclared": True},
                           {"firstReadyTime": None, "firstReadyTimeDeclared": True})
                 ["compositions"].get("firstReadyTimeUncompared") == 0),
    ]
    bad_frt = 0
    for label, fn in frt_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %s]" % (label, e)
        bad_frt += 0 if ok else 1
        print("  %-4s first-ready-time: %s" % ("ok" if ok else "FAIL", label))

    # TWO KEYING CONVENTIONS FOR READY REASONS, AND ONLY ONE IS STATUS-AWARE.
    #   STATUS-BLIND (the reason only; `ready.split("/", 1)[-1]`): FAILED_REASONS and the three
    #     COMP_*_REASONS tuples.
    #   STATUS-AWARE (full "Status/Reason" pairs): CONVERGED and DELIBERATE_READY.
    # That asymmetry let a real false-positive in: stuck_converging() is status-aware and its set
    # lacked the Unknown paused pairs, while the classifier is status-blind and so could not lack
    # them (fixed in #1415). Nothing stopped the same divergence recurring the next time a reason
    # was added to one side only. This check is that guard: every pair the status-aware sets treat
    # as "do not report" must have its reason in exactly one non-failed COMP_* tuple and NOT in
    # FAILED_REASONS, or be named in _XKEY_EXEMPT with the reason it is exempt. A one-sided
    # addition fails loudly, naming the pair. The exemption list is deliberately explicit; do not
    # loosen the assertion, add a named exemption with a comment.
    _XKEY_EXEMPT = {
        # In DELIBERATE_READY but in no COMP_* tuple: no shipped writer yet, and the COMP_* tuples
        # are cross-checked against hack/ready-reasons.yaml, so adding it needs a vendored row.
        "False/TerminalByDesign": "no shipped writer; COMP_* mirrors ready-reasons.yaml",
    }
    _xkey_tuples = (("COMP_CONVERGED_REASONS", COMP_CONVERGED_REASONS),
                    ("COMP_CONVERGING_REASONS", COMP_CONVERGING_REASONS),
                    ("COMP_UNEVALUATED_REASONS", COMP_UNEVALUATED_REASONS))

    def _xkey_pair_ok(pair):
        reason = pair.split("/", 1)[-1]
        if pair in _XKEY_EXEMPT:
            # An exemption must still be true: stale if the reason has since been classified.
            return (reason not in FAILED_REASONS
                    and not any(reason in t for _, t in _xkey_tuples))
        homes = [n for n, t in _xkey_tuples if reason in t]
        return len(homes) == 1 and reason not in FAILED_REASONS

    xkey_unit = [("status-aware pair %s is classified consistently by the status-blind tuples" % p,
                  (lambda p=p: _xkey_pair_ok(p)))
                 for p in tuple(CONVERGED) + tuple(DELIBERATE_READY)]
    bad_xkey = 0
    for label, fn in xkey_unit:
        try:
            ok = bool(fn())
        except Exception as e:
            ok, label = False, "%s  [raised %s]" % (label, e)
        bad_xkey += 0 if ok else 1
        print("  %-4s xkey: %s" % ("ok" if ok else "FAIL", label))

    # THE PRINTED COUNT AND THE EXIT CODE ARE BUILT FROM THE SAME TUPLE, 2026-11-25, because they
    # had drifted twice. `bad_cf` and `bad_cv` were once both missing from the return: a failing
    # carry-forward or composition-version unit printed FAIL and still exited 0, so CI passed it.
    # `bad_co` was then added to the printed sum and NOT to the return, so the same hole was open
    # again -- found while adding prov_unit, which would have been the third. Enumerating the
    # accumulators in one place is what stops a fourth: a tally that disagrees with its own exit
    # code is a gate that reports success while failing, which is worse than no gate.
    _ACCUMULATORS = (bad, bad_unit, bad_ne, bad_cf, bad_cv, bad_cdr, bad_mv, bad_dk, bad_co,
                     bad_prov, bad_rbac, bad_ver, bad_crd, bad_frt, bad_xkey)
    print("self-test: %d case(s), %d failure(s)"
          % (len(cases) + len(cov_unit) + len(ne_unit) + len(cf_unit) + len(cv_unit) + len(cdr_unit) + len(mv_unit) + len(dk_unit) + len(co_unit) + len(prov_unit) + len(rbac_unit) + len(ver_unit) + len(crd_unit) + len(frt_unit) + len(xkey_unit),
             sum(_ACCUMULATORS)))
    return 1 if any(_ACCUMULATORS) else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("capture")
    c.add_argument("--context", required=True)
    c.add_argument("--secret", action="append", default=[],
                   metavar="NS/NAME", help="metadata only; never a value")
    c.add_argument("-o", "--out", required=True)
    g = sub.add_parser("diff")
    g.add_argument("pre"); g.add_argument("post")
    g.add_argument("--expect-release-revision-delta", type=int, default=None)
    g.add_argument("--releases-matching", default=None)
    a = ap.parse_args()

    if a.self_test:
        return _self_test()
    if a.cmd == "capture":
        snap = capture(a.context, a.secret)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, indent=1, sort_keys=True)
        print("captured %d release(s), %d composition(s), %d definition(s), %d secret(s) -> %s"
              % (len(snap["releases"]), len(snap["compositions"]),
                 len(snap["definitions"]), len(snap["secrets"]), a.out))
        # ON ITS OWN LINE, and printed whether or not it is zero. A capture whose `get crd` failed
        # writes a sentinel instead of rows, and the one thing it must not do is look like a
        # cluster with no CRDs -- so the sentinel is named here, not left for the diff to find.
        _crd = snap.get("crds") or {}
        _crd_blind = sorted(k for k in _crd if k in CRD_SENTINELS)
        if _crd_blind:
            print("CRDS NOT READ (%s): this snapshot says NOTHING about CustomResourceDefinitions. "
                  "Do not read a later diff's silence about them as no change."
                  % ", ".join(_crd_blind))
        else:
            print("crds: %d CustomResourceDefinition(s) captured" % len(_crd))
        # Definitions join the emptiness refusal: a snapshot with no CDs cannot bound the
        # bump window, and reporting it as a baseline is how a check that never ran looks
        # exactly like one that passed.
        if not snap["releases"] or not snap["compositions"] or not snap["definitions"]:
            print("REFUSED: a snapshot with no releases or no compositions is not a baseline. "
                  "Check the context and try again -- an empty capture read as a baseline is "
                  "worse than none, because the diff will later report everything as new.")
            return 2
        # REPORTED ON A SINGLE READ, not only in the diff. demo's 8.5-hour outage needed no
        # "before": one capture carrying readyAt would have shown it outright. A finding that
        # only a diff can surface is a finding you cannot make during an incident.
        stalled, never = stuck_converging(snap)
        unreadable, unevaluated, broken = coverage_problems(snap)
        unsynced, ch_checked, ch_nocond, ch_unknown = unsynced_children(snap)
        # THE INSTRUMENT MUST SAY WHEN IT SAW NOTHING. coverage_problems() skips any composition
        # missing the three scalars, which is correct -- absence is not zero -- but it means a
        # FIELD RENAME upstream turns every object into a skip and the coverage lines fall silent.
        # Silence would then read as full coverage, which is the exact inversion this capture
        # exists to prevent. So the denominator is printed whenever it is zero: a fleet on an
        # older core-provider legitimately has none, and that is worth knowing rather than
        # assuming.
        _with_cov = sum(1 for c in (snap.get("compositions") or {}).values()
                        if any(v is not None for v in (c.get("coverage") or {}).values()))
        if not _with_cov and snap.get("compositions"):
            print("\nCOVERAGE NOT READABLE: 0 of %d composition(s) carry any of "
                  "managedChildrenCount / healthEvaluatedChildren / unreadableChildrenCount, so "
                  "the coverage checks below examined NOTHING. Either this fleet predates the "
                  "fields or core-provider renamed them -- do not read the absence of coverage "
                  "findings as full coverage." % len(snap["compositions"]))
        if never:
            print("\nNEVER EVALUATED: %d composition(s) whose Ready has not moved since the "
                  "object was created. NOT a finding -- the age measures their lifetime, not a "
                  "stall, and this state can be permanent (e.g. a managed child whose kind has "
                  "no readiness semantics the cdc can read)." % len(never))
            for key, ready, at, age in never:
                print("  %-56s %-20s since creation %s  (%.1f h)" % (key, ready, at, age / 3600.0))
        # REPORTED, NOT A FINDING, for the same reason as NEVER EVALUATED: a kind with no
        # readiness model is a permanent state, so this would fire on every roll for ever. It is
        # printed because its ABSENCE is the informative case -- 76 of 81 children unevaluated is
        # what AvailablePartialCoverage looks like from the inside, and I described that
        # population as "converging" to two sessions today when core-provider EXCLUDES it.
        # AGGREGATE, NOT ONE LINE PER COMPOSITION. Measured on 057 2026-11-17: 32 of 89
        # compositions carry at least one unevaluated child and 939 of 1914 named children are
        # unevaluated fleet-wide. A per-object list is therefore 32 lines on EVERY capture of a
        # healthy cluster -- which is precisely the "fires for ever and teaches the reader to
        # skip the line" failure this script already warns about for NEVER EVALUATED. The
        # per-object detail is in the JSON; the printed form is the denominator.
        #
        # Nor is a per-object list informative here: core-provider's reason already names the
        # compositions where it matters most. childhealth.go availableReason() is
        # `unevaluated*2 > total`, so AvailablePartialCoverage means the rollup assessed a
        # MINORITY. Verified against all 88 compositions on the Available arm: 0 mismatches,
        # with the predicate inverted giving 88 of 88, so the comparison can distinguish.
        if unevaluated:
            _u = sum(n for _, n, _, _ in unevaluated)
            _t = sum(t for _, _, t, _ in unevaluated)
            # THE DENOMINATOR NAMES ITS POPULATION. _t sums only the compositions that HAVE a
            # gap, so it is not the fleet total: on 057 that is 939 of 1400 (67%) among the 32
            # affected, where the fleet figure is 939 of 1914 (49%). Two different claims, and
            # "939 of 1400 named children" reads as the second one.
            print("\nPARTIAL COVERAGE: %d composition(s) carry %d of THEIR OWN %d named "
                  "children unevaluated (%.0f%% of those, not of the fleet). NOT a finding -- "
                  "a kind with no "
                  "readiness model is existence-is-health and is EXCLUDED from the rollup, not "
                  "counted as converging. Per-composition detail is in the JSON; a GROWING count "
                  "is what `diff` reports." % (len(unevaluated), _u, _t, 100.0 * _u / _t))
        if stalled:
            print("\nFINDINGS: %d composition(s) converging longer than %ds, having previously "
                  "moved. CONVERGING IS NOT CONVERGED, and nothing in the platform bounds it yet "
                  "(core-provider#498)." % (len(stalled), CONVERGING_BUDGET_S))
            for key, ready, at, age in stalled:
                print("  %-56s %-20s since %s  (%.1f h)" % (key, ready, at, age / 3600.0))
            print("A workload crash loop reads as Creating, not failed, so this is what an "
                  "8.5-hour OOM outage looked like from the conditions. Decide before rolling "
                  "on top of it: a pin bump onto an unhealthy dependency is not safe.")
        # FINDINGS ACCUMULATE. Before 2026-11-17 the stalled block returned 3 directly, so a
        # coverage finding printed after it could never be reached -- the same shape of bug as a
        # wait loop that treats an empty list as settled.
        if broken:
            print("\nFINDINGS: %d composition(s) whose coverage scalars break core-provider's "
                  "OWN invariant, managed - evaluated - unreadable < 0. This is a finding about "
                  "THIS SCRIPT or about their contract, not about the cluster: do not trust the "
                  "coverage lines above until it is resolved." % len(broken))
            for key, total, evaluated, unread in broken:
                print("  %-56s managed=%d evaluated=%d unreadable=%d"
                      % (key, total, evaluated, unread))
        if unreadable:
            print("\nFINDINGS: %d composition(s) the rollup was REFUSED a read of children for. "
                  "THESE READ GREEN: core-provider's childhealth.go says the rollup is "
                  "\"fail-safe (unreadable / unmodeled children count healthy)\" and \"never "
                  "flips a working composition to NotReady\", and it calls the refusal \"a "
                  "DEFECT IN GENERATED RBAC -- ours, and actionable\"." % len(unreadable))
            for key, n, total, ready in unreadable:
                print("  %-56s %-20s %d of %d UNREADABLE" % (key, ready, n, total))
        # THE DENOMINATOR IS PRINTED EVEN WHEN THERE ARE NO FINDINGS, because "no child is
        # out of sync" and "no child was checked" are different claims and this is the only
        # place that can tell them apart.
        print("\nCHILD SYNCED: %d krateo-group child(ren) checked, %d of a kind with no "
              "`Synced` condition, %d unresolved."
              % (ch_checked, ch_nocond, ch_unknown))
        if ch_unknown:
            print("  %d child(ren) could NOT be resolved. That is a gap in this capture, not a "
                  "statement about the cluster -- do not read the findings below as complete."
                  % ch_unknown)
        if unsynced:
            print("\nFINDINGS: %d managed child(ren) whose OWN `Synced` is not True. THE PARENT "
                  "DOES NOT CARRY THIS: a child the rollup never health-evaluated is EXCLUDED "
                  "from the verdict, so its composition can read Ready=True while the child "
                  "cannot reconcile at all." % len(unsynced))
            for key, child, st in unsynced:
                print("  %-52s %s" % (child, st))
                print("      parent %s reads %s" % (key, (snap["compositions"].get(key) or {}).get("Ready")))
        return 3 if (stalled or unreadable or broken or unsynced) else 0
    if a.cmd == "diff":
        pre = json.load(open(a.pre, encoding="utf-8"))
        post = json.load(open(a.post, encoding="utf-8"))
        d = diff(pre, post, a.expect_release_revision_delta, a.releases_matching)
        print(json.dumps(d, indent=1, sort_keys=True))
        if d["problems"]:
            print("\n%d PROBLEM(S) -- see above." % len(d["problems"]))
            return 1
        print("\nno problems.")
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
