FROM golang:1.27.4-alpine3.23 AS go-toolchain

FROM golang:1.25-alpine AS compile
# Preserve the existing Alpine/C libraries while selecting the release Go toolchain.
RUN rm -rf /usr/local/go
COPY --from=go-toolchain /usr/local/go /usr/local/go
RUN test "$(go version | cut -d ' ' -f 3)" = go1.27.4
ARG TARGETARCH
ARG RELEASE_DESC
ARG GOPROXY

ENV CGO_ENABLED=1
ENV GOARCH=${TARGETARCH}
ENV GOPROXY=${GOPROXY}
ENV GOOS=linux

COPY . /go/src/github.com/goodrain/rainbond
WORKDIR /go/src/github.com/goodrain/rainbond
RUN apk --no-cache add binutils-gold gcc g++ git musl-dev sqlite-dev zeromq-dev libsodium-dev && \
    CGO_CFLAGS="-D_LARGEFILE64_SOURCE -D_GNU_SOURCE" go build -tags "sqlite_omit_load_extension netgo" -ldflags "-w -s -X github.com/goodrain/rainbond/cmd.version=$RELEASE_DESC" -o /run/rainbond-mq ./cmd/mq;

FROM ubuntu:24.04 AS compress
COPY --from=compile /run/rainbond-mq /run/rainbond-mq

RUN apt-get update && apt -y install upx && \
    upx --best --lzma /run/rainbond-mq

FROM rainbond/alpine:3
# Refresh installed runtime packages, including OpenSSL, within the base release.
RUN apk --no-cache upgrade
ARG RELEASE_DESC
ARG RAINBOND_ERROR_REPORTING_DSN=
ARG RAINBOND_ERROR_REPORTING_REGION_DSN=
ARG RAINBOND_ERROR_REPORTING_BACKEND_DSN=

ENV RELEASE_DESC=${RELEASE_DESC}
ENV RAINBOND_ERROR_REPORTING_DSN=${RAINBOND_ERROR_REPORTING_DSN}
ENV RAINBOND_ERROR_REPORTING_REGION_DSN=${RAINBOND_ERROR_REPORTING_REGION_DSN}
ENV RAINBOND_ERROR_REPORTING_BACKEND_DSN=${RAINBOND_ERROR_REPORTING_BACKEND_DSN}
RUN apk add --no-cache libzmq libsodium
COPY --from=compile /go/src/github.com/goodrain/rainbond/hack/contrib/docker/mq/entrypoint.sh /run/entrypoint.sh
COPY --from=compress /run/rainbond-mq /run/rainbond-mq

WORKDIR /run

ENTRYPOINT ["/run/entrypoint.sh"]
