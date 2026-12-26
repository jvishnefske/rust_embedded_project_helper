# This repository holds two projects sharing one tree:
#
#   Rust CLI            Cargo.toml, src/main.rs, tests/cli_project_test.rs
#   model-based         pyproject.toml, src/model_based/, tests/*.py
#
# The bare `build`/`test`/`lint` targets are the Rust ones, as they always
# were. Python targets are prefixed `py-`. `make all` runs both.

.PHONY: all check build test coverage clean fmt fmt-check lint \
        py-install py-test py-test-bare py-e2e py-fuzz lock test-all help

# ---------------------------------------------------------------- everything
all: check build test py-test

# Both suites, nothing else.
test-all: test py-test

# ---------------------------------------------------------------- Rust CLI
build:
	cargo build --release

test:
	cargo test --all-targets

coverage:
	cargo tarpaulin --out Html --out Lcov --output-dir coverage --ignore-tests

fmt:
	cargo fmt --all

fmt-check:
	cargo fmt --all -- --check

lint:
	cargo clippy --all-targets -- -D warnings

check: fmt-check lint

# ---------------------------------------------------------------- model-based
# The same install CI does: locked, hash-checked wheels only, then this
# package as a wheel built by the locked hatchling.
py-install:
	$(PYTHON) -m pip install --only-binary ':all:' --require-hashes -r requirements/ci.txt
	$(PYTHON) -m hatchling build -t wheel
	$(PYTHON) -m pip install --only-binary ':all:' --no-index --no-deps --find-links dist 'model-based==0.1.0'

# Re-resolves uv.lock from pyproject.toml and rewrites the hash-pinned
# requirements/ exports CI installs from. Run after changing a dependency.
lock:
	uv lock
	uv export --frozen --no-emit-project --extra dev --group build --no-header -o requirements/ci.txt
	uv export --frozen --no-emit-project --extra dev --extra e2e --group build --no-header -o requirements/e2e.txt
	uv export --frozen --no-emit-project --extra fuzz --group build --no-header -o requirements/fuzz.txt

# The main suite. `-rs` lists the reason for every skip: roughly ninety tests
# need a board, a cluster, a browser or a serial port, and a run that quietly
# skips more than usual is a run that verified less than you think.
py-test:
	pytest -rs

# The README claims the suite runs on a bare interpreter with nothing
# installed. It does not, today: twelve tests fail or error without fastapi or
# cargo rather than skipping with a reason. This target exists so the claim is
# measurable; it is deliberately not wired into CI while it is untrue.
py-test-bare:
	PYTHONPATH=src python3 -m unittest discover -s tests -q

# Drives the editor in a real browser. Needs: pip install -e '.[e2e]' and
# python -m playwright install chromium
py-e2e:
	pytest -rs tests/test_e2e_browser.py

# Runs every atheris target in fuzz/ for FUZZ_SECONDS each (needs
# `pip install atheris`; see fuzz/README.md). New inputs go to fuzz/work/,
# crashes to fuzz/artifacts/; the checked-in seeds are only read.
FUZZ_SECONDS ?= 60
PYTHON ?= python
FUZZ_TARGETS = expr esp_image slip virtual_device io path

py-fuzz:
	@mkdir -p fuzz/artifacts
	@for t in $(FUZZ_TARGETS); do \
	  mkdir -p fuzz/work/$$t; \
	  $(PYTHON) fuzz/fuzz_$$t.py -max_total_time=$(FUZZ_SECONDS) -timeout=25 \
	    -rss_limit_mb=2048 -artifact_prefix=fuzz/artifacts/$$t- \
	    fuzz/work/$$t fuzz/corpus/$$t || exit 1; \
	done

# ---------------------------------------------------------------- housekeeping
clean:
	cargo clean
	rm -rf coverage .pytest_cache fuzz/work fuzz/artifacts
	find . -name __pycache__ -type d -prune -exec rm -rf {} +

help:
	@echo "Everything"
	@echo "  all           - Rust check+build+test, then the Python suite"
	@echo "  test-all      - both test suites only"
	@echo ""
	@echo "Rust CLI"
	@echo "  build         - cargo build --release"
	@echo "  test          - cargo test --all-targets"
	@echo "  check         - fmt-check + lint"
	@echo "  fmt           - cargo fmt"
	@echo "  fmt-check     - cargo fmt --check"
	@echo "  lint          - cargo clippy, warnings denied"
	@echo "  coverage      - tarpaulin HTML + lcov into coverage/"
	@echo ""
	@echo "model-based (Python)"
	@echo "  py-install    - locked wheels from requirements/ci.txt, then this package"
	@echo "  lock          - re-resolve uv.lock and rewrite requirements/*.txt"
	@echo "  py-test       - pytest, listing why each test skipped"
	@echo "  py-test-bare  - unittest on a bare interpreter (currently fails; see target)"
	@echo "  py-e2e        - the browser end-to-end tests"
	@echo "  py-fuzz       - every atheris target for FUZZ_SECONDS (default 60)"
	@echo ""
	@echo "  clean         - build artifacts, coverage, __pycache__"
