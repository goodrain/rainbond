FROM golang:1.27.4-alpine3.23 AS go-toolchain

FROM golang:1.25-alpine AS compile
# Preserve the existing Alpine/C libraries while selecting the release Go toolchain.
RUN rm -rf /usr/local/go
COPY --from=go-toolchain /usr/local/go /usr/local/go
RUN test "$(go version | cut -d ' ' -f 3)" = go1.27.4
ARG TARGETARCH
ENV CGO_ENABLED=0
ENV GOOS=linux
WORKDIR /source
COPY . .
RUN GOARCH=${TARGETARCH:-amd64} go build -mod=vendor -trimpath -ldflags="-s -w" -o /registry-coordinator ./cmd/registry-coordinator

FROM scratch
COPY --from=compile /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=compile /registry-coordinator /registry-coordinator
EXPOSE 5001
ENTRYPOINT ["/registry-coordinator"]
