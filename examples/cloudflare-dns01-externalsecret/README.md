---
type: Example
title: Cloudflare DNS-01 token in the cert-manager namespace (ExternalSecret)
description: Materialize the existing cloudflare-api-token Secret into the cert-manager namespace so the krateo-acme-dns01 ClusterIssuer can resolve it.
resource: oci://ghcr.io/krateo-platformops/charts/installer
tags: [cert-manager-issuers, acmeDns01, external-secrets, day-2]
timestamp: 2026-12-09T00:00:00Z
---

# Cloudflare DNS-01 token in the cert-manager namespace

## The defect this fixes

`componentValues['cert-manager-issuers'].acmeDns01` creates the ClusterIssuer
`krateo-acme-dns01`. A ClusterIssuer resolves `secretRef`s in cert-manager's
`--cluster-resource-namespace` (here `cert-manager`, from `POD_NAMESPACE`), not in the
namespace the installer uses. When the token Secret lives only in `krateo-system`, the issuer
sits at `Ready=False`, reason `InvalidSolver`
(`failed to get secret "cloudflare-api-token": secrets "cloudflare-api-token" not found`).
That keeps `cert-manager-issuers` and, through it, the installer umbrella not Ready.

## What this adds

An ExternalSecret that copies `cloudflare-api-token` (key `api-token`) from `krateo-system`
into `cert-manager`. The installer does not own or render it: the token is created out-of-band
by design, and ExternalSecret CRDs exist only when `external-secrets` is enabled
(`keycloak` or `serviceDesk`), so a chart template would fail to render elsewhere.

## Applying it is the operator's step

Nothing in this repository applies these files. Review, then apply them yourself, in order.

## Prerequisite: a store

External Secrets Operator is installed on demo, but no store can serve this. The only store is
the namespaced `SecretStore` `krateo-system/keycloak-config-kog-bootstrap`, which cannot be
referenced from `cert-manager` and may read a single unrelated Secret. Files 01 and 02 add a
least-privilege ServiceAccount/Role (`get` on `cloudflare-api-token` only) and a
`ClusterSecretStore` restricted to the `cert-manager` namespace. Adopting them is a decision:
the alternative is to copy the Secret by hand or use a different backing store.

## Order

1. `01-store-rbac.yaml`
2. `02-clustersecretstore.yaml`, then wait for the store to report `Valid`.
3. `03-externalsecret.yaml`

## Verify (metadata only, never print Secret data)

```sh
kubectl get clustersecretstore krateo-system-secrets-cloudflare-dns01
kubectl -n cert-manager get externalsecret cloudflare-api-token
kubectl -n cert-manager get secret cloudflare-api-token -o name
kubectl get clusterissuer krateo-acme-dns01
```

The ClusterIssuer should leave `InvalidSolver` after its next reconcile.

## Caveats

- The field names (`external-secrets.io/v1`, `conditions`, `caProvider.namespace`,
  `auth.serviceAccount.namespace`) were checked against the demo cluster's CRDs by reading them. The
  manifests were never applied or dry-run, so the store's RBAC working end to end is unverified.
- Whether the ClusterIssuer then reaches Ready also depends on the token being valid for the
  zone; that was not checked.
