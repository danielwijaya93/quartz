# Multi-stage build for the standalone Go Quartz binary.
FROM golang:1.27-alpine AS builder

WORKDIR /src

# Download dependencies first for better layer caching.
COPY go.mod go.sum ./
RUN go mod download

COPY cmd ./cmd
COPY internal ./internal
COPY docs ./docs
COPY README.md ./

ARG VERSION=dev
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w -X main.version=${VERSION}" -o /out/quartz ./cmd/quartz

# Minimal runtime image.
FROM alpine:3.21

RUN apk add --no-cache ca-certificates bash \
    && adduser -D -h /home/quartz -s /bin/bash quartz \
    && mkdir -p /workspace /home/quartz/.quartz \
    && chown -R quartz:quartz /workspace /home/quartz/.quartz

COPY --from=builder /out/quartz /usr/local/bin/quartz

USER quartz
WORKDIR /workspace

ENTRYPOINT ["quartz"]
CMD ["--help"]
