#requires -Version 7
<#
.SYNOPSIS
  Bring up the local k3d Build Medic platform: cluster, namespaces, RBAC,
  secrets (from env), images, and the platform releases via Helmfile (ARC,
  Chaos Mesh, and the gated build-medic agent).

.DESCRIPTION
  The build-medic agent is gated by `deployMedic` (default false in the k3d
  overlay), so the baseline demo runs with the agent ABSENT — none passes,
  misconfig + chaos fail. Re-run with -DeployMedic to deploy the agent and watch
  the same builds recover.

  ARC uses PAT auth by default (githubConfigSecret: github-token). Set
  GH_RUNNER_TOKEN to a PAT with repo scope and ARC registers runners against the
  githubConfigUrl in environments/k3d.yaml; a GitHub App (GH_APP_*) is the
  alternative. Without either, ARC installs but stays pending (see docs/infra.md).

.NOTES
  All secrets come from local environment variables and are never committed:
  ANTHROPIC_API_KEY, ROCKETCHAT_* (REST) or ROCKETCHAT_WEBHOOK_URL,
  GH_RUNNER_TOKEN (or GH_APP_*), and GHCR_PAT for private image pulls.
#>
param(
    [string]$ClusterName = "build-medic",
    [switch]$SkipCluster,
    [switch]$SkipImages,
    [switch]$DeployMedic
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent

# 1. Cluster with multiple agents so node-cordon scenarios work, plus a registry.
if (-not $SkipCluster) {
    if (-not (k3d cluster list -o json | ConvertFrom-Json | Where-Object name -eq $ClusterName)) {
        Write-Host "creating k3d cluster '$ClusterName' (3 agents)..."
        k3d cluster create $ClusterName --agents 3 `
            --registry-create "build-medic-registry:0.0.0.0:5000"
    } else {
        Write-Host "cluster '$ClusterName' already exists; reusing."
    }
}
kubectl config use-context "k3d-$ClusterName"

# 2. Namespaces + RBAC (build-medic ClusterRole comes from its chart; here we
#    create the platform namespaces and the runner ServiceAccount/RBAC).
kubectl apply -f "$root/infra/manifests/"

# 3. Secrets from local env (never committed). All optional.
function Set-Secret($name, $ns, $literals) {
    $args = $literals.GetEnumerator() | ForEach-Object { "--from-literal=$($_.Key)=$($_.Value)" }
    kubectl create secret generic $name -n $ns @args --dry-run=client -o yaml | kubectl apply -f -
}
if ($env:ANTHROPIC_API_KEY) {
    Set-Secret "anthropic-api" "build-medic" @{ ANTHROPIC_API_KEY = $env:ANTHROPIC_API_KEY }
} else { Write-Warning "ANTHROPIC_API_KEY not set — agent (if deployed) runs playbook-only." }

# Rocket.Chat escalation. REST is preferred (the home instance is on another
# cluster, reached over the LAN); a webhook URL is the fallback.
if ($env:ROCKETCHAT_URL -and $env:ROCKETCHAT_TOKEN -and $env:ROCKETCHAT_USER_ID) {
    Set-Secret "rocketchat-webhook" "build-medic" @{
        ROCKETCHAT_URL = $env:ROCKETCHAT_URL
        ROCKETCHAT_TOKEN = $env:ROCKETCHAT_TOKEN
        ROCKETCHAT_USER_ID = $env:ROCKETCHAT_USER_ID
        ROCKETCHAT_CHANNEL = $env:ROCKETCHAT_CHANNEL
    }
} elseif ($env:ROCKETCHAT_WEBHOOK_URL) {
    Set-Secret "rocketchat-webhook" "build-medic" @{ ROCKETCHAT_WEBHOOK_URL = $env:ROCKETCHAT_WEBHOOK_URL }
} else { Write-Warning "ROCKETCHAT_* not set — escalations are logged, not posted." }

# ARC auth. The overlays use PAT auth (githubConfigSecret: github-token, key
# github_token); set GH_RUNNER_TOKEN to a PAT with repo scope. A GitHub App is
# the alternative (docs/infra.md) — set GH_APP_* and switch githubConfigSecret.
if ($env:GH_RUNNER_TOKEN) {
    $env:GH_RUNNER_TOKEN.Trim() | kubectl create secret generic github-token -n arc-runners `
        --from-file=github_token=/dev/stdin --dry-run=client -o yaml | kubectl apply -f -
} elseif ($env:GH_APP_ID -and $env:GH_APP_INSTALLATION_ID -and $env:GH_APP_PRIVATE_KEY_PATH) {
    kubectl create secret generic github-app-secret -n arc-runners `
        --from-literal=github_app_id=$env:GH_APP_ID `
        --from-literal=github_app_installation_id=$env:GH_APP_INSTALLATION_ID `
        --from-file=github_app_private_key=$env:GH_APP_PRIVATE_KEY_PATH `
        --dry-run=client -o yaml | kubectl apply -f -
    Write-Warning "Created github-app-secret — set githubConfigSecret to it in the overlay (default is github-token)."
} else { Write-Warning "No GH_RUNNER_TOKEN / GH_APP_* set — ARC runners stay pending until the auth secret exists." }

# GHCR pull secret for the private agent image (only needed on clusters that
# pull from GHCR; k3d imports images locally so this is skipped there). Set
# GHCR_PAT to a PAT with read:packages. The overlay's ghcrPullSecret must match.
if ($env:GHCR_PAT) {
    kubectl create secret docker-registry ghcr-pull -n build-medic `
        --docker-server=ghcr.io `
        --docker-username=$($env:GHCR_USER ?? "x") `
        --docker-password=$env:GHCR_PAT `
        --dry-run=client -o yaml | kubectl apply -f -
}

# 4. Build + import images (host arch; amd64 is the sc-k8s pass).
if (-not $SkipImages) {
    docker build -t build-medic/server:local "$root/backend"
    docker build -t build-medic/agent:local  "$root/agent"
    docker build -t build-medic/runner:local "$root/runner"
    k3d image import build-medic/server:local build-medic/agent:local build-medic/runner:local -c $ClusterName
}

# 5. Platform releases via Helmfile. deployMedic gates the agent.
$medic = if ($DeployMedic) { "true" } else { "false" }
helmfile -e k3d --state-values-set "deployMedic=$medic" `
    -f "$root/infra/helmfile.yaml.gotmpl" sync

Write-Host "`nBuild Medic platform ready on k3d-$ClusterName (agent deployed: $medic)." -ForegroundColor Green
Write-Host "Run a build with chaos/demo.sh, or trigger the integration workflow." -ForegroundColor Green
