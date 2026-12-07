FROM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS go-toolchain

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS compile
# The Go donor provides only GOROOT; CGO headers/libraries come from this supported Alpine release.
COPY --from=go-toolchain /usr/local/go /usr/local/go
ENV GOLANG_VERSION=1.27.4 GOTOOLCHAIN=local GOPATH=/go
ENV PATH=/go/bin:/usr/local/go/bin:$PATH
RUN test "$(go version | cut -d ' ' -f 3)" = go1.27.4 && \
    mkdir -p "$GOPATH/src" "$GOPATH/bin" && chmod -R 1777 "$GOPATH" && \
    sed -i '/^[^@].*\/community$/s/^/@community /' /etc/apk/repositories
WORKDIR /go
ARG ALPINE_MIRROR=default
# Keep the image's Alpine release and package signature checks intact.
RUN case "$ALPINE_MIRROR" in \
      default) ;; \
      aliyun) sed -i -e 's#http://dl-cdn\.alpinelinux\.org/#https://mirrors.aliyun.com/#g' -e 's#https://dl-cdn\.alpinelinux\.org/#https://mirrors.aliyun.com/#g' -e 's#http://cdn\.alpinelinux\.org/#https://mirrors.aliyun.com/alpine/#g' -e 's#https://cdn\.alpinelinux\.org/#https://mirrors.aliyun.com/alpine/#g' /etc/apk/repositories ;; \
      *) exit 1 ;; \
    esac && \
    apk --no-cache upgrade && \
    apk --no-cache add ca-certificates binutils-gold gcc g++ git musl-dev sqlite-dev zeromq-dev libsodium-dev

ARG TARGETARCH
ARG RELEASE_DESC
ARG GOPROXY

ENV CGO_ENABLED=1
ENV GOARCH=${TARGETARCH}
ENV GOPROXY=${GOPROXY}
ENV GOOS=linux

COPY . /go/src/github.com/goodrain/rainbond
WORKDIR /go/src/github.com/goodrain/rainbond
RUN CGO_CFLAGS="-D_LARGEFILE64_SOURCE -D_GNU_SOURCE" go build -tags "sqlite_omit_load_extension netgo" -ldflags "-w -s -X github.com/goodrain/rainbond/cmd.version=$RELEASE_DESC" -o /run/rainbond-chaos ./cmd/builder;

# UPX packs target binaries without executing them; run it on the build host.
FROM --platform=$BUILDPLATFORM ubuntu:24.04 AS compress
RUN apt-get update && apt -y install upx
COPY --from=compile /run/rainbond-chaos /run/rainbond-chaos

RUN upx --best --lzma /run/rainbond-chaos

FROM alpine:3.25.0@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
# Preserve the old base's commands, compatibility libraries, CA store and timezone.
# The unchanged PID 1 entrypoint requires tini from this supported community repository.
ENV LANG=en_US.utf8
RUN sed -i '/^[^@].*\/community$/s/^/@community /' /etc/apk/repositories && \
    apk --no-cache upgrade && \
    apk add --no-cache bash ca-certificates curl gcompat libgcc libstdc++ musl-utils \
        netcat-openbsd sed su-exec tar wget tzdata tini@community && \
    sed -i -e 's/bin\/ash/bin\/bash/' /etc/passwd && \
    mkdir -p /lib64 && { test -e /lib64/lib || ln -s /lib /lib64/lib; } && \
    cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo 'Asia/Shanghai' > /etc/timezone && \
    apk del --no-cache tzdata
ARG RELEASE_DESC
ARG RAINBOND_ERROR_REPORTING_DSN=
ARG RAINBOND_ERROR_REPORTING_REGION_DSN=
ARG RAINBOND_ERROR_REPORTING_BACKEND_DSN=

ENV RAINBOND_ERROR_REPORTING_DSN=${RAINBOND_ERROR_REPORTING_DSN}
ENV RAINBOND_ERROR_REPORTING_REGION_DSN=${RAINBOND_ERROR_REPORTING_REGION_DSN}
ENV RAINBOND_ERROR_REPORTING_BACKEND_DSN=${RAINBOND_ERROR_REPORTING_BACKEND_DSN}
RUN apk add --no-cache openssl openssh-client subversion libzmq libsodium
COPY --from=compile /go/src/github.com/goodrain/rainbond/hack/contrib/docker/chaos/entrypoint.sh /run/entrypoint.sh
COPY --from=compile /go/src/github.com/goodrain/rainbond/hack/contrib/docker/chaos/export-app /src/export-app
COPY --from=compress /run/rainbond-chaos /run/rainbond-chaos

WORKDIR /run

ENV RELEASE_DESC=${RELEASE_DESC}

ENTRYPOINT ["/run/entrypoint.sh"]
