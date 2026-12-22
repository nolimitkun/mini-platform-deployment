FROM alpine:3.22
ARG KUBECTL_VERSION=v1.34.4
RUN apk add --no-cache curl ca-certificates \
 && curl -fsSLo /usr/local/bin/kubectl https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl \
 && chmod +x /usr/local/bin/kubectl
