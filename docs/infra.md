# Platform & GitHub Setup — IaC and Manual Configuration

> Part of the Build Medic prototype. Pins in [`handoff.md`](handoff.md);
> architecture in [`design.md`](design.md). This doc covers what is provisioned
> as code and the GitHub-side steps that must be done by hand.

## Goal

As much infrastructure as code as practical. Everything that runs *in* a
cluster — namespaces, RBAC, ARC, Chaos Mesh, the build-medic — is declarative
and applied the same way to both k3d and sc-k8s. The only unavoidable manual
work is on the GitHub side: creating the credentials that authorise ARC (a
**PAT** in practice, a GitHub App as the alternative), and seeding a few
secrets. Those are documented at the end.

## Tooling

- **Helmfile** orchestrates the cluster releases (ARC, Chaos Mesh,
  build-medic), with per-environment value overlays for k3d vs sc-k8s.
- **Raw manifests** for the things that are not charts: namespaces
  (`manifests/namespaces.yaml`) and the ARC runner ServiceAccount + ClusterRole
  (`manifests/runner-rbac.yaml`). The build-medic ClusterRole/binding ships in
  its own chart, not the manifests.
- **pwsh** (`infra/bootstrap.ps1`) for the imperative glue: create or select the
  cluster, create secrets from local environment variables, build + import the
  images, then `helmfile ... sync`.
- GitHub repo secrets/settings can optionally be managed with the Terraform
  `github` provider for full IaC; the default below uses documented `gh` CLI
  commands, which are simpler for a prototype.

## What is installed where

| Release / object | Namespace | Tooling | Notes |
|---|---|---|---|
| Namespaces (`arc-systems`, `arc-runners`, `build-medic`) | — | manifests (`namespaces.yaml`) | created first |
| ARC runner ServiceAccount + ClusterRole (`arc-runner`) | `arc-runners` / cluster-scoped | manifests (`runner-rbac.yaml`) | the runner pods' RBAC, see below |
| build-medic ClusterRole + binding | cluster-scoped | **chart** (`charts/build-medic`) | verbs in [`agent.md`](agent.md) |
| ARC controller (`gha-runner-scale-set-controller`) | `arc-systems` | Helmfile | install **before** the runner set |
| ARC runner set (`gha-runner-scale-set`) | `arc-runners` | Helmfile | `githubConfigUrl` + `githubConfigSecret` (**PAT** `github-token`); runs the **custom runner image** with `serviceAccountName: arc-runner` and a `command` override; its install name is the workflow `runs-on` |
| Chaos Mesh | `chaos-mesh` | Helmfile | runtime socket override, see below |
| build-medic Deployment | `build-medic` | Helmfile (chart in `charts/build-medic`) | gated by `deployMedic`; mounts `anthropic-api` + `rocketchat-webhook` secrets (the agent's MCP servers are Python, not a separate workload) |
| Rocket.Chat | (existing) | out of scope | already running; the agent consumes its **REST API** (URL/token/user-id/channel), webhook as fallback |
| Per-client server/db stacks | `ci-run-<id>` | Helm, by the **workflow** | not part of platform IaC |

ARC's modern install is two charts pulled from
`oci://ghcr.io/actions/actions-runner-controller-charts/` — the controller, then
the runner scale set. Note: ARC CRDs are not upgraded in place by Helm; a
version bump means uninstalling the runner sets and controller and reinstalling
(call this out before any upgrade).

Repointing `githubConfigUrl` at a different repo needs the same treatment: a
Helm upgrade alone leaves the scale set holding its registration ID from the
old repo, and the listener crashes with `RunnerScaleSetNotFoundException`.
Uninstall the runner set release and sync again so it registers fresh:

```bash
helm -n arc-runners uninstall arc-runner-set
./deploy.py   # helmfile sync reinstalls and re-registers it
```

The runner scale set runs a **custom runner image** (Dockerfile in `runner/`)
baked with the deploy/test toolchain — `kubectl`, `helm`, `helmfile`, `gh`,
`python`+`pytest`+`pytest-split`. It needs **no build machinery** (no dind, no
kaniko): image building is done by the hosted-runner Image CI, and the test
pipeline only deploys and tests. Build and push the runner image to GHCR
**before** installing the runner scale set, and set it on the runner pod
template in the runner set values.

Two things the helmfile wires into the runner pod template are non-obvious:

- **ServiceAccount + RBAC** (`manifests/runner-rbac.yaml`). The workflow runs
  `kubectl`/`helm` from inside the runner, so the pod runs as the `arc-runner`
  ServiceAccount bound to a cluster-scoped `arc-runner` ClusterRole granting:
  `namespaces` (get/list/create/delete/patch); `pods`, `pods/log`, `services`,
  `secrets`, `persistentvolumeclaims`, `configmaps`, `events` (full CRUD);
  `apps` workloads (`statefulsets`, `deployments`, `replicasets`);
  `chaos-mesh.org/*` (for chaos-unrecoverable mode); and `nodes`
  (get/list/patch) for the cordon/uncordon scenarios. Demo-grade breadth —
  tighten with RoleBindings past a prototype.
- **`command` override.** A custom runner image replaces the chart's default
  runner container wholesale, so the helmfile sets
  `command: ["/home/runner/run.sh"]` on it. Without this the pod no-ops and
  exits `Succeeded` without running its acquired job.

## DNS — `ndots:1` for external hostnames

The cluster nodes carry an extra `.sixeyed` DNS search domain. With the default
`ndots:5`, a dotted external hostname like `api.github.com` (ARC listener) or
`api.anthropic.com` (the agent) is tried as `api.github.com.sixeyed` first,
which a home wildcard ingress answers — so the name resolves to a local address
serving the wrong TLS cert and the connection hangs. The fix is `ndots:1`, which
makes any dotted name resolve absolute-first. The helmfile injects a
`dnsConfig` with `ndots:1` onto **both** the ARC listener template and the
runner pod template, and the build-medic Deployment sets the same in its pod
spec.

## Chaos Mesh on k3s/k3d — runtime socket

Chaos Mesh's daemon must point at the node container runtime. k3s uses
containerd at a non-default socket path, so for k3d/k3s set:

```yaml
chaosDaemon:
  runtime: containerd
  socketPath: /run/k3s/containerd/containerd.sock
```

sc-k8s is itself k3s (confirmed `v1.34.4+k3s1`), so it uses the **same** k3s
containerd socket as k3d (`/run/k3s/containerd/containerd.sock`). On a standard
(non-k3s) containerd cluster the path would instead be
`/run/containerd/containerd.sock`. Both overlays pin Chaos Mesh `2.7.0`.

## Helmfile shape

The helmfile is Go-templated, so it carries the **`.gotmpl`** extension
(`infra/helmfile.yaml.gotmpl`) — Helmfile v1 only renders templates in a file
named that way. Sketch (the real file has more detail):

```yaml
# infra/helmfile.yaml.gotmpl (sketch)
environments:
  k3d:    { values: [environments/k3d.yaml] }
  sc-k8s: { values: [environments/sc-k8s.yaml] }
---
repositories:
  - name: chaos-mesh
    url: https://charts.chaos-mesh.org

releases:
  - name: arc-controller
    namespace: arc-systems
    createNamespace: true
    chart: oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set-controller
    version: {{ .Values.arcVersion | quote }}        # 0.12.1
  - name: arc-runner-set
    namespace: arc-runners
    createNamespace: true
    chart: oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set
    version: {{ .Values.arcVersion | quote }}
    needs: [arc-systems/arc-controller]
    values:
      - githubConfigUrl: {{ .Values.githubConfigUrl }}
        githubConfigSecret: {{ .Values.githubConfigSecret }}  # github-token (PAT)
        runnerScaleSetName: {{ .Values.runnerScaleSetName }}
        minRunners: {{ .Values.minRunners }}
        maxRunners: {{ .Values.maxRunners }}
        listenerTemplate:                              # ndots:1 (see DNS, above)
          spec: { dnsConfig: { options: [ { name: ndots, value: "1" } ] } }
        template:
          spec:
            serviceAccountName: arc-runner             # RBAC, above
            dnsConfig: { options: [ { name: ndots, value: "1" } ] }
            containers:
              - name: runner
                image: {{ .Values.runnerImage }}
                command: ["/home/runner/run.sh"]       # required, else pod no-ops
  - name: chaos-mesh
    namespace: chaos-mesh
    createNamespace: true
    chart: chaos-mesh/chaos-mesh
    version: {{ .Values.chaosMeshVersion | quote }}    # 2.7.0
    values:
      - chaosDaemon:
          runtime: {{ .Values.chaosRuntime }}
          socketPath: {{ .Values.chaosSocketPath }}
  - name: build-medic
    namespace: build-medic
    createNamespace: true
    chart: ../charts/build-medic
    installed: {{ .Values.deployMedic }}               # default false — agent ABSENT
```

The environment overlays carry the per-cluster differences (the containerd
socket path, runner min/max, the `githubConfigUrl`, the runner scale set name,
the image references, and `deployMedic`).

**`deployMedic` gating.** The build-medic release is `installed:
{{ .Values.deployMedic }}` and defaults to `false`, so a fresh sync runs the
baseline demo **agent-absent** (`none` passes; misconfig + chaos fail).
`bootstrap.ps1 -DeployMedic` (or `helmfile --state-values-set deployMedic=true`)
deploys the agent so the same builds recover.

## Local: k3d

`infra/bootstrap.ps1` does the whole local bring-up. It takes `-ClusterName`
(default `build-medic`), `-SkipCluster`, `-SkipImages`, and `-DeployMedic`, and
runs these steps (illustrative shape — the script is the source of truth):

```powershell
#requires -Version 7
# infra/bootstrap.ps1 (shape)

# 1. Cluster with multiple agents so node-cordon scenarios work, plus a registry
k3d cluster create build-medic --agents 3 `
    --registry-create build-medic-registry:0.0.0.0:5000

# 2. Namespaces + runner RBAC
kubectl apply -f infra/manifests/

# 3. Secrets from local env, each created only if its vars are set:
#    - anthropic-api      (ANTHROPIC_API_KEY)
#    - rocketchat-webhook (REST keys ROCKETCHAT_URL/TOKEN/USER_ID/CHANNEL preferred,
#                          else ROCKETCHAT_WEBHOOK_URL)
#    - github-token       (github_token from GH_RUNNER_TOKEN, a PAT) — or, as the
#                          alternative, github-app-secret from GH_APP_*

# 4. Build the server/agent/runner images and import all three into k3d
docker build -t build-medic/server:local backend
docker build -t build-medic/agent:local  agent
docker build -t build-medic/runner:local runner
k3d image import build-medic/server:local build-medic/agent:local build-medic/runner:local -c build-medic

# 5. Platform releases (deployMedic gates the agent; default false)
helmfile -e k3d --state-values-set deployMedic=false `
    -f infra/helmfile.yaml.gotmpl sync
```

For the fast inner loop the images are imported into k3d (`k3d image import`)
rather than pushed to GHCR. Pass `-DeployMedic` to set `deployMedic=true` and
deploy the agent; `-SkipImages`/`-SkipCluster` skip the rebuild/recreate steps.

## Home: sc-k8s

```powershell
kubectl config use-context sc-k8s
kubectl apply -f infra/manifests/
# create the same secrets (anthropic-api, rocketchat-webhook, github-token) plus ghcr-pull (below)
helmfile -e sc-k8s --state-values-set deployMedic=false -f infra/helmfile.yaml.gotmpl sync
```

Because sc-k8s pulls images from GHCR, an image-pull secret is needed: the
sc-k8s overlay sets `ghcrPullSecret: ghcr-pull` for the private runner image (in
`arc-runners`) and the agent image (in `build-medic`), and each per-build
namespace needs the same secret for the server image. Create `ghcr-pull` from a
GitHub token with `read:packages` (or make the GHCR packages public to skip it).

---

## Manual GitHub configuration

These cannot be fully expressed as cluster IaC. Do them once.

ARC authenticates to GitHub with either a **PAT** or a **GitHub App**. The chart
auto-detects which from the keys present in the `githubConfigSecret`. This repo
**uses a PAT** (simplest for the prototype); the App is documented after it as
the more robust alternative.

### 1a. PAT (the path used)

1. Create a fine-grained or classic **PAT** with the `repo` scope (enough for
   self-hosted runner registration at repo level).
2. Store it as the `github-token` secret in `arc-runners`, under key
   `github_token`:

   ```powershell
   $env:GH_RUNNER_TOKEN.Trim() | kubectl create secret generic github-token -n arc-runners `
       --from-file=github_token=/dev/stdin --dry-run=client -o yaml | kubectl apply -f -
   ```

   Both overlays set `githubConfigSecret: github-token`, so nothing else needs
   changing. (`bootstrap.ps1` creates this automatically when `GH_RUNNER_TOKEN`
   is set.)

### 1b. Create the GitHub App for ARC (alternative)

A GitHub App is the more robust option (scoped permissions, higher rate limits,
revocable independently of a user). To use it instead of the PAT, create the
secret below and point `githubConfigSecret` at `github-app-secret` in the
overlay.

1. GitHub → **Settings → Developer settings → GitHub Apps → New GitHub App**.
2. Grant repository permissions for self-hosted runners (Actions /
   Administration / Metadata as required for runner registration; read:org if
   you register at org level).
3. **Install** the App on the repo (or org) that will run the workflow.
4. Record the **App ID** and **Installation ID**, and generate and download the
   **private key** (`.pem`).

### 2. Store the App credentials as a cluster secret

In the `arc-runners` namespace (where the runner scale set is installed):

```powershell
kubectl create namespace arc-runners --dry-run=client -o yaml | kubectl apply -f -
kubectl create secret generic github-app-secret -n arc-runners `
    --from-literal=github_app_id=$env:GH_APP_ID `
    --from-literal=github_app_installation_id=$env:GH_APP_INSTALLATION_ID `
    --from-file=github_app_private_key=$env:GH_APP_PRIVATE_KEY_PATH `
    --dry-run=client -o yaml | kubectl apply -f -
```

To use the App, switch the overlay's `githubConfigSecret` from `github-token` to
`github-app-secret` (the chart then auto-detects App auth from the keys).
Repeat the secret on both clusters that should have runners (typically only
sc-k8s runs the real builds; k3d can run a runner set too if you want the full
pipeline locally).

### 3. Enable Actions and seed repo secrets

```powershell
gh secret set ANTHROPIC_API_KEY    --repo <owner>/<repo>   # if the workflow itself needs it
gh secret set GHCR_TOKEN           --repo <owner>/<repo>   # read:packages, if GHCR is private
# Ensure Actions is enabled for the repository in Settings → Actions.
```

(Optionally manage these with the Terraform `github` provider instead, for full
IaC of the repo side.)

### 4. Point the workflow at the runner scale set

In `.github/workflows/integration.yaml`, `runs-on` must equal the runner scale
set install name (`runnerScaleSetName` / the Helm release name):

```yaml
jobs:
  build:
    runs-on: build-medic-runners   # = runnerScaleSetName
```

### 5. Verify

```powershell
helm list -A
kubectl get pods -n arc-systems
kubectl get autoscalingrunnersets -n arc-runners
gh api repos/<owner>/<repo>/actions/runners
```

A healthy controller, a listener pod in `arc-runners`, and the scale set showing
under the repo's runner settings means the GitHub side is wired up.

## IaC vs manual — summary

| Managed as IaC | Done by hand on GitHub |
|---|---|
| Namespaces, RBAC, Chaos Mesh, build-medic, ARC charts (Helmfile) | Create a PAT (`repo` scope) — or, as the alternative, create + install the GitHub App |
| Secrets created at bootstrap (pwsh, from env) | (App path) record App ID / Installation ID / private key |
| Per-build stacks (by the workflow) | Enable Actions; set repo secrets |
| Optionally repo secrets (Terraform `github`) | — |

## References

- ARC runner scale sets: <https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/deploy-runner-scale-sets>
- Chaos Mesh: <https://chaos-mesh.org/docs/>
- k3d: <https://k3d.io/>
