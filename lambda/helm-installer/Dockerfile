# Helm Installer Lambda
# Installs Helm charts (KEDA, NVIDIA DRA Driver, etc.) to EKS clusters
# Note: This Lambda runs on x86_64 (AMD64) because, in testing, the ARM64
# Lambda base image had issues with the Helm/kubectl binary entrypoint.
# This Lambda only runs during stack deploys, so cost savings from ARM64
# would be negligible.
# checkov:skip=CKV_DOCKER_2:AWS Lambda invokes the handler and decides liveness
# itself; this image is not a long-running service, so a Docker HEALTHCHECK
# would be dead metadata.
FROM public.ecr.aws/lambda/python:3.14

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

WORKDIR ${LAMBDA_TASK_ROOT}

# Apply Amazon Linux 2023 security patches at build time. The AL2023 Lambda
# base pins a dated releasever, so security-fixed packages (util-linux,
# sqlite-libs, libsolv, openssl, ...) land only in a newer releasever and are
# invisible to a plain `dnf upgrade`. Float to `--releasever=latest` to pull
# them — the AL2023 analogue of the `apt-get upgrade` the Debian service images
# run. DNF_SECURITY_EPOCH busts the CI layer cache so a freshly-published patch
# isn't masked by a stale cached upgrade layer; bump the date when a new fix
# needs pulling.
ARG DNF_SECURITY_EPOCH=2026-12-01
# hadolint ignore=DL3041
RUN echo "dnf security epoch ${DNF_SECURITY_EPOCH}" \
    && dnf upgrade -y --releasever=latest \
    && dnf clean all

# Install Helm from the pinned release after authenticating the archive.
# Keep this non-overridable trust anchor synchronized with the exact amd64
# asset named below.
# hadolint ignore=DL3041
RUN dnf install -y tar gzip \
    && curl --fail --show-error --location --retry 3 \
        --output /tmp/helm.tar.gz \
        https://get.helm.sh/helm-v4.3.2-linux-amd64.tar.gz \
    && echo "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983  /tmp/helm.tar.gz" \
        | sha256sum -c - \
    && mkdir -p /tmp/helm-install \
    && tar -xzf /tmp/helm.tar.gz -C /tmp/helm-install \
        --strip-components=1 --no-same-owner linux-amd64/helm \
    && install -m 0755 /tmp/helm-install/helm /usr/local/bin/helm \
    && helm version --short \
    && rm -f /tmp/helm.tar.gz /tmp/helm-install/helm \
    && rmdir /tmp/helm-install \
    && dnf clean all

# Install kubectl for cluster connectivity verification after authenticating
# the exact release binary against a non-overridable trust anchor.
RUN curl --fail --show-error --location --retry 3 \
        --output /tmp/kubectl \
        "https://dl.k8s.io/release/v1.37.3/bin/linux/amd64/kubectl" \
    && echo "9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c  /tmp/kubectl" \
        | sha256sum -c - \
    && install -m 0755 /tmp/kubectl /usr/local/bin/kubectl \
    && rm -f /tmp/kubectl \
    && kubectl version --client=true

# Install Python dependencies. requirements.txt pins the direct ones, and
# requirements-lock.txt constrains the complete transitive graph, as it does
# for the service images. The lock is not in this directory: the deployed
# image builds from lambda/helm-installer-build, the copy
# StackManager._build_helm_installer_lambda (cli/stacks/asset_builds.py) makes of this
# directory with the repository's lock added.
#
# pip flags + bash retry loop guard against transient PyPI/CDN drops
# (see Dockerfile.cli for the rationale).
COPY requirements.txt requirements-lock.txt ./
RUN for attempt in 1 2 3; do \
        if pip install --no-cache-dir \
            --retries 10 --timeout 120 --resume-retries 5 \
            -r requirements.txt -c requirements-lock.txt; then \
            break; \
        fi; \
        if [ "${attempt}" -eq 3 ]; then \
            echo "pip install failed after ${attempt} attempts" >&2; \
            exit 1; \
        fi; \
        echo "pip install attempt ${attempt} failed; retrying in 10s..."; \
        sleep 10; \
    done \
    && python -m pip uninstall -y pip
# Nothing installs packages at runtime, so pip is uninstalled above in the
# same layer that finishes using it, as the service images do: installer
# tooling stays out of the deployed attack surface, and pip's vendored
# copies of msgpack, setuptools and friends (pip/_vendor/vendor.txt, which
# the base image ships and no pin of ours controls) stop reaching the
# image's vulnerability scan.

# Copy handler code. eks_bearer_token.py is the checked-in copy of
# gco/eks_bearer_token.py the handler imports (gco.lambda_shared_sources).
COPY handler.py .
COPY eks_bearer_token.py .
COPY charts.yaml .

# Precompile the task root (the handler) for cold-start latency: it is
# read-only at invoke time, so a module that reaches the runtime uncompiled
# is re-compiled from source on every cold start. This covers only
# ${LAMBDA_TASK_ROOT}; the requirements pip installed above went to the base
# image's site-packages, which pip byte-compiles as it installs.
# PYTHONDONTWRITEBYTECODE documents that runtime bytecode writes are neither
# needed nor possible.
RUN python -m compileall -q "${LAMBDA_TASK_ROOT}"
ENV PYTHONDONTWRITEBYTECODE=1

# Bake the CRD files the installer applies (handler.ALL_PINNED_CRD_BUNDLES)
# into the image, so the installer downloads none of them at run time. The
# handler's bake_crd_bundles downloads each pinned file, retrying a failed
# download, runs the checks the installer runs on it (size, SHA-256, objects,
# version marker) and writes it, mode 0644, as
# ${GCO_CRD_BUNDLE_DIR}/<bundle name>.yaml. With GCO_CRD_BUNDLE_DIR set, the
# installer reads the files from there, checks them again, and fails when one
# is missing instead of downloading it. The pins live only in handler.py, the
# input of this layer and of the CDK asset hash.
ENV GCO_CRD_BUNDLE_DIR=/opt/gco-crds
RUN python -c 'import logging, os; logging.basicConfig(format="%(message)s"); import handler; handler.bake_crd_bundles(os.environ["GCO_CRD_BUNDLE_DIR"])'

# Lambda normally supplies a least-privileged runtime user; declare one
# explicitly so the image remains non-root in generic container runtimes too
# (same posture as lambda/tls-certificate-manager). Nothing here needs root at
# invoke time: the task root is read-only, handler.py redirects every helm/
# kubectl writable path to /tmp, and the installed binaries are mode 0755.
USER 1000:1000

CMD ["handler.lambda_handler"]
