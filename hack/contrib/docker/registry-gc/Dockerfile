# Supply the platform-specific native Registry digest observed on this cluster.
# No default tag: a different native version must be an explicit build choice.
ARG REGISTRY_IMAGE
FROM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS go-toolchain

FROM ${REGISTRY_IMAGE} AS native

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS compile
# The Go donor provides only GOROOT; CGO headers/libraries come from this supported Alpine release.
COPY --from=go-toolchain /usr/local/go /usr/local/go
ENV GOLANG_VERSION=1.27.4 GOTOOLCHAIN=local GOPATH=/go
ENV PATH=/go/bin:/usr/local/go/bin:$PATH
RUN test "$(go version | cut -d ' ' -f 3)" = go1.27.4 && \
    mkdir -p "$GOPATH/src" "$GOPATH/bin" && chmod -R 1777 "$GOPATH" && \
    sed -i '/^[^@].*\/community$/s/^/@community /' /etc/apk/repositories && \
    apk --no-cache upgrade && apk add --no-cache ca-certificates
WORKDIR /go
ARG TARGETARCH
ARG GOPROXY=https://proxy.golang.org,direct
ARG REGISTRY_IMAGE
ENV CGO_ENABLED=0 GOOS=linux
WORKDIR /source
COPY go.mod go.sum ./
COPY third_party ./third_party
RUN go mod download
COPY . .
RUN digest="${REGISTRY_IMAGE##*@sha256:}" && \
    test "$digest" != "$REGISTRY_IMAGE" && test "${#digest}" = 64 && \
    case "$digest" in *[!0-9a-f]*) exit 1;; esac && \
    GOARCH=${TARGETARCH:-amd64} go build -trimpath -ldflags="-s -w" -o /registry-gc ./cmd/registry-gc && \
    GOARCH=${TARGETARCH:-amd64} go build -trimpath -ldflags="-s -w" -o /registry-coordinator ./cmd/registry-coordinator

FROM native
COPY --from=compile /registry-gc /registry-gc
COPY --from=compile /registry-coordinator /registry-coordinator
ENTRYPOINT ["/registry-gc"]
CMD []
