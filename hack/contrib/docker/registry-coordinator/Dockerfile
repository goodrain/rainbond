FROM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS go-toolchain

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
ENV CGO_ENABLED=0
ENV GOOS=linux
WORKDIR /source
COPY . .
RUN GOARCH=${TARGETARCH:-amd64} go build -mod=readonly -trimpath -ldflags="-s -w" -o /registry-coordinator ./cmd/registry-coordinator

FROM scratch
COPY --from=compile /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=compile /registry-coordinator /registry-coordinator
EXPOSE 5001
ENTRYPOINT ["/registry-coordinator"]
