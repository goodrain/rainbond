FROM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS go-toolchain

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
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

# Both supported architectures use the same official ZeroMQ and sodium headers/libraries.
RUN apk --no-cache add gcc g++ musl-dev tzdata ca-certificates gcompat libgcc libstdc++ \
    binutils-gold pkgconf zeromq-dev libsodium-dev

WORKDIR /go
