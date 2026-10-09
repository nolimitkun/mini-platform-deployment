FROM python:3.12-slim
ARG KUBECTL_VERSION=v1.34.4
ADD --chmod=755 https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl /usr/local/bin/kubectl
COPY --chmod=755 gitops-promote /usr/local/bin/gitops-promote
ENV LOCAL_SINGLE_GPU=1
