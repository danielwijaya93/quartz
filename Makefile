GO      ?= go
DIST    ?= dist
PKG     ?= ./cmd/quartz
VERSION ?= $(shell git describe --tags --always --dirty 2>/dev/null | sed 's/^v//' || echo dev)
LDFLAGS ?= -s -w -X main.version=$(VERSION)
BUILD_FLAGS := -trimpath -ldflags="$(LDFLAGS)"

.PHONY: build test vet parity-test release-all clean

build:
	@mkdir -p $(DIST)
	CGO_ENABLED=0 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go $(PKG)

test:
	$(GO) test -race ./...

vet:
	$(GO) vet ./...

parity-test:
	@if [ ! -x $(DIST)/quartz-go ]; then $(MAKE) build; fi
	uv run pytest tests/parity/ -v --tb=short

release-all:
	@mkdir -p $(DIST)
	CGO_ENABLED=0 GOOS=linux   GOARCH=amd64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-linux-amd64   $(PKG)
	CGO_ENABLED=0 GOOS=linux   GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-linux-arm64   $(PKG)
	CGO_ENABLED=0 GOOS=darwin  GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-darwin-arm64  $(PKG)
	CGO_ENABLED=0 GOOS=android GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-android-arm64 $(PKG)
	cd $(DIST) && sha256sum quartz-go-linux-amd64 quartz-go-linux-arm64 quartz-go-darwin-arm64 quartz-go-android-arm64 > SHA256SUMS.txt

clean:
	rm -f $(DIST)/quartz-go $(DIST)/quartz-go-linux-amd64 $(DIST)/quartz-go-linux-arm64 $(DIST)/quartz-go-darwin-arm64 $(DIST)/quartz-go-android-arm64 $(DIST)/SHA256SUMS.txt
