# GitOps Fixture: hello-job

The repository path the [`argocd-gitops-job.yaml`](../../argocd-gitops-job.yaml) example hands to the self-managed [Argo CD](../../../docs/GITOPS.md): one Job that Argo CD pulls from Git and applies into a tenant namespace.

## Table of Contents

- [Files](#files)
- [Why the Job Looks the Way It Does](#why-the-job-looks-the-way-it-does)
- [Trying It](#trying-it)

## Files

| File | Description |
|------|-------------|
| `job.yaml` | The Job `gco-gitops-hello`. Argo CD applies every YAML or JSON manifest in this directory and ignores this README. |

## Why the Job Looks the Way It Does

- It names no namespace. The Application's destination (`gco-jobs`) supplies it, which also keeps the Job inside the fenced `gco-tenants` project.
- It sets no `ttlSecondsAfterFinished`. Automated sync with self-heal would re-create a Job the TTL controller removed.
- Deleting the Application removes the Job, through its resources finalizer.

## Trying It

[`../README.md`](../README.md#trying-the-fixture-on-your-own-deployment) shows both ways to sync this path: applying the example Application, or letting GCO create the root Application from `cdk.json`.
