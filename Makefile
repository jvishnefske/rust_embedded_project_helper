# One project: `model-based` (pyproject.toml, src/model_based/, tests/*.py).
#
# It used to be two. A `multi-target-rs` Rust CLI shared this tree, owned the
# bare `build`/`test`/`lint` targets and two of the four CI jobs, and was the
# only thing `make coverage` measured -- so the project published a coverage
# artefact for 2,134 lines that were not the product, and none for the 17,820
# that were. It had no README section, no importer, and eight of seventy-seven
# commits. Removed rather than maintained.

.PHONY: all clean py-install py-test py-test-bare py-e2e test help

# ---------------------------------------------------------------- everything
all: py-test

# Kept as an alias: `make test` is what fingers type, and it used to run the
# Rust CLI's suite rather than this project's.
test: py-test

# ---------------------------------------------------------------- model-based
py-install:
	uv pip install -e '.[dev]' pytest

# The main suite. `-rs` lists the reason for every skip: roughly ninety tests
# need a board, a cluster, a browser or a serial port, and a run that quietly
# skips more than usual is a run that verified less than you think.
py-test:
	pytest -rs

# The README claims the suite runs on a bare interpreter with nothing
# installed. It now does: three tests imported `service.py` unguarded and
# errored rather than skipping, and they were the whole of the gap. This
# target exists so the claim stays measurable rather than becoming folklore.
py-test-bare:
	PYTHONPATH=src python3 -m unittest discover -s tests -q

# Drives the editor in a real browser. Needs: pip install -e '.[e2e]' and
# python -m playwright install chromium
py-e2e:
	pytest -rs tests/test_e2e_browser.py

# ---------------------------------------------------------------- housekeeping
clean:
	rm -rf .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +

help:
	@echo "  all / test    - the Python suite, listing why each test skipped"
	@echo "  py-test       - the same"
	@echo "  py-test-bare  - unittest on a bare interpreter, nothing installed"
	@echo "  py-e2e        - the browser end-to-end tests"
	@echo "  py-install    - uv pip install -e '.[dev]' pytest"
	@echo "  clean         - .pytest_cache, __pycache__"
