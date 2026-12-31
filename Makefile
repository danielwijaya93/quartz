GO      ?= go
DIST    ?= dist
PKG     ?= ./cmd/quartz
VERSION ?= $(shell git describe --tags --always --dirty 2>/dev/null | sed 's/^v//' || echo dev)
LDFLAGS ?= -s -w -X main.version=$(VERSION)
BUILD_FLAGS := -trimpath -ldflags="$(LDFLAGS)"

.PHONY: build test test-py fmt-check vet release-all clean

build:
	@mkdir -p $(DIST)
	CGO_ENABLED=0 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go $(PKG)

fmt-check:
	@unformatted=$$(gofmt -l cmd internal); if [ -n "$$unformatted" ]; then echo "Unformatted Go files:"; echo "$$unformatted"; exit 1; fi

test:
	$(GO) test -race -cover ./...

test-py:
	uv run pytest --cov=quartz --cov-report=term-missing:skip-covered

vet: fmt-check
	$(GO) vet ./...

release-all:
	@mkdir -p $(DIST)
	CGO_ENABLED=0 GOOS=linux   GOARCH=amd64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-linux-amd64   $(PKG)
	CGO_ENABLED=0 GOOS=linux   GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-linux-arm64   $(PKG)
	CGO_ENABLED=0 GOOS=darwin  GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-darwin-arm64  $(PKG)
	CGO_ENABLED=0 GOOS=android GOARCH=arm64 $(GO) build $(BUILD_FLAGS) -o $(DIST)/quartz-go-android-arm64 $(PKG)
	cd $(DIST) && sha256sum quartz-go-linux-amd64 quartz-go-linux-arm64 quartz-go-darwin-arm64 quartz-go-android-arm64 > SHA256SUMS.txt

clean:
	rm -f $(DIST)/quartz-go $(DIST)/quartz-go-linux-amd64 $(DIST)/quartz-go-linux-arm64 $(DIST)/quartz-go-darwin-arm64 $(DIST)/quartz-go-android-arm64 $(DIST)/SHA256SUMS.txt
