FROM golang:1.27.4-alpine3.23 AS go-toolchain

FROM golang:1.25-alpine
# Preserve the existing Alpine/C libraries while selecting the release Go toolchain.
RUN rm -rf /usr/local/go
COPY --from=go-toolchain /usr/local/go /usr/local/go
RUN test "$(go version | cut -d ' ' -f 3)" = go1.27.4
ARG TARGETARCH

COPY libzmq /opt/libzmq
ENV PKG_CONFIG_PATH=/opt/libzmq/lib/pkgconfig/

RUN if [ "$TARGETARCH" = "amd64" ]; then \
      apk --no-cache add gcc libc-dev tzdata ca-certificates libc6-compat libgcc libstdc++ g++ binutils-gold pkgconfig gcc musl-dev; \
      cp /opt/libzmq/include/* /usr/include/ && cp -r /opt/libzmq/share/* /usr/share/ && cp -r /opt/libzmq/lib/* /usr/lib/; \
    elif [ "$TARGETARCH" = "arm64" ]; then \
      apk --no-cache add gcc libc-dev tzdata ca-certificates libc6-compat libgcc libstdc++ g++ zeromq-dev gcc libc-dev; \
    fi

WORKDIR /go
