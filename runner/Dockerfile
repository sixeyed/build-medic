# Custom ARC runner image — the default runner carries only the runner agent and
# git, so we bake in the deploy/test toolchain: kubectl, helm, helmfile, gh,
# python + pytest + pytest-split. NO build tooling (no dind/kaniko): image
# building happens on the hosted-runner Image CI; this pipeline only deploys and
# tests. Home cluster is amd64, so this must ship linux/amd64.
# Pin a current runner version — GitHub's broker returns 403 ("deprecated and
# cannot receive messages") for old runner binaries, so this must be kept recent.
FROM ghcr.io/actions/actions-runner:2.335.1

USER root

ARG KUBECTL_VERSION=v1.31.5
ARG HELM_VERSION=v3.18.3
ARG HELMFILE_VERSION=0.169.1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl ca-certificates gnupg python3 python3-pip python3-venv \
    && rm -rf /var/lib/apt/lists/*

# kubectl
RUN curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
        -o /usr/local/bin/kubectl \
    && chmod +x /usr/local/bin/kubectl

# helm
RUN curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" \
        | tar -xz --strip-components=1 -C /usr/local/bin linux-amd64/helm

# helmfile
RUN curl -fsSL "https://github.com/helmfile/helmfile/releases/download/v${HELMFILE_VERSION}/helmfile_${HELMFILE_VERSION}_linux_amd64.tar.gz" \
        | tar -xz -C /usr/local/bin helmfile

# gh CLI
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Python test toolchain — the integration suite is split by matrix index.
# Installed into a venv (on PATH) so it is independent of the base image's pip /
# PEP-668 behaviour: works whether the base is Ubuntu 22.04 or a newer
# externally-managed one.
RUN python3 -m venv /opt/test-venv \
    && /opt/test-venv/bin/pip install --no-cache-dir \
        pytest pytest-asyncio pytest-split httpx
ENV PATH="/opt/test-venv/bin:${PATH}"

USER runner
