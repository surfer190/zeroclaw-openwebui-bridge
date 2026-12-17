IMAGE ?= ghcr.io/surfer190/zeroclaw-openwebui-bridge

.PHONY: help versions test release

help:
	@echo "Targets:"
	@echo "  make versions                    Show the latest release tag"
	@echo "  make release VERSION=v1.0.0      Test, tag, and push a release (publishes the image)"
	@echo "  make test                        Run the bridge test suite"

versions:
	@latest=$$(git tag --list 'v*' --sort=-v:refname | head -n 1); \
	if [ -z "$$latest" ]; then \
		echo "No release tags yet"; \
	else \
		echo "Latest tag: $$latest"; \
	fi

test:
	cd zeroclaw-bridge && uv sync --frozen && uv run --frozen pytest

release:
	@if [ -z "$(VERSION)" ]; then \
		echo "Usage: make release VERSION=v1.0.0"; exit 1; \
	fi
	@echo "$(VERSION)" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?$$' || { \
		echo "VERSION must look like v1.0.0"; exit 1; \
	}
	@if [ -n "$$(git status --porcelain)" ]; then \
		echo "Working tree is not clean; commit or stash changes first"; exit 1; \
	fi
	@if git rev-parse -q --verify "refs/tags/$(VERSION)" >/dev/null; then \
		echo "Tag $(VERSION) already exists"; exit 1; \
	fi
	$(MAKE) test
	git tag -a "$(VERSION)" -m "Release $(VERSION)"
	git push origin "$(VERSION)"
	@echo "Pushed $(VERSION). GitHub Actions will run tests and publish $(IMAGE):$(VERSION)"
