#!/usr/bin/env python3
"""CI guard: refuse a values.schema.json whose COMPILED CRD version would leave no headroom.

WHY THIS EXISTS, AND WHAT IT DOES *NOT* CATCH. On 2026-11-13 the installer release on krateo-057
went `failed` with:

    CompositionDefinition installer
      Ready=False  Unavailable     crd for 'composition.krateo.io/v0-3-635' does not exists yet
      Synced=False ReconcileError  error applying CRD update: etcdserver: request is too large

The PROXIMATE cause was not schema size: it was that core-provider's served-version prune had
stopped. The runbook docs/runbooks/crd-version-recovery.md measured 0 of 68 composition CRDs with
more than one served version on 2026-10-27; by 2026-11-13 it was 8 of 73. So this gate would NOT
have prevented that night. It guards the OTHER half of the same ceiling — the half we control.

THE MEASURED ARITHMETIC, from the live CRD on krateo-057 (2026-11-13):

    vacuum    (storage, not served)      7,947 bytes
    v0-3-633  (served)                 596,630 bytes
    v0-3-634  (served)                 601,964 bytes
    CRD total                        1,207,643 bytes

A CRD carries a FULL copy of the compiled schema PER SERVED VERSION. `vacuum` is the storage
version and is tiny (a placeholder with no properties), so the size is essentially
`n_served x per_version`. With the prune working there is one served version and ~620 KB is
comfortable. With two it is 1.21 MB and still fits — which is precisely why nobody noticed. Adding
a third puts the UPDATE REQUEST at ~1.81 MB, past the apiserver/etcd limit of 1.5 MiB, and the
update fails. core-provider adds the new version before pruning the old, so the transient state is
`n+1`.

THE RATIO IS MEASURED, NOT ASSUMED. Compiled per-version size against our own normalised
values.schema.json at the tag that produced it:

    0.3.633   619,398 -> 596,630   (0.96x)
    0.3.634   624,937 -> 601,964   (0.96x)

Two points, same ratio to two decimals. crdgen drops our `title`/`description` text in some places
and adds Kubernetes scaffolding in others, and they very nearly cancel. The ratio is a constant
here rather than a fit: if a future crdgen changes it materially this gate's numbers drift, so
RE-MEASURE it against a live CRD rather than trusting this constant if the projection and reality
ever disagree by more than a few per cent.

WHY A BUDGET ON ONE VERSION RATHER THAN ON n+1. A gate keyed on the three-version projection would
fail TODAY, on every pull request, because 3 x 607 KB is already over the limit — and a gate that
cannot pass teaches people to skip it, which is the failure mode docs/runbooks and the other gates
in this directory keep warning about. So the budget is on the single compiled version, the quantity
a schema change actually moves, and the multi-version arithmetic is PRINTED as context so a reader
can see how close the cliff is.

WHAT TO DO WHEN IT FAILS. Not "raise the budget". Options, cheapest first: drop `description` text
that duplicates the chart's own; check whether the component needs every leaf declared, since an
undeclared leaf is only unsettable and not broken; and for a genuinely large component ask whether
its values belong behind a `registerOnly` entry. Raising BUDGET_BYTES is a decision about how much
headroom to spend, so it needs a reason recorded here next to the number.
"""
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import packaged_chart  # noqa: E402

SCHEMA = "chart/values.schema.json"

# WALL 1 -- the one that actually binds. core-provider writes this schema into a per-version
# ConfigMap, `installers-<version>-jsonschema-configmap`, PRETTY-PRINTED, i.e. essentially this file
# byte-for-byte. A ConfigMap cannot exceed 1 MiB. Measured on krateo-057, 2026-11-13:
#     installers-v0-3-633-jsonschema-configmap   1,041,069 bytes
#     this file at tag 0.3.633                   1,041,058 bytes
# They agree within 11 bytes, so the ON-DISK size of this file is the quantity to guard. The live
# history: 0.3.633 fitted with 7,518 to spare; 0.3.634 was 807 OVER and its ConfigMap was REJECTED,
# which left v0-3-634 wedged in the CRD next to v0-3-633 and only THEN produced the etcd error.
CONFIGMAP_LIMIT = 1_048_576
# WALL 1 UNITS (checked 2026-12-07): core-provider reads the PUBLISHED chart from the registry, so
# the schema it writes into the per-version ConfigMap is the STRIPPED one, exactly as for wall 2.
# With compaction ON (the live regime) wall 1 therefore measures the stripped minified copy. In the
# retired PRETTY-PRINTED mode it still reads the committed file on disk: that is the conservative
# direction (larger), and its merge-target baseline is also in committed bytes.

# WALL 1 NOW STATES ITS OWN PRECONDITION rather than assuming it. core-provider #485 stores that
# ConfigMap as COMPACT json (json.Compact: insignificant whitespace removed, key order and number
# literals untouched), which moves the binding quantity from the ON-DISK size of this file to its
# MINIFIED size. Measured on krateo-057 after 2.13.95 rolled: 1,041,075 -> 609,500 bytes for a
# schema of 1,060,819 on disk.
#
# The floor is 2.13.95, established by core-provider from the TAGS rather than from ancestry (#488
# was squash-merged): go/core-provider/internal/tools/deploy/jsonschema.go calls json.Compact at
# 2.13.95 and the file does not exist at 2.13.93 or 2.13.94. They confirmed it is UNCONDITIONAL --
# one call site, deploy.go:514 -> renderJSONSchemaConfigMap, no flag, no values key, no feature
# gate -- so a version check is sufficient and nothing can switch it off.
#
# WHY TIE IT RATHER THAN JUST DELETE IT. The note this replaces said "the on-disk one above should
# be DELETED once a core-provider carrying #485 is pinned". Deleting it would leave the budget
# resting on an assumption nobody re-checks: a later core-provider DOWNGRADE below the floor would
# silently reinstate a 1 MiB ceiling on the on-disk size while this gate kept reporting ~170 KB of
# minified headroom. Tying the two together means the wall comes back by itself.
#
# DO NOT BUDGET ON THE 0.575 COMPACTION RATIO I measured. core-provider's own answer: json.Compact
# removes whitespace and nothing else, so that ratio measures how much indentation THIS file
# happens to carry -- a property of its formatting, not of the compaction. The minified size is the
# quantity to budget, which is what wall 2 already does.
COMPACT_CONFIGMAP_FLOOR = (2, 13, 95)
CHART_YAML = "chart/Chart.yaml"

# WALL 2 -- etcd/apiserver request size, reached only once wall 1 has already wedged a version. A CRD
# carries a full copy of the COMPILED schema per SERVED version; `vacuum` is an unserved storage
# placeholder and cannot absorb the bulk, because a served version must carry its own schema in
# spec.versions[].schema.
#
# THIS WALL AND core-provider's 2.13.85-2.13.94 RETRACTION ARE THE SAME MECHANISM FROM OPPOSITE
# ENDS, and a reader of either should know the other exists. core-provider#484 kept every VACATED
# served version through its grace period, so a definition's CRD could carry a third large schema
# version; they measured the consequence on envtest against real etcd -- a CRD with a third
# ~560 KB-schema version is refused with "etcdserver: request is too large" -- and retracted ten
# releases over it (their retracted-versions.yaml, read by check-retracted-versions.py since
# 2026-11-21). That is the DOWNSTREAM observation. This wall is the UPSTREAM refusal: it declines
# growth that would make the n+1 row exceed APISERVER_LIMIT, which is why the n+1 row is modelled at
# all rather than the current count.
#
# The scale is not hypothetical for this repo. Measured on 057 on 2026-11-21, at ONE served version
# each: installers.composition.krateo.io is 660,805 bytes serialised -- LARGER than the ~560 KB that
# wedged core-provider -- with agentgatewaypolicies at 181,908 and snowplows at 47,291. Nothing on
# that cluster served more than one version at the time, which is the only reason the multiplication
# was not in play.
APISERVER_LIMIT = 1_572_864
VACUUM_BYTES = 22_877       # measured on a live installation (2026-12-24): the placeholder version, dominated by the status schema
COMPILE_SPEC_RATIO = 0.8868   # compiled spec / minified shipped schema; the HIGHEST of 14 published versions (0.3.952 to 0.3.1002), see the derivation above MINIFIED_BUDGET
VERSION_FIXED_BYTES = 23_199  # what one served version carries besides the compiled spec: the status schema and the scaffolding. Constant per version; it moves with core-provider, not with this schema
COMPILE_RATIO = COMPILE_SPEC_RATIO   # kept for the messages below; the per-version size is projected() = spec ratio x minified + VERSION_FIXED_BYTES

# Budget under wall 1. 0.3.633 fitted with 7,518 bytes spare and 0.3.634 exceeded by 807, so the
# usable range is narrow; a budget below the hard limit is what turns a wedged cluster into a
# review-time warning.
BUDGET_BYTES = 1_030_000

# THE DURABLE BUDGET, on the MINIFIED size. core-provider #485 will store the ConfigMap as compact
# JSON (same key, same document, whitespace removed), which retires the on-disk check above: wall 1
# then reads minified-vs-1MiB and 609 KB is comfortable. What remains binding afterwards is wall 2
# under #484, which caps the CRD at "current + one transitional version":
#     minified x COMPILE_RATIO x 2 + VACUUM_BYTES <= APISERVER_LIMIT
#  => minified <= (1_572_864 - 7_947) / (0.96 x 2) ~= 814,000
# This check is correct both before and after #485; the on-disk one above should be DELETED once a
# core-provider carrying #485 is pinned, and until then it is the one that actually binds.
#
# THE FIGURE IS NOW MEASURED, NOT DERIVED. The arithmetic above (~814,000) is kept as documentation;
# the enforced number is 800,000, raised from 780,000 on the strength of this measurement:
#
#   Kind v0.33.0, node image Kubernetes v1.37.0 with etcd 3.7.0-0, upstream defaults (etcd
#   --max-request-bytes 1,572,864 -- that is the FLAG VALUE, exactly 1.5 MiB (1536 x 1024), not a
#   measured threshold; the measured boundary is under SECOND STACK below). Schema: the REAL chart/values.schema.json from installer main at
#   6019669 (775,711 minified bytes), compiled with krateo-platformops/plumbing/crdgen v1.119.1 (the
#   library core-provider uses). Grown by cloning real componentValues.* subtrees and shrunk by
#   deleting them, so the node mix is real, not synthetic filler. A trial counted as accepted only if
#   the CRD also became Established=True and NamesAccepted=True.
#
#   served versions | largest accepted AND Established | first refused
#                 1 |                        1,646,431 |     1,646,870
#                 2 |                          826,593 |       827,122   <- binding case
#                 3 |                          553,618 |       554,014
#
#   * 2 served versions is the binding case: core-provider adds the new served version before pruning
#     the old, so a roll transiently needs the n+1 row.
#   * Measured compile ratio 0.948 (735,557 body bytes for 775,711 minified) vs COMPILE_RATIO 0.96.
#   * The derivation (~814,000) came out 1.5% LOW against 826,593 measured: conservative, not wrong.
#   * At 3 served versions the ceiling is 553,618, so main's current size is ALREADY refused there
#     with `etcdserver: request is too large` -- the error that wedged krateo-057 on 2026-11-13.
#
#   TWO REFUSAL MODES, the second is the dangerous one:
#   1. HARD REFUSAL at about 1,570,000 CRD body bytes: `etcdserver: request is too large`, from etcd
#      via kube-apiserver. No client-side 413 ever appeared.
#   2. ACCEPTED BUT WEDGED, in a narrow window of about 1,569,310-1,569,669 body bytes: the create or
#      replace SUCCEEDS, but the CRD NEVER becomes Established, because the apiserver's naming
#      controller cannot write status.conditions (stored object + status exceeds the limit). Log:
#      `naming_controller.go:337 ... installers.composition.krateo.io failed with: etcdserver:
#      request is too large`. The CRD stays unserved, and deleting it HUNG until it was replaced with
#      a tiny schema (one observation on one stack, not reproduced; see DELETABILITY below). A check
#      that only tests the apply's exit status calls this a PASS.
#
#   VALID ONLY for the versions above (kind v0.33.0, Kubernetes v1.37.0, etcd 3.7.0-0, crdgen
#   v1.119.1, default --max-request-bytes). Re-measure if any of them, or the limit, changes.
#   CAVEAT: the byte figure comes from ONE schema shape and could shift with the shape of new keys.
#   (The stack is no longer the only one measured -- see SECOND STACK below -- but the ONE-schema-
#   shape caveat stands: every measurement so far, on both stacks, is one shape of schema.)
#   That is why the budget keeps 26,593 bytes in hand against the measured 826,593 ceiling instead of
#   going to the measured number. NOT TESTED: core-provider's own client, server-side apply, field
#   managers; the measurement used kubectl's Update path.
#
#   SECOND STACK, measured by a peer session's run (not by the session that wrote the block above),
#   which reproduces BOTH refusal modes: kind v0.33.0, Kubernetes v1.37.0 pinned by digest, etcd
#   3.7.0-0, with a synthetic CRD carrying three served versions. Figures are REQUEST-BODY bytes:
#       E = 1,571,855   largest CRD that became Established            (1,009 below the flag)
#       R = 1,572,331   smallest CRD refused outright                  (  533 below the flag)
#       window R - E = 476 bytes, which is refusal mode 2 (accepted, never Established)
#   A probe CRD was confirmed Established alongside the wedged one; that is the control that makes
#   "never Established" mean something, rather than being merely consistent with a broken cluster.
#   This strengthens the mode-2 finding: it is not an artefact of one stack. Both mode-2 widths (476
#   here, 529 in the compiled-schema table above at 2 served versions) look comparable, but they are
#   in DIFFERENT UNITS (request-body bytes vs compiled-schema bytes) and NO CONVERSION OR RATIO between
#   them is claimed, here or by the peer.
#
#
#   *** TWO MEASUREMENTS IN THE SAME UNIT DISAGREE, AND NEITHER IS DISMISSED. ***
#   Mode 2's window above (1,569,310-1,569,669, 359 wide) is ALSO request-body bytes -- the same
#   unit as SECOND STACK's E and R. They DO NOT OVERLAP:
#
#       this file's mode-2 window   1,569,310 - 1,569,669     359 wide
#       SECOND STACK's window       1,571,855 - 1,572,331     476 wide
#       gap between them            2,186 bytes -- the windows do not touch
#
#   So the comparison drawn just above, against the 529-byte COMPILED-SCHEMA gap, was the wrong
#   neighbour: the right one was in this same block all along, two paragraphs up, and it disagrees.
#   CANDIDATE CAUSES, NONE CONFIRMED: different schema SHAPE; 2 served versions here vs 3 there;
#   a different Kubernetes/etcd pair (this block's stack is older than v1.37.0 / etcd 3.7.0-0).
#   DO NOT pick one and do not average them.
#
#   WHY THE BUDGET SURVIVES THE DISAGREEMENT -- derive from the LOWEST candidate, not the newest:
#
#       ceiling                        /3 rows   /0.96    x0.90   vs MINIFIED_BUDGET 480,000
#       this window's LOW end          520,454  542,139  487,925        +7,925   <- WORST CASE
#       this window's top              520,574  542,264  488,038        +8,038
#       SECOND STACK's E               521,303  543,024  488,721        +8,721
#       the flag, 1.5 MiB              521,639  543,374  489,036        +9,036
#
#   480,000 CLEARS EVERY CANDIDATE, worst case by +7,925. That is the claim this budget rests on --
#   not that any one of these four numbers is the true ceiling. A future measurement that lands
#   BELOW 1,569,310 is the one that would move the budget; a new measurement ABOVE it would not.
#   THE SAFE CEILING IS E, NOT THE FLAG AND NOT R. 1,572,864 is the flag value, exactly 1.5 MiB; it is
#   NOT where the apiserver stops working. Anything from E to R is mode 2: the create or replace
#   exits 0 and the CRD is never Established. A budget derived from the flag value is therefore
#   nominally derived from a size that is already wedged.
#
#   UNIFORM ACROSS THE WINDOW, MEASURED: the same peer run probed 11 sizes between E and R, at
#   1,571,859  1,571,864  1,571,931  1,572,064  1,572,093  1,572,197  1,572,264  1,572,297
#   1,572,314  1,572,322  1,572,326 request-body bytes. 11 of 11 were WEDGED (accepted, and not
#   Established within 20 s). The target at 1,572,093 stayed un-Established for the whole watch window
#   with the probe CRD Established alongside it. The 476-byte window is therefore not a fuzzy boundary
#   where behaviour varies: accept-and-never-Established held for every probe inside it.
#
#   DELETABILITY INSIDE THE WINDOW IS NOT MEASURED, AND THIS RUN COULD NOT HAVE MEASURED IT. The
#   peer's cleanup replaces every probe with a tiny schema BEFORE deleting it, wedged or not (that
#   keeps cleanup from hanging). So no probe in the window was ever deleted as-is, and the recovery
#   step runs before the delete by construction: nothing in that run supports or contradicts "delete
#   hangs". The claim above that deleting the wedged CRD HUNG until it was replaced with a tiny schema
#   is ONE observation, by the session that wrote the first block, on ONE stack, not reproduced. To
#   get the answer, delete a CRD inside the window as-is, without the replace-with-tiny step first.
#   Not yet measured; do not read this as pending or expected.
#
# WALL 2 NOW MEASURES THE SHIPPED (STRIPPED) SCHEMA, NOT THE COMMITTED ONE. The table above, and the
# old figure of 800,000, are in COMMITTED-file bytes. But the CRD is compiled from the PUBLISHED chart,
# and release-oci strips `description` at build time (commit 1d898af, 2026-12-03, "release: strip
# schema descriptions at build time; wall 3 measures what ships (#1343)"). The previous figure
# PREDATES that strip, so wall 2 was budgeting against bytes that never reach etcd -- by about 3x.
# Wall 3 already measured the stripped copy; wall 2 now reuses that SAME copy (built by the vendored
# values_schema_strip.py in dep_free_archive_bytes), and the strip is not re-implemented.
#
# MEASURED 2026-12-07, end to end (the chain is committed -> ships -> CRD):
#     committed chart/values.schema.json, minified ............. 783,063   (64.4% is `description`)
#     description-stripped, minified (this gate's copy) ........ 278,664
#     PUBLISHED chart 0.3.759 values.schema.json ............... 269,274   (only 96 bytes of
#                                                                description left => release-oci DID strip)
#     LIVE CRD, two clusters, served version v0-3-754 .......... 248,928 bytes per served version
#                                                                (61 description keys, 13,758 bytes)
#   crdgen ratio live/published = 0.924. CAVEAT: the live CRD is v0-3-754 and the published chart is
#   0.3.759, different versions, so the ratio is approximate; it is below COMPILE_RATIO (0.96), which
#   is kept as the conservative figure. It also explains the 2026-11-13 wedge: per-served-version
#   sizes were ~600,000 then, so a third version breached the limit; at 248,928 it would take six.
#
# DERIVATION of the budget, in stripped-minified bytes, from the arithmetic documented above:
#     rows = 3     current + the transitional version core-provider adds before pruning (#484's
#                  contract, 2 rows) + ONE vacated version still inside its grace period -- exactly
#                  the third version that wedged 057 and got ten core-provider releases retracted.
#     per-version compiled ceiling = (APISERVER_LIMIT - VACUUM_BYTES) / rows
#                                  = (1_572_864 - 7_947) / 3 = 521_639
#     stripped-minified ceiling    = 521_639 / COMPILE_RATIO (0.96) = 543_374
#     explicit margin 10%          -> 489_036, rounded DOWN to 480_000
#   The 1_572_864 above is the etcd FLAG VALUE (exactly 1.5 MiB), not a measured threshold. The
#   measured ceilings are E = 1_571_855 (largest Established) and R = 1_572_331 (smallest refused),
#   a 476-byte mode-2 window (SECOND STACK, above; request-body bytes). THE BUDGET DOES NOT CHANGE:
#   re-derived under all three candidate ceilings, the same arithmetic as above (- VACUUM_BYTES, / 3
#   rows, / COMPILE_RATIO, x 0.90) gives
#       ceiling used                         /3 rows   /0.96    x0.90   vs MINIFIED_BUDGET 480_000
#       the flag 1_572_864                   521_639   543_374  489_036      +9_036
#       smallest REFUSED 1_572_331           521_461   543_189  488_870      +8_870
#       largest ESTABLISHED 1_571_855        521_303   543_024  488_721      +8_721
#   (x0.90 is truncated, as in the 489_036 above.) Choosing E over the flag lowers the pre-rounding
#   figure by 315 bytes, and the round-down to 480_000 absorbs it with 8_721 to spare. This is a
#   correction of WHICH number the derivation is anchored to, not of the number enforced. The two
#   units are not mixed: the ceilings are request-body bytes and are applied here to a per-version
#   compiled size exactly as the arithmetic above already did; that approximation is not new.
# The margin covers one-schema-shape measurement, the ratio being measured across two versions, and
# the 0.2% gap between APISERVER_LIMIT and the measured refusal (~1,570,000 body bytes). Headroom
# against the 2026-12-07 figure is 480,000 - 278,664 = +201,336 (a growth factor of 1.72, not the
# 2.9x that the 2-row arithmetic (~814,000) would permit; 2 rows was deliberately NOT used because it
# leaves no room for the failure that has actually occurred).
# CONSEQUENCE, intended: if the strip is ever removed from release-oci the gate measures the
# committed file (783,063) and REFUSES, which is correct -- that would put 3x the bytes in the CRD.
# Re-measure the chain above if crdgen, the strip script or the release workflow changes.
# RE-DERIVED 2026-12-24 FROM A LIVE INSTALLATION, with the status part split out. The constant above (x0.96, one number for the whole
# version) hid that a served version is TWO things: the compiled spec, which scales with this schema, and the status schema plus
# scaffolding, which does not. Measured on a live installation, compiled version v0-3-987 (JSON, minified):
#     spec 405,663   status 22,227   apiVersion 323   kind 324   metadata 17   rest 388   total 428,942
#     the unserved placeholder version: status 22,227 as well, spec 61, total 22,877   (VACUUM_BYTES)
# The status schema is a static file of core-provider (identical at 2.13.186 and 2.13.187, 21,255 bytes minified; 22,242 compiled by
# the same crdgen), copied by core-provider into EVERY version including the placeholder. It does not grow with this schema.
#   * spec ratio: the crdgen of the library core-provider uses, run on the published (description-stripped) schema of 14 versions,
#     0.3.952 to 0.3.1002: compiled spec / minified runs 0.8785 to 0.8868. The HIGHEST is used (0.8868). The tool's spec part is
#     1.2% LARGER than the live one for 0.3.987 (410,594 against 405,663), i.e. on the safe side.
#   * VERSION_FIXED_BYTES = 23,199 = the tool's version (433,793) minus its spec (410,594) for 0.3.987, with the real status schema.
#   * ceiling: the LOWEST measured one, 1,569,310 (the narrow accepted-but-never-established window above), with 3 rows
#     (current + the transitional version + one vacated version in its grace period):
#         (1,569,310 - 22,877) / 3 = 515,477 per version
#         (515,477 - 23,199) / 0.8868 = 555,118 minified       explicit margin 10% -> 499,606, rounded DOWN to 495,000
#     (the flag value 1,572,864 gives 556,453 and 500,808; the old whole-version ratio 0.920 / 0.924 measured live gives 504,271 / 502,088).
# PROVEN on a real API server (kind v1.36.4, default etcd limits, crdgen of the same library; the schema grown from the real one by
# cloning real component subtrees; status schema as core-provider's own): CRDs with ONE, TWO and THREE served versions plus the placeholder
#     shipped minified 495,000   3 versions = 1,394,791 bytes   Established; a small annotation change on all 3 accepted; back to 2 accepted; deleted
#     shipped minified 555,500   3 versions = 1,557,328 bytes   Established (this is the ceiling WITHOUT the margin)
#     shipped minified 575,000   3 versions = 1,603,633 bytes   REFUSED: etcdserver: request is too large (the control: the procedure can fail)
# What this does NOT show: a different Kubernetes or etcd, or one schema shape other than the real one grown by cloning. Re-measure if
# crdgen, core-provider's status schema (VERSION_FIXED_BYTES, VACUUM_BYTES) or the apiserver limits change.
# TWO ROWS, NOT THREE (core-provider's own answer, 2026-12-24): since 2.13.95 (#489) a version add drops the due versions in
# the SAME write and waits while one is inside its grace, so a CRD never carries more than the current row plus one new row.
# The only way to a third row is a version HELD by a reference (status.servedVersionsHeld); core-provider checks that BEFORE
# it writes and answers Ready=False/ServedVersionRefused, which continues by itself once the holder is gone. Its own limit is
# on the pair: old row + new row must stay under CORE_PROVIDER_ROW_LIMIT bytes of JSON (below etcd's 1,572,864); a pair over it
# answers Ready=False/CompositionCRDTooLarge and does NOT recover by itself, only a smaller schema does. So:
#     (CORE_PROVIDER_ROW_LIMIT - VACUUM_BYTES) / 2 = 688,561 per row compiled
#     (688,561 - VERSION_FIXED_BYTES) / COMPILE_SPEC_RATIO = 750,300 shipped-minified (the ceiling, no margin)
# 600,000 is 80% of that ceiling.
#
# MEASURED BASIS (2026-12-24, kind v1.36.4, core-provider 2.13.192 with its CRDs, a made-up chart whose schema is padded with real
# component subtrees; schema 599,980 shipped-minified; descriptions stripped as the release does):
#     one served row in the CRD ........................ 544,872 bytes at 599,980 and 761,484 at 849,990 (slope 0.866 per minified byte);
#                                                        the formula above predicts 555,279 at 600,000, so it is 1.9% on the safe side
#     A -> B at 600,000 ................................ B served and Ready in 12-13 s; the biggest CRD write sampled each second 1,091,567
#     a third version requested while the previous one is still in its removal period: it waits for that removal (437-439 s) and then
#         continues by itself; biggest CRD 1,113,725 bytes (two rows + placeholder) = 79.6% of 1,400,000. The same wait happens with a
#         19,992-byte schema, so the wait does not depend on size.
#     way back inside the removal period ............... served again at once (9-37 s), no wait
#     CONTROL 850,000 (two rows) ....................... Ready=False/CompositionCRDTooLarge, the old version keeps serving; core-provider's message
#         names the transitional write (1,549,646 bytes) against the 1,400,000 budget; it does NOT recover by itself; going back to a small
#         version repaired it in 17 s. The control can fail, so the pass at 600,000 means something.
#     per-version schema ConfigMap ..................... object 697,434 bytes at 599,980 (1.162 x the minified size), 66% of 1 MiB; 1 MiB would be
#         reached at about 902,000, above the pair limit, so wall 1 does not bind first
# Ceiling at this schema shape: 2 x (row + 1,258) + 24,162 <= 1,400,000 gives about 763,000 minified; the formula's 750,300 is the lower one.
#     a third row, through a held version (status.servedVersionsHeld): refused before it is written (Ready=False/ServedVersionRefused, the write
#         would have been 1,639,147 bytes against the 1,400,000 limit), the old version keeps serving, and the version continues by itself
#         once the version is no longer in use (495 s); at 19,992 bytes the same steps write a third row, so the refusal is about size.
# THE PAIR. The gate counts twice the NEW size (old row + new row). That is right as long as both versions were checked against the same
# budget, which they were: a pair of two versions that each passed stays under the limit.
# THE CONDITION. 600,000 applies only from core-provider 2.13.192 on (TWO_ROW_FLOOR): only from there is a third row refused before writing.
# Below it, or with the pinned version unreadable, the budget is 495,000 as before.
# NOT measured here: an application's status during that refusal, a different schema shape, a different Kubernetes or etcd. Re-measure if
# core-provider's limit, status schema or crdgen change.
CORE_PROVIDER_ROW_LIMIT = 1_400_000
WARN_FRACTION = 0.90   # from this fraction of ANY wall's limit the gate prints a ::warning:: (exit code unchanged)
FORMER_MINIFIED_BUDGET = 495_000    # the budget under core-provider before 2.13.192, and whenever the pinned version is unknown
TWO_ROW_MINIFIED_BUDGET = 600_000   # for core-provider >= TWO_ROW_FLOOR
TWO_ROW_FLOOR = (2, 13, 192)        # from this core-provider a third row is refused before it is written, so a CRD never carries more than two


def minified_budget(cp_version):
    """600,000 only when the pinned core-provider is known and at or above TWO_ROW_FLOOR; otherwise 495,000, as before."""
    return TWO_ROW_MINIFIED_BUDGET if cp_version is not None and cp_version >= TWO_ROW_FLOOR else FORMER_MINIFIED_BUDGET

# WALL 3 -- HELM'S OWN RELEASE SECRET, discovered the hard way on 2026-11-14. helm stores EVERY
# release revision in a Secret, and a Secret's data may not exceed 1 MiB DECODED. The release record
# embeds the whole chart, so this ceiling is about the PACKAGE, not the schema. Measured on 057:
#
#     rev 543  1,017,344   headroom +31,232
#     rev 545  1,025,764   headroom +22,812
#     rev 546  1,047,692   headroom    +884      <- deployed, 884 bytes from the ceiling
#     rev 547  REFUSED at chart 0.3.639: "data: Too long: may not be more than 1048576 bytes"
#     rev 547  543,348     headroom +505,228     <- after 0.3.640 stopped packaging the comments
#
# THIS IS A PROXY AND SAYS SO. The exact quantity is the length of base64(gzip(json(release))),
# which needs the rendered manifest and helm's own serialisation. I built that projection and
# CALIBRATED it: it reproduced rev 546's absolute size to +4.54%, and then mis-projected 0.3.640's
# record by +43% (predicted 775,693, actual 543,348), because excluded files leave the gzip stream
# entirely and the manifest shrank too. So the projection is not trustworthy in the mode it would
# be used, and this budget is set from DIRECT ANCHORS instead, with no model:
#
#     published 0.3.638  archive 558,624  ->  record 1,047,692  (+884)       the near miss
#     published 0.3.640  archive 287,648  ->  record   543,348  (+505,228)   measured safe
#     vendored-dependency offset 40,279, measured as published-0.3.640 minus a dep-free build of
#     the same content; a dep-free local build of that content is 247,369
#
# We measure the DEP-FREE archive because a checkout has no chart/charts/ -- the release workflow
# resolves dependencies at package time -- so the dep-free size is the quantity CI can measure
# exactly. The budget sits between the two anchors, nearer the safe end. The near-miss anchor's
# dep-free equivalent is 518,345; the safe one's is 247,369.
#
# RE-MEASURE, DO NOT TRUST THIS FOREVER: the offset is a property of core-provider's chart and will
# drift when that chart grows. And the live release record must still be READ after each roll --
# this wall is what stops a tag being cut, not evidence about a cluster.
ARCHIVE_BUDGET = 350_000
RELEASE_SECRET_LIMIT = 1_048_576
VENDORED_DEP_OFFSET = 40_279

# WHAT SHIPS IS NOT WHAT IS COMMITTED. The release workflow passes `values_schema_strip: description,title`
# to the org's release-oci.yaml, which rewrites chart/values.schema.json WITHOUT those keys between
# the version substitutions and `helm package`. The committed file keeps its descriptions (strip at
# BUILD time, keep the source documented), so wall 3 must measure a STRIPPED COPY or it budgets
# against bytes that never reach the registry.
#
# MEASURED 2026-12-02 on main: dep-free archive 342,001 -> 191,706 (1.78x, NOT the ~7x the gzipped
# schema FILE shrinks by: the archive also holds templates, values and Chart.yaml).
#
# The set of keys is READ from the release workflow rather than hard-coded here, so the gate cannot
# drift from what ships: remove the input there and this gate measures the unstripped file again.
# An unreadable workflow means NO strip, the conservative direction (a larger archive, never a
# flattering one).
RELEASE_WORKFLOW = ".github/workflows/release-oci.yaml"
STRIP_INPUT = "values_schema_strip"

# THE STRIP IS NOT RE-IMPLEMENTED HERE. The release step runs krateo-platformops/.github's
# values_schema_strip.py, and this repo VENDORS that exact file (fetched at the pinned ref, byte for
# byte) and runs it on the measurement copy, so wall 3 measures what the release produces. It is
# schema-aware: property NAMES survive (this schema really has two properties called `description`,
# under defaultAlerts, and `required` names them) and default/const/enum/examples data is untouched.
#
# THE RULE THAT MAKES THE DRIFT CHECK MEAN SOMETHING: the vendored file and the `uses:` pin in
# release-oci.yaml come from the SAME ref. At 3.7.0 (97f35327) the strip ran as an inline `run:`
# block and no script was executed; at b11a7940 the script existed but the inline block was still
# live. Vendoring from either while pinning the other diffs against a file nobody runs -- a drift
# check that is green by construction. Only at 3.8.0 is the script what executes. So three things
# must agree, and the gate refuses unless they do:
#   1. VENDORED_STRIP_REF equals the SHA in the release-oci.yaml `uses:` line,
#   2. the vendored file's sha256 equals VENDORED_STRIP_SHA256 (recorded from that ref),
#   3. with --check-upstream, the vendored file equals the file AT that ref on GitHub.
# To move the pin: change the `uses:` SHA, re-fetch the script from that SAME ref, update both
# constants below.
VENDORED_STRIP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "actions",
                                  "values-schema-strip", "values_schema_strip.py")
VENDORED_STRIP_REF = "77df15f9884ffc0a7fc04a54b640df5f33d098c0"   # tag 3.24.0
VENDORED_STRIP_SHA256 = "52652226aa95e7c580f74867d47be011fd178ee18b1ea94263e480278b8493af"
UPSTREAM_STRIP_URL = ("https://raw.githubusercontent.com/krateo-platformops/.github/%s/"
                      ".github/actions/values-schema-strip/values_schema_strip.py")


def _sha256(b):
    import hashlib
    return hashlib.sha256(b).hexdigest()


def pinned_release_ref(path=RELEASE_WORKFLOW):
    """The commit SHA the release-oci.yaml `uses:` line pins, or None."""
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return None
    m = re.search(r"uses:\s*krateo-platformops/\.github/\.github/workflows/release-oci\.yaml@([0-9a-f]{40})", text)
    return m.group(1) if m else None


def vendor_problems(vendored_path=VENDORED_STRIP_PATH, workflow=RELEASE_WORKFLOW,
                    ref=VENDORED_STRIP_REF, sha=VENDORED_STRIP_SHA256, upstream=None):
    """Reasons the vendored strip script cannot be trusted; [] means it is the file the release runs.
    `upstream` is the bytes fetched at `ref`, or None to skip arm 3 (offline)."""
    probs = []
    try:
        data = open(vendored_path, "rb").read()
    except OSError as exc:
        return ["vendored strip script unreadable: %s" % exc]
    if pinned_release_ref(workflow) != ref:
        probs.append("release-oci.yaml pins %s but the script was vendored from %s: different refs, "
                     "so the drift check would diff a file the release does not run"
                     % (pinned_release_ref(workflow), ref))
    if _sha256(data) != sha:
        probs.append("vendored script sha256 %s != recorded %s (edited locally, or re-fetched from "
                     "another ref without updating the constants)" % (_sha256(data), sha))
    if upstream is not None and upstream != data:
        probs.append("vendored script differs from upstream at %s" % ref)
    return probs


def fetch_upstream(ref=VENDORED_STRIP_REF):
    import urllib.request
    with urllib.request.urlopen(UPSTREAM_STRIP_URL % ref, timeout=30) as r:
        return r.read()


def shipped_strip_keys(path=RELEASE_WORKFLOW):
    """The keys the release workflow strips, as a frozenset; empty when it strips nothing or cannot be read."""
    try:
        import yaml
        doc = yaml.safe_load(open(path, encoding="utf-8").read()) or {}
    except Exception:
        return frozenset()
    keys = set()
    for job in (doc.get("jobs") or {}).values():
        raw = ((job or {}).get("with") or {}).get(STRIP_INPUT)
        if isinstance(raw, str):
            keys |= {k.strip() for k in raw.split(",") if k.strip()}
    return frozenset(keys)


def prepare_schema_copy(chart_dir, keys, script=VENDORED_STRIP_PATH):
    """Strip `keys` from <chart_dir>/values.schema.json IN PLACE by running the vendored release
    script exactly as release-oci does (`python3 -I <script> <file> <keys>`). Only ever call this on
    a COPY: the committed schema must keep its descriptions. Returns bytes after, or None if no keys."""
    if not keys:
        return None
    p = os.path.join(chart_dir, "values.schema.json")
    r = subprocess.run([sys.executable, "-I", os.path.abspath(script), p, ",".join(sorted(keys))],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise ValueError("strip script exited %d: %s" % (r.returncode, (r.stdout + r.stderr).strip()[:300]))
    return os.path.getsize(p)


def projected(minified_bytes: int) -> int:
    """Compiled size of ONE served CRD version, from the minified schema size."""
    return int(minified_bytes * COMPILE_SPEC_RATIO) + VERSION_FIXED_BYTES


def crd_bytes(per_version: int, n_served: int) -> int:
    return VACUUM_BYTES + per_version * n_served


def parse_version(s):
    """(major, minor, patch) from a version string, or None when it is not a plain triple."""
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", str(s or "").strip())
    return tuple(int(g) for g in m.groups()) if m else None


def core_provider_version(text=None):
    """The PINNED core-provider version from chart/Chart.yaml, or None if unreadable.

    WALL 1's mode depends on this, so an unreadable or non-triple version must NOT be read as
    "compaction is on" -- that is the reassuring reading, and it would hand back a wall that is
    actually standing. None means "fall back to the on-disk check", which is the safe direction.
    """
    if text is None:
        try:
            text = open(CHART_YAML, encoding="utf-8").read()
        except OSError:
            return None
    try:
        import yaml
        doc = yaml.safe_load(text) or {}
    except Exception:
        return None
    for d in (doc.get("dependencies") or []):
        if d.get("name") == "core-provider":
            return parse_version(d.get("version"))
    return None


def compaction_active(cp_version):
    """True only when the PINNED core-provider is at or above the #485 floor."""
    return cp_version is not None and cp_version >= COMPACT_CONFIGMAP_FLOOR


def warnings_for(walls):
    """`::warning::` lines for every wall at or above WARN_FRACTION of its limit but not over it.
    `walls` is a list of (name, value, limit, what). Over the limit is an error elsewhere, not a warning here."""
    out = []
    for name, value, limit, what in walls:
        if value is None or limit <= 0:
            continue
        if WARN_FRACTION * limit <= value <= limit:
            out.append("::warning::check-schema-size-budget: %s is at %.1f%% of its limit: %s is %s of %s, %s left. %s"
                       % (name, 100.0 * value / limit, what, f"{value:,}", f"{limit:,}", f"{limit - value:,}",
                          "Plan the next size before the next addition, not after the first refusal."))
    return out


def verdict(disk_bytes: int, minified_bytes: int, baseline: int = None,
            cp_version=None, archive_bytes=None, stripped=()):
    """(ok, lines) -- pure, so the self-test exercises it without a file or a cluster."""
    per = projected(minified_bytes)
    compact = compaction_active(cp_version)
    budget = minified_budget(cp_version)
    lines = []

    # ---- WALL 1: which quantity the per-version ConfigMap actually holds ----
    if compact:
        ok_wall1 = minified_bytes <= CONFIGMAP_LIMIT
        lines += [
            "WALL 1  the per-version schema ConfigMap — COMPACT, because core-provider %s >= %s"
            % (".".join(map(str, cp_version)), ".".join(map(str, COMPACT_CONFIGMAP_FLOOR))),
            "  stored quantity is the MINIFIED SHIPPED schema (core-provider reads the published, "
            "stripped chart): %s bytes" % f"{minified_bytes:,}",
            "  hard limit %s   headroom %s"
            % (f"{CONFIGMAP_LIMIT:,}", f"{CONFIGMAP_LIMIT - minified_bytes:+,}"),
            "  (on disk %s — NOT the binding quantity while compaction is on)" % f"{disk_bytes:,}",
        ]
    else:
        # THE RATCHET RETIRES WITH THIS MODE, and that is the point of tying wall 1 to the pin.
        # The ratchet existed because the schema was already over the hard limit and the only
        # remedy was upstream (#485), so a permanently-red absolute check would have taught people
        # to ignore it. The remedy has SHIPPED. So if compaction is off while this file is over the
        # hard limit, that is now a REFUSAL with an actionable fix -- keep core-provider at or above
        # the floor -- and not a "you did not make it worse" pass. A downgrade must re-raise the
        # wall loudly; absorbing it into the ratchet is exactly the silent invalidation this tie
        # exists to prevent.
        if disk_bytes > CONFIGMAP_LIMIT:
            ok_wall1 = False
        else:
            ok_wall1 = disk_bytes <= BUDGET_BYTES
        why = ("core-provider is pinned %s, BELOW the #485 floor %s"
               % (".".join(map(str, cp_version)) if cp_version else "unreadable",
                  ".".join(map(str, COMPACT_CONFIGMAP_FLOOR))))
        lines += [
            "WALL 1  the per-version schema ConfigMap — PRETTY-PRINTED, because %s" % why,
            "  stored quantity is this file ON DISK: %s bytes" % f"{disk_bytes:,}",
            "  hard limit %s   headroom %s   budget %s"
            % (f"{CONFIGMAP_LIMIT:,}", f"{CONFIGMAP_LIMIT - disk_bytes:+,}", f"{BUDGET_BYTES:,}")
            + ("" if baseline is None else "   merge target %s (%s)"
               % (f"{baseline:,}", f"{disk_bytes - baseline:+,}")),
        ]

    # ---- WALL 2: the CRD object / etcd request ----
    lines += [
        "WALL 2  the CRD object / etcd request, measured on the schema AS SHIPPED (descriptions and titles stripped)",
        "  shipped minified %s -> compiled per served version ~%s (x%s + %s)"
        % (f"{minified_bytes:,}", f"{per:,}", COMPILE_SPEC_RATIO, f"{VERSION_FIXED_BYTES:,}"),
        "  shipped-minified budget %s (%s)   headroom %s"
        % (f"{budget:,}", ("core-provider >= %s: two served versions" % ".".join(map(str, TWO_ROW_FLOOR)))
           if budget == TWO_ROW_MINIFIED_BUDGET else ("core-provider below %s or unknown: the former budget" % ".".join(map(str, TWO_ROW_FLOOR))),
           f"{budget - minified_bytes:+,}"),
    ]
    for n in (1, 2, 3):
        tot = crd_bytes(per, n)
        lines.append("    at %d served version(s): %9s" % (n, f"{tot:,}")
                     + ("" if tot <= APISERVER_LIMIT else "  <-- over the apiserver limit"))
    lines.append("  etcd limit %s. Since core-provider 2.13.95 the CRD carries the current row plus ONE new row (the 2 row line); "
                 "the 3 row line is shown for reference only: a third row can exist only through a held version, and core-provider "
                 "refuses that BEFORE writing (Ready=False/ServedVersionRefused)." % f"{APISERVER_LIMIT:,}")
    pair = crd_bytes(per, 2)
    lines.append("  core-provider's own limit: old row + new row (+ placeholder) %s of %s%s"
                 % (f"{pair:,}", f"{CORE_PROVIDER_ROW_LIMIT:,}",
                    "" if pair <= CORE_PROVIDER_ROW_LIMIT else "  <-- CompositionCRDTooLarge, which does NOT recover by itself"))
    ok_mini = minified_bytes <= budget and pair <= CORE_PROVIDER_ROW_LIMIT

    # ---- WALL 3: helm's own release Secret, via the dep-free packaged archive ----
    if archive_bytes is None:
        # NOT MEASURED IS NOT A PASS. An earlier draft of this returned ok while printing "not a
        # pass", which is the same contradiction as a gate that cannot fail: the line said one
        # thing and the exit code said another, and the exit code is what CI reads.
        ok_arch = False
        lines += ["WALL 3  helm's release Secret — NOT MEASURED. This is a REFUSAL, not a skip: "
                  "`helm package` must run for this wall to mean anything, and an unmeasured wall "
                  "reads exactly like a safe one."]
    else:
        ok_arch = archive_bytes <= ARCHIVE_BUDGET
        lines += [
            "WALL 3  helm's release Secret (every revision is stored in one; 1 MiB DECODED)",
            "  dep-free packaged archive: %s bytes   budget %s   headroom %s"
            % (f"{archive_bytes:,}", f"{ARCHIVE_BUDGET:,}", f"{ARCHIVE_BUDGET - archive_bytes:+,}"),
            ("  measured on a COPY with `%s` stripped from the schema, as release-oci ships it "
             "(the committed file is untouched)" % ",".join(sorted(stripped))) if stripped else
            "  measured on the schema AS COMMITTED: the release workflow strips nothing, so this "
            "is what ships",
            "  + measured vendored-dependency offset %s -> published archive ~%s"
            % (f"{VENDORED_DEP_OFFSET:,}", f"{archive_bytes + VENDORED_DEP_OFFSET:,}"),
            "  ANCHORS (measured, not modelled): published 558,624 -> record 1,047,692 (+884, the "
            "near miss); published 287,648 -> record 543,348 (+505,228, safe)",
        ]

    walls = [("wall 1 (schema ConfigMap)", minified_bytes if compact else disk_bytes,
              CONFIGMAP_LIMIT if compact else BUDGET_BYTES, "the stored schema"),
             ("wall 2 (CRD rows)", minified_bytes, budget, "the shipped-minified schema"),
             ("wall 2 (core-provider's pair limit)", pair, CORE_PROVIDER_ROW_LIMIT, "old row + new row")]
    if archive_bytes is not None:
        walls.append(("wall 3 (helm release Secret, dep-free archive)", archive_bytes, ARCHIVE_BUDGET, "the packaged archive"))
    lines += warnings_for(walls)
    return (ok_wall1 and ok_mini and ok_arch), lines


def count_key(node, key):
    """How many dict keys named `key` remain anywhere in `node` (informational; data such as
    defaults legitimately keeps some, by the vendored script's design)."""
    if isinstance(node, dict):
        return sum((1 if k == key else 0) + count_key(v, key) for k, v in node.items())
    if isinstance(node, list):
        return sum(count_key(x, key) for x in node)
    return 0


def dep_free_archive_bytes(strip=None, shipped=None, comments=False):
    """Bytes of `helm package` on a dependency-free copy of the chart, or (None, reason).

    WHY DEP-FREE. A checkout has no chart/charts/ -- the release workflow resolves dependencies at
    package time -- so a dep-free package is the quantity CI can measure EXACTLY, with no registry
    access and no network. The published archive is this plus a measured offset
    (VENDORED_DEP_OFFSET), and the constant is documented next to the anchors so it can be
    re-measured when core-provider's chart grows.

    WHY NOT PROJECT THE RELEASE RECORD DIRECTLY. Measured: that projection reproduced an absolute
    record size to +4.54% and mis-projected a DELTA by +43%. A proxy whose error is known and
    bounded beats a model whose error is known to be large.

    `strip` is the set of schema keys the release workflow removes (default: read from it). The
    removal happens in the temporary COPY only.

    `shipped`, if a dict, is filled with the SAME stripped copy's schema (walls 1 and 2 measure it
    too): keys `minified` (bytes, compact JSON), `description_keys` (remaining). It is filled BEFORE
    helm is needed, so a missing helm refuses wall 3 without hiding the schema measurement.
    """
    if strip is None:
        strip = shipped_strip_keys()
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="sizebudget-")
    try:
        dst = os.path.join(tmp, "chart")
        shutil.copytree("chart", dst)
        try:
            prepare_schema_copy(dst, strip)
            if shipped is not None:
                with open(os.path.join(dst, "values.schema.json"), encoding="utf-8") as fh:
                    sdoc = json.load(fh)
                shipped["minified"] = len(json.dumps(sdoc, separators=(",", ":")).encode())
                shipped["description_keys"] = count_key(sdoc, "description")
        except (OSError, ValueError) as exc:
            return None, "could not strip the measurement copy: %s" % exc
        # Helm's template comments go out as well when the release says so: measured is what ships.
        if comments:
            try:
                packaged_chart.strip_comments(dst)
            except (OSError, ValueError) as exc:
                return None, "could not empty the template comments of the measurement copy: %s" % exc
        if shutil.which("helm") is None:
            return None, ("helm is not on PATH, so wall 3 could not be measured. This is a REFUSAL, "
                          "not a skip: an unmeasured wall reads exactly like a safe one.")
        try:
            import yaml
            cy = os.path.join(dst, "Chart.yaml")
            doc = yaml.safe_load(open(cy, encoding="utf-8").read()) or {}
            doc.pop("dependencies", None)
            # CHART_VERSION is a placeholder the release workflow fills; helm package rejects it.
            for k in ("version", "appVersion"):
                if str(doc.get(k)) == "CHART_VERSION":
                    doc[k] = "9.9.9"
            open(cy, "w", encoding="utf-8").write(yaml.safe_dump(doc, default_flow_style=False,
                                                                sort_keys=False))
        except Exception as exc:
            return None, "could not prepare the measurement copy: %s" % exc
        out = os.path.join(tmp, "dist")
        os.makedirs(out, exist_ok=True)
        r = subprocess.run(["helm", "package", dst, "-d", out],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return None, "helm package failed: %s" % (r.stderr or r.stdout).strip()[:300]
        tgz = [f for f in os.listdir(out) if f.endswith(".tgz")]
        if len(tgz) != 1:
            return None, "expected one .tgz, got %d" % len(tgz)
        return os.path.getsize(os.path.join(out, tgz[0])), None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def baseline_disk_bytes():
    """On-disk size of the schema at the merge target, or None if it cannot be read.

    A RATCHET rather than an absolute gate for wall 1, deliberately. main is ALREADY over the 1 MiB
    ConfigMap limit (1,060,819 against 1,048,576 on 2026-11-13), because the schema crossed it at
    tag 0.3.634 and nobody had an instrument that would have said so. An absolute check would
    therefore be red on every pull request from the day it merged, and a permanently red check is one
    people learn to ignore -- the failure mode every other suite in this directory warns about.

    So while main is over the limit this check refuses a change that makes it WORSE, and reports the
    absolute overage loudly on every run. The remedy is core-provider #485, which stores the
    per-version ConfigMap as compact JSON; once a core-provider carrying it is pinned, DELETE the
    wall 1 check entirely and keep MINIFIED_BUDGET, which is the durable one.
    """
    import subprocess
    for ref in ("origin/main", "main"):
        out = subprocess.run(["git", "show", f"{ref}:{SCHEMA}"], capture_output=True)
        if out.returncode == 0 and out.stdout:
            return len(out.stdout)
    return None


def self_test() -> int:
    """The instrument must detect something: every wall, both directions, and the measured history."""
    bad = 0
    ON, BELOW = (2, 13, 95), (2, 13, 82)
    TWO, PRE = TWO_ROW_FLOOR, (2, 13, 191)   # the first core-provider with two rows, and the one just below it
    SAFE_ARCH = 247_364          # measured: the dep-free archive of main on 2026-11-14

    def case(label, want, **kw):
        nonlocal bad
        a = dict(disk_bytes=900_000, minified_bytes=300_000, baseline=None,
                 cp_version=ON, archive_bytes=SAFE_ARCH)
        a.update(kw)
        got, _ = verdict(**a)
        if got != want:
            bad += 1
        print("  %s %-58s ok=%-5s (wanted %s)" % ("ok " if got == want else "FAIL", label, got, want))

    # ---- WALL 1, compaction ON: the MINIFIED size binds and the on-disk size does not ----
    case("compaction ON: minified comfortably under the ConfigMap limit", True)
    case("compaction ON: on-disk OVER the hard limit is NOT binding", True,
         disk_bytes=CONFIGMAP_LIMIT + 50_000)
    case("compaction ON: on-disk over the OLD budget is NOT binding", True,
         disk_bytes=BUDGET_BYTES + 1)
    case("compaction ON: minified over the ConfigMap limit is refused", False,
         minified_bytes=CONFIGMAP_LIMIT + 1)

    # ---- WALL 1, compaction OFF: the on-disk size binds again, and the ratchet is RETIRED ----
    # This is the whole point of tying wall 1 to the pin. Before, an overage with the merge target
    # also over the limit RATCHETED to a pass, because no remedy existed. The remedy shipped, so a
    # downgrade must now be refused outright rather than absorbed.
    case("DOWNGRADE below the floor, on-disk over the limit: refused", False,
         cp_version=BELOW, disk_bytes=1_060_819, baseline=1_060_819)
    case("DOWNGRADE, and the ratchet no longer rescues an unchanged size", False,
         cp_version=BELOW, disk_bytes=1_060_819, baseline=1_060_819)
    case("one patch BELOW the floor is still off", False,
         cp_version=(2, 13, 94), disk_bytes=1_060_819)
    case("the floor itself is on", True, cp_version=(2, 13, 95), disk_bytes=1_060_819)
    case("above the floor is on", True, cp_version=(2, 13, 96), disk_bytes=1_060_819)
    case("UNREADABLE pin is treated as OFF, not as on", False,
         cp_version=None, disk_bytes=1_060_819)
    case("compaction OFF but on-disk within budget: passes", True,
         cp_version=BELOW, disk_bytes=900_000)

    # ---- WALL 2: unchanged, and still the durable one ----
    case("two-row budget: 600,000 passes with the floor 2.13.192", True, minified_bytes=600_000, cp_version=TWO)
    case("two-row budget: 600,001 is refused with the floor 2.13.192", False, minified_bytes=600_001, cp_version=TWO)
    case("two-row budget: 600,000 passes above the floor", True, minified_bytes=600_000, cp_version=(2, 13, 193))
    case("600,000 is REFUSED with 2.13.191", False, minified_bytes=600_000, cp_version=PRE)
    case("600,000 is REFUSED with an unknown core-provider", False, minified_bytes=600_000, cp_version=None)
    case("former budget: 495,000 passes with 2.13.192", True, minified_bytes=495_000, cp_version=TWO)
    case("former budget: 495,000 passes with 2.13.191", True, minified_bytes=495_000, cp_version=PRE)
    case("former budget: 495,000 passes with an unknown core-provider", True, minified_bytes=495_000, cp_version=None)
    case("former budget: 495,001 is refused with 2.13.191", False, minified_bytes=495_001, cp_version=PRE)
    case("former budget: 495,001 is refused with an unknown core-provider", False, minified_bytes=495_001, cp_version=None)
    case("former budget: 495,001 passes with 2.13.192 (the two-row budget applies)", True, minified_bytes=495_001, cp_version=TWO)
    case("the old budget figure 480,000 still passes", True, minified_bytes=480_000)
    # the three-version CRD at the budget must stay under the lowest measured ceiling, with room (the margin the budget rests on)
    # the budget on TWO rows must stay under core-provider's own pair limit with room, and that limit under etcd's
    assert crd_bytes(projected(TWO_ROW_MINIFIED_BUDGET), 2) <= CORE_PROVIDER_ROW_LIMIT * 0.85, "the budget would leave less than 15% to core-provider's pair limit"
    assert crd_bytes(projected(TWO_ROW_MINIFIED_BUDGET + 1), 2) < CORE_PROVIDER_ROW_LIMIT, "the budget plus one byte must not itself be what core-provider refuses"
    assert CORE_PROVIDER_ROW_LIMIT < APISERVER_LIMIT, "core-provider's own limit must sit under etcd's"

    # ---- the WARNING at 90% of EVERY wall: just below it silent, at it loud, over it an error and no warning; exit code unchanged ----
    def warns(label, want, wall, **kw):
        nonlocal bad
        a = dict(disk_bytes=900_000, minified_bytes=300_000, baseline=None, cp_version=ON, archive_bytes=SAFE_ARCH)
        a.update(kw)
        ok, ls = verdict(**a)
        got = [l for l in ls if l.startswith("::warning::") and wall in l]
        fired = len(got) > 0
        if fired != want:
            bad += 1
        print("  %s %-58s warning=%-5s (wanted %s)" % ("ok " if fired == want else "FAIL", label, fired, want))
        return ok
    W2 = 540_000   # 90% of 600,000, written out so that moving WARN_FRACTION or the budget fails here
    warns("wall 2: one byte below 90%% of the budget (%s): silent" % f"{W2 - 1:,}", False, "wall 2 (CRD rows)", minified_bytes=W2 - 1, cp_version=TWO)
    if not warns("wall 2: at 90%% of the budget (%s): warns, still passes" % f"{W2:,}", True, "wall 2 (CRD rows)", minified_bytes=W2, cp_version=TWO):
        bad += 1; print("  FAIL a warning must not change the exit code (wall 2)")
    warns("wall 2: over the budget: an error, not a warning", False, "wall 2 (CRD rows)", minified_bytes=TWO_ROW_MINIFIED_BUDGET + 1, cp_version=TWO)
    W3 = 315_000   # 90% of 350,000, written out
    warns("wall 3: one byte below 90%% of the archive budget (%s): silent" % f"{W3 - 1:,}", False, "wall 3", archive_bytes=W3 - 1)
    if not warns("wall 3: at 90%% of the archive budget (%s): warns, still passes" % f"{W3:,}", True, "wall 3", archive_bytes=W3):
        bad += 1; print("  FAIL a warning must not change the exit code (wall 3)")
    warns("wall 3: over the archive budget: an error, not a warning", False, "wall 3", archive_bytes=ARCHIVE_BUDGET + 1)
    W1 = 943_719   # the first whole byte at or above 90% of 1,048,576 (943,718.4), written out
    warns("wall 1 (compact ConfigMap): at 90% of 1 MiB warns", True, "wall 1", minified_bytes=W1)
    warns("wall 1 (compact ConfigMap): one byte below 90%: silent", False, "wall 1", minified_bytes=W1 - 1)
    m_pair = 700_000   # pair 1,3xx,xxx: above 90% (1,260,000) of core-provider's 1,400,000 and still below it
    warns("pair limit: above 90% of core-provider's own limit warns", True, "pair limit", minified_bytes=max(m_pair, 0))
    # a warning line carries the size and what is left
    _, ls = verdict(disk_bytes=900_000, minified_bytes=W2, cp_version=TWO, archive_bytes=SAFE_ARCH)
    wl = [l for l in ls if l.startswith("::warning::")]
    if not (wl and f"{W2:,}" in wl[0] and f"{TWO_ROW_MINIFIED_BUDGET - W2:,}" in wl[0]):
        bad += 1; print("  FAIL the warning must name the size and what is left: %r" % wl)
    else:
        print("  ok  the warning names the size and what is left")

    # ---- WALL 3: the release Secret ----
    case("archive under the budget passes", True, archive_bytes=ARCHIVE_BUDGET - 1)
    case("archive over the budget is refused", False, archive_bytes=ARCHIVE_BUDGET + 1)
    case("archive NOT MEASURED is refused, not skipped", False, archive_bytes=None)
    case("the 0.3.638 near-miss archive would have been refused", False,
         archive_bytes=558_624 - VENDORED_DEP_OFFSET)
    case("the 0.3.640 safe archive passes", True,
         archive_bytes=287_648 - VENDORED_DEP_OFFSET)

    # ---- the measured ConfigMap history. These are facts about the PRE-#485 regime and are kept
    # because they are what calibrated the hard limit in the first place.
    for tag, disk, fits in (("0.3.632", 1_038_979, True), ("0.3.633", 1_041_058, True),
                            ("0.3.634", 1_049_383, False), ("0.3.637", 1_060_819, False)):
        got = disk <= CONFIGMAP_LIMIT
        if got != fits:
            print("  FAIL %s: hard-limit verdict %s, the cluster says %s" % (tag, got, fits))
            bad += 1
        else:
            print("  ok  %-9s %s vs %s -> %s, matching the cluster (pre-#485 regime)"
                  % (tag, f"{disk:,}", f"{CONFIGMAP_LIMIT:,}", "fits" if got else "exceeds"))

    two, three = crd_bytes(601_964, 2), crd_bytes(601_964, 3)
    if not (two <= APISERVER_LIMIT < three):
        print("  FAIL wall 2 does not reproduce: 2x=%s 3x=%s" % (f"{two:,}", f"{three:,}"))
        bad += 1
    else:
        print("  ok  wall 2 reproduces: 2 served=%s fits, 3 served=%s does not"
              % (f"{two:,}", f"{three:,}"))

    # version parsing, since wall 1's mode hangs off it
    for s, want in (("2.13.95", (2, 13, 95)), ("2.13.100", (2, 13, 100)), ("2.13", None),
                    ("2.13.95-rc1", None), ("", None), (None, None)):
        got = parse_version(s)
        if got != want:
            print("  FAIL parse_version(%r) = %r, wanted %r" % (s, got, want)); bad += 1
        else:
            print("  ok  parse_version(%-12r) -> %r" % (s, got))

    # and that a Chart.yaml is read for the RIGHT dependency
    y = ("dependencies:\n- name: other\n  version: 9.9.9\n"
         "- name: core-provider\n  version: 2.13.95\n")
    got = core_provider_version(y)
    if got != (2, 13, 95):
        print("  FAIL core_provider_version picked %r from a two-dependency Chart.yaml" % (got,)); bad += 1
    else:
        print("  ok  core_provider_version picks core-provider, not the first dependency")
    if core_provider_version("dependencies:\n- name: other\n  version: 1.0.0\n") is not None:
        print("  FAIL core_provider_version returned something when core-provider is absent"); bad += 1
    else:
        print("  ok  core_provider_version returns None when core-provider is absent (-> OFF)")

    # ---- WALL 3 measures what SHIPS: the strip is applied to a COPY, and the falsifier proves it ----
    import shutil
    import tempfile
    schema = {
        "description": "root prose " * 50,
        "properties": {
            "description": {"type": "string", "description": "a property NAMED description"},
            "a": {"type": "object", "description": "x" * 400, "default": {"description": "data"},
                  "items": {"description": "y" * 300, "type": "string"},
                  "allOf": [{"description": "z" * 300}]},
        },
        "$defs": {"d": {"description": "w" * 300, "type": "string"}},
        "required": ["description"],
    }
    # The traversal itself is upstream's, and is pinned by upstream's own suites (a `if k in keys:`
    # mutation is caught there by name: "a property NAMED `description` survives, and `required`
    # still resolves"). What is checked HERE is that the vendored script is wired in and does it.
    _t = tempfile.mkdtemp(prefix="sizebudget-strip-")
    try:
        _d = os.path.join(_t, "c")
        os.makedirs(_d)
        open(os.path.join(_d, "values.schema.json"), "w").write(json.dumps(schema, indent=2) + "\n")
        prepare_schema_copy(_d, frozenset({"description"}))
        out = json.load(open(os.path.join(_d, "values.schema.json")))
    finally:
        shutil.rmtree(_t, ignore_errors=True)
    checks = (
        ("root description removed", "description" not in out),
        ("nested, items, allOf and $defs descriptions removed",
         "description" not in out["properties"]["a"] and
         "description" not in out["properties"]["a"]["items"] and
         "description" not in out["properties"]["a"]["allOf"][0] and
         "description" not in out["$defs"]["d"]),
        ("a PROPERTY named description is kept and `required` still resolves",
         "description" in out["properties"] and "description" not in out["properties"]["description"]
         and out["required"] == ["description"]),
        ("instance data under default is untouched",
         out["properties"]["a"]["default"] == {"description": "data"}),
    )
    for label, good in checks:
        if not good:
            bad += 1
        print("  %s vendored strip: %s" % ("ok " if good else "FAIL", label))

    # ---- the vendor/pin drift check, with a falsifier for each arm ----
    good_probs = vendor_problems()
    if good_probs:
        bad += 1
    print("  %s the vendored script, the pin and the recorded sha agree: %s"
          % ("ok " if not good_probs else "FAIL", good_probs or "no problems"))
    _t = tempfile.mkdtemp(prefix="sizebudget-drift-")
    try:
        data = open(VENDORED_STRIP_PATH, "rb").read()
        tampered = os.path.join(_t, "v.py")
        open(tampered, "wb").write(data + b"# edited\n")
        other = os.path.join(_t, "w.yaml")
        open(other, "w").write("uses: krateo-platformops/.github/.github/workflows/release-oci.yaml@"
                               + "0" * 40 + " # x\n")
        for label, probs in (
                ("FALSIFIER: an edited vendored file is refused", vendor_problems(vendored_path=tampered)),
                ("FALSIFIER: a pin at a DIFFERENT ref than the vendored file is refused",
                 vendor_problems(workflow=other)),
                ("FALSIFIER: an upstream that differs is refused", vendor_problems(upstream=data + b"x")),
                ("an identical upstream is accepted", vendor_problems(upstream=data))):
            good = bool(probs) if label.startswith("FALSIFIER") else not probs
            if not good:
                bad += 1
            print("  %s %s" % ("ok " if good else "FAIL", label))
    finally:
        shutil.rmtree(_t, ignore_errors=True)

    tmp = tempfile.mkdtemp(prefix="sizebudget-selftest-")
    try:
        d = os.path.join(tmp, "chart")
        os.makedirs(d)
        open(os.path.join(d, "values.schema.json"), "w").write(json.dumps(schema, indent=2) + "\n")
        before = open(os.path.join(d, "values.schema.json"), "rb").read()
        d2 = os.path.join(tmp, "copy")
        shutil.copytree(d, d2)
        n = prepare_schema_copy(d2, frozenset({"description"}))
        after = open(os.path.join(d2, "values.schema.json"), "rb").read()
        orig = open(os.path.join(d, "values.schema.json"), "rb").read()
        # FALSIFIER: if the strip were not applied the copy would be as large as the source.
        for label, good in (
                ("FALSIFIER: the stripped copy is SMALLER than the source (%d -> %d)" % (len(before), len(after)),
                 len(after) < len(before) and n == len(after)),
                ("the SOURCE file is byte-identical after measuring (descriptions kept)", orig == before),
                ("no keys -> prepare_schema_copy touches nothing",
                 prepare_schema_copy(d, frozenset()) is None and
                 open(os.path.join(d, "values.schema.json"), "rb").read() == before)):
            if not good:
                bad += 1
            print("  %s %s" % ("ok " if good else "FAIL", label))

        # the same falsifier through `helm package`, where the real quantity lives
        if shutil.which("helm") is None:
            print("  SKIP helm falsifier: helm not on PATH (CI installs it; this is NOT a pass)")
        else:
            big = dict(schema)
            big["properties"] = dict(schema["properties"])
            big["properties"]["pad"] = {"type": "string",
                                         "description": __import__("random").Random(7).randbytes(45000).hex()}
            cd = os.path.join(tmp, "hchart", "chart")
            os.makedirs(os.path.join(cd, "templates"))
            open(os.path.join(cd, "Chart.yaml"), "w").write("apiVersion: v2\nname: t\nversion: 0.0.1\n")
            open(os.path.join(cd, "values.schema.json"), "w").write(json.dumps(big, indent=2) + "\n")
            here = os.getcwd()
            try:
                os.chdir(os.path.join(tmp, "hchart"))
                kept, why1 = dep_free_archive_bytes(frozenset())
                gone, why2 = dep_free_archive_bytes(frozenset({"description"}))
            finally:
                os.chdir(here)
            good = kept is not None and gone is not None and gone < kept - 30_000
            if not good:
                bad += 1
            print("  %s helm FALSIFIER: archive with strip %s < without %s (%s)"
                  % ("ok " if good else "FAIL", gone, kept, why1 or why2 or "measured"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # the gate and the workflow must agree about what ships
    wf = ("jobs:\n  r:\n    uses: x/y@z\n    with:\n      values_schema_strip: description, title\n")
    tf = os.path.join(tempfile.mkdtemp(prefix="sizebudget-wf-"), "w.yaml")
    open(tf, "w").write(wf)
    for label, got, want in (
            ("workflow keys are read, comma-separated", shipped_strip_keys(tf), {"description", "title"}),
            ("an unreadable workflow strips NOTHING (conservative)", shipped_strip_keys(tf + ".missing"), set())):
        good = set(got) == want
        if not good:
            bad += 1
        print("  %s shipped_strip_keys: %s" % ("ok " if good else "FAIL", label))
    real = shipped_strip_keys()
    good = real == {"description", "title"}
    if not good:
        bad += 1
    print("  %s the real %s strips %s (wanted ['description', 'title'])"
          % ("ok " if good else "FAIL", RELEASE_WORKFLOW, sorted(real)))

    # the template comments: read from the workflow, and out of the archive that is measured
    good = packaged_chart.comments_go() and not packaged_chart.comments_script_problems()
    kept, why1 = dep_free_archive_bytes()
    gone, why2 = dep_free_archive_bytes(comments=True)
    if kept is not None or shutil.which("helm") is not None:
        good = good and kept is not None and gone is not None and gone < kept - 50_000
    if not good:
        bad += 1
    print("  %s the release empties the template comments, and the measured archive shows it: %s < %s (%s)"
          % ("ok " if good else "FAIL", gone, kept, why1 or why2 or "measured"))

    print("  self-test: %d failing" % bad)
    return 1 if bad else 0


def _parse_args(argv):
    """Strict argv (#1814): an unrecognised argument is REFUSED (exit 2) instead of ignored, and
    `--help` prints usage and exits 0 without running the gate. Abbreviations are off, so a prefix of a
    flag is not a flag."""
    import argparse
    ap = argparse.ArgumentParser(prog="check-schema-size-budget.py", allow_abbrev=False,
                                 description='schema-size-budget gate. With no arguments, runs the offline checks.')
    ap.add_argument("--self-test", action="store_true", help="run the gate's built-in self-test and exit")
    ap.add_argument("--check-upstream", action="store_true", help="also fetch the vendored script upstream and compare (network)")
    return ap.parse_args(argv)


def main(argv) -> int:
    args = _parse_args(argv)
    if args.self_test:
        return self_test()
    up = None
    if args.check_upstream:
        try:
            up = fetch_upstream()
        except Exception as exc:
            print("::error::check-schema-size-budget: could not fetch the vendored script at %s (%s). "
                  "Unfetched is a REFUSAL, not a pass." % (VENDORED_STRIP_REF, exc))
            return 2
    probs = vendor_problems(upstream=up) + packaged_chart.comments_script_problems(VENDORED_STRIP_REF if args.check_upstream else None)
    if probs:
        for pr in probs:
            print("::error::check-schema-size-budget: strip vendoring: %s" % pr)
        return 1
    try:
        with open(SCHEMA) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        print(f"::error::check-schema-size-budget: {SCHEMA} not found. This check examined nothing, "
              f"which is not a pass.")
        return 2
    except json.JSONDecodeError as exc:
        print(f"::error::check-schema-size-budget: {SCHEMA} is not valid JSON ({exc}). Nothing was "
              f"measured.")
        return 2

    # A floor: an empty or stub schema must never report a comfortable pass.
    props = (doc.get("properties") or {}).get("componentValues", {}).get("properties") or {}
    if len(props) < 10:
        print(f"::error::check-schema-size-budget: parsed only {len(props)} componentValues "
              f"component(s) from {SCHEMA}. The file was read but yielded almost nothing, so this "
              f"check verified nothing. That is not a pass.")
        return 2

    disk = len(open(SCHEMA, "rb").read())
    mini = len(json.dumps(doc, separators=(",", ":")).encode())
    base = baseline_disk_bytes()
    if base is None and disk > CONFIGMAP_LIMIT:
        # WITHHELD. Without the merge target we cannot tell "this PR grew the schema" from "the
        # schema was already over", so the ratchet cannot be evaluated. Reporting either verdict
        # would be a guess, and SILENTLY falling back to the absolute budget is what this check did
        # on its first CI run: the ratchet degraded to a stricter test with no line of output saying
        # so, which is the exact instrument failure the rest of this repo's gates warn about.
        print(f"::error::check-schema-size-budget: could not read {SCHEMA} at the merge target "
              f"(origin/main or main), so the RATCHET could not be evaluated, and this file is "
              f"{disk - CONFIGMAP_LIMIT:,} bytes over the hard ConfigMap limit. This is WITHHELD, not "
              f"a verdict. The workflow must fetch main before running this check — see "
              f"check-schema-size-budget.yaml.")
        return 2
    cp = core_provider_version()
    strip = shipped_strip_keys()
    shipped = {}
    arch, arch_why = dep_free_archive_bytes(strip, shipped, packaged_chart.comments_go())
    if "minified" not in shipped:
        print("::error::check-schema-size-budget: walls 1 and 2 could not be measured on the SHIPPED "
              "(stripped) schema: %s. Unmeasured is a REFUSAL, not a pass." % arch_why)
        return 2
    committed_mini = mini
    mini = shipped["minified"]      # walls 1 (compact) and 2 are in SHIPPED bytes from here on
    ok, lines = verdict(disk, mini, base, cp_version=cp, archive_bytes=arch, stripped=strip)
    lines.insert(0, "SHIPPED SCHEMA the walls measure: %s bytes minified (committed file %s minified); "
                    "%d `description` key(s) remain (defaults/data keep theirs)"
                 % (f"{mini:,}", f"{committed_mini:,}", shipped["description_keys"]))
    if arch is None:
        lines.append("  reason: %s" % arch_why)
    print(f"check-schema-size-budget: {len(props)} component nodes examined")
    for line in lines:
        print(f"  {line}")
    if ok:
        print(f"check-schema-size-budget: OK — wall 1 on the MINIFIED schema ({mini:,} <= "
              f"{CONFIGMAP_LIMIT:,}) because core-provider "
              f"{'.'.join(map(str, cp))} carries #485; wall 2 shipped-minified {mini:,} <= {minified_budget(cp):,}; "
              f"wall 3 dep-free archive {arch:,} <= {ARCHIVE_BUDGET:,}")
        return 0
    if arch is None:
        print(f"::error::check-schema-size-budget: wall 3 was NOT MEASURED — {arch_why}")
        return 2
    if not compaction_active(cp) and disk > CONFIGMAP_LIMIT:
        print(f"::error::check-schema-size-budget: core-provider is pinned "
              f"{'.'.join(map(str, cp)) if cp else 'unreadably'}, BELOW the #485 floor "
              f"{'.'.join(map(str, COMPACT_CONFIGMAP_FLOOR))}, so the per-version ConfigMap would be "
              f"stored PRETTY-PRINTED — and this schema is {disk:,} bytes on disk, "
              f"{disk - CONFIGMAP_LIMIT:,} over the 1 MiB ConfigMap limit. That ConfigMap would be "
              f"REJECTED and the version would wedge in the CRD, which is exactly what happened at "
              f"0.3.634 and cost krateo-057 a day. The remedy is NOT to shrink the schema: keep "
              f"core-provider at or above {'.'.join(map(str, COMPACT_CONFIGMAP_FLOOR))}. This check "
              f"used to RATCHET here, tolerating the overage because no remedy existed; the remedy "
              f"has shipped, so a downgrade is now a refusal.")
        return 1
    if arch > ARCHIVE_BUDGET:
        print(f"::error::check-schema-size-budget: the dep-free packaged archive is {arch:,} bytes, "
              f"over the {ARCHIVE_BUDGET:,} budget. helm stores EVERY release revision in a Secret "
              f"whose data may not exceed {RELEASE_SECRET_LIMIT:,} bytes DECODED, and the release "
              f"record embeds the whole chart. Measured anchors: a published archive of 558,624 "
              f"produced a record of 1,047,692 — 884 bytes from the ceiling — and the next revision "
              f"was REFUSED outright with \"data: Too long\". A published archive of 287,648 produced "
              f"543,348. Do not raise this budget to get a tag out: find what grew. On 2026-11-14 it "
              f"was 722,800 bytes of comment prose in files/component-pins.yaml, which is now "
              f".helmignore'd in favour of the generated data-only copy.")
        return 1
    if not (minified_bytes_ok := mini <= minified_budget(cp)):
        print(f"::error::check-schema-size-budget: the SHIPPED (stripped) {SCHEMA} is {mini:,} bytes MINIFIED "
              f"(committed file: {committed_mini:,}), over the durable budget of {minified_budget(cp):,} (600,000 only with core-provider {'.'.join(map(str, TWO_ROW_FLOOR))} or later). That budget comes from wall 2 under "
              f"core-provider #484, which caps the CRD at current + one transitional version: "
              f"(minified x {COMPILE_SPEC_RATIO} + {VERSION_FIXED_BYTES:,}) x 2 + {VACUUM_BYTES:,} must stay under {APISERVER_LIMIT:,}. "
              f"This one does not go away when #485 ships.")
    if disk <= BUDGET_BYTES:
        return 1 if not minified_bytes_ok else 0
    if base is not None and base > CONFIGMAP_LIMIT and disk > base:
        print(f"::error::check-schema-size-budget: {SCHEMA} GREW by {disk - base:,} bytes while the "
              f"merge target is already {base - CONFIGMAP_LIMIT:,} over the 1 MiB ConfigMap limit. "
              f"Every installer version since 0.3.634 has been unservable for this reason, so adding "
              f"to the schema now makes a wedged cluster harder to unwedge. Shrink the addition, or "
              f"wait for core-provider #485 (compact ConfigMap, frees ~43%).")
        return 1
    print(f"::error::check-schema-size-budget: {SCHEMA} is {disk:,} bytes ON DISK, over the "
          f"{BUDGET_BYTES:,} budget (hard ConfigMap limit {CONFIGMAP_LIMIT:,}). core-provider writes "
          f"this file PRETTY-PRINTED into installers-<version>-jsonschema-configmap; a ConfigMap over "
          f"1 MiB is REJECTED, which wedges that version in the CRD and only then produces the etcd "
          f"error. Measured: 0.3.633 fitted, 0.3.634 exceeded by 807 bytes and never became usable. "
          f"Do NOT raise the budget first: drop description text duplicating the chart's own, check "
          f"whether every leaf needs declaring (an undeclared leaf is unsettable, not broken), or ask "
          f"whether the ConfigMap should store the schema MINIFIED, which frees about 43%.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
