{{- define "inst.installerCD" -}}
{{- $top := index . 0 -}}{{- $withStatus := index . 1 -}}
apiVersion: core.krateo.io/v1alpha1
kind: CompositionDefinition
metadata:
  name: installer
  namespace: {{ $top.Values.namespaces.krateo }}
  labels:
    app.kubernetes.io/managed-by: krateo-installer
spec:
  chart:
    url: {{ $top.Values.ociRepo }}/installer
    version: {{ $top.Chart.Version | quote }}
{{- include "inst.chartExtras" (list $top $top.Values.ociRepo) | nindent 4 }}
  # The umbrella's OWN cdc resources. This CD is not a pinned component -- it is built here
  # and applied by the self-register hook -- so component-pins.yaml cannot reach it, and the
  # per-Kind override had to be added at this second site.
  #
  # 160Mi because observability's 7-day container working-set max for installers v0-3-648 was
  # 138.1 MiB on 60s samples (a FLOOR, not a peak), x1.15 rounded up to 16Mi. The chart default
  # request is 128Mi, so this controller was already ABOVE it -- and the request is both the
  # eviction floor and GOMEMLIMIT, which makes the umbrella's own controller eviction-exposed
  # in the middle of the helm operation it is running. That is the worst place for it.
  #
  # ALL THREE FIELDS, because spec.controller.resources REPLACES cdc.resources rather than
  # merging. No cpu limit, by core-provider's measurement that 500m throttled ~99.8% of CFS
  # periods on cold start.
  controller:
    resources:
      requests:
        cpu: 50m
        memory: 160Mi
      limits:
        memory: 512Mi
{{- if $withStatus }}
{{- $pi := default dict $top.Values.platformImages }}
{{- $max := int (default 256 $pi.maxDigests) }}
  # Status projection: the platform's RUNNING image digests, read by the RESTAction below and written
  # to status.platformImages. ONLY in the status variant of this CD -- the register hook applies that
  # variant once the RESTAction exists, because core-provider's Deploy loads the referenced RESTAction
  # BEFORE it creates the controller and a missing one means NO controller is ever created. On a fresh
  # install the RESTAction is rendered by the Installer composition itself, which that same controller
  # renders, so a CD carrying this at first registration would deadlock the bootstrap.
  apiRef:
    name: {{ include "inst.platformImagesName" $top }}
    namespace: {{ $top.Values.namespaces.krateo }}
  statusDataTemplate:
    - forPath: platformImages
      type: object
      schema:
        type: object
        properties:
          digests:
            type: array
            maxItems: {{ $max }}
            items:
              type: string
          pods:
            type: integer
          missingImageID:
            type: integer
          unattributed:
            type: integer
          truncated:
            type: integer
          unreadNamespaces:
            type: integer
      # A PLAIN expression, deliberately no `// empty` guard: a guarded form over a missing key writes
      # NOTHING and the field keeps its previous value (stale, indistinguishable from fresh), while the
      # bare form lets an unreadable source show as absent. See the internal-ca-status note.
      expression: >-
{{ include "inst.platformImagesAggregate" $max | indent 8 }}
{{- end }}
{{- end -}}
