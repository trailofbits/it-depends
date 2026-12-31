SHELL := /bin/bash

PY_IMPORT = it_depends

ALL_PY_SRCS := $(shell find src -name '*.py') \
	$(shell find test -name '*.py')

# Optionally overriden by the user, if they're using a virtual environment manager.
# Warning: changing this name to something else than '.venv' will make working with
# uv harder.
VENV ?= .venv

# On Windows, venv scripts/shims are under `Scripts` instead of `bin`.
VENV_BIN := $(VENV)/bin
ifeq ($(OS),Windows_NT)
	VENV_BIN := $(VENV)/Scripts
endif

# Optionally overridden by the user in the `release` target.
BUMP_ARGS :=

# Optionally overridden by the user in the `test` target.
TESTS :=

# Space-separated extras, e.g. make sync INSTALL_EXTRA="lint test".
INSTALL_EXTRA := dev
comma := ,
space := $(subst ,, )
EDITABLE_EXTRAS := $(subst $(space),$(comma),$(strip $(INSTALL_EXTRA)))

# If the user selects a specific test pattern to run, set `pytest` to fail fast
# and only run tests that match the pattern.
# Otherwise, run all tests and enable coverage assertions, since we expect
# complete test coverage.
ifneq ($(TESTS),)
	TEST_ARGS := -x -k $(TESTS)
	COV_ARGS :=
else
	TEST_ARGS :=
	COV_ARGS := --fail-under 45
endif

.PHONY: all
all:
	@echo "Run my targets individually!"

.PHONY: dev
dev: $(VENV)/.installed
.PHONY: run
run: $(VENV)/.installed
	uv run it-depends $(ARGS)

$(VENV)/pyvenv.cfg:
	uv venv $(VENV)

$(VENV)/.installed: pyproject.toml $(VENV)/pyvenv.cfg
	uv pip install -e '.[$(EDITABLE_EXTRAS)]'
	touch $@

# Deterministic install: reproduce the exact dependency versions pinned in
# uv.lock instead of re-resolving from pyproject.toml (as `dev` does). Use this
# for CI, releases, and reproducing a known-good environment. `--locked` aborts
# with an error if uv.lock is out of sync with pyproject.toml, rather than
# silently updating the lockfile.
.PHONY: sync
sync:
	uv sync --locked $(foreach extra,$(INSTALL_EXTRA),--extra $(extra))
	touch $(VENV)/.installed

.PHONY: lint lint-style typecheck
lint: lint-style typecheck

lint-style: $(VENV)/.installed
	uv run ruff format --check
	uv run ruff check
	uv run interrogate -c pyproject.toml .

# Without an explicit target, ty infers the minimum from requires-python.
typecheck: $(VENV)/.installed
	uv run ty check $(if $(TY_PYTHON_VERSION),--python-version $(TY_PYTHON_VERSION)) src test

.PHONY: format
format:
	uv run ruff format && \
		uv run ruff check --fix

.PHONY: test tests
test tests: $(VENV)/.installed
	uv run pytest --timeout=600 --cov=$(PY_IMPORT) $(T) $(TEST_ARGS)
	uv run coverage report -m $(COV_ARGS)

.PHONY: integration
integration: $(VENV)/.installed
	uv run pytest --timeout=600 --runintegration --reruns 2 --reruns-delay 5 --cov=$(PY_IMPORT) $(TEST_ARGS)

.PHONY: doc
doc: $(VENV)/.installed
	uv run pdoc -o html $(PY_IMPORT)

.PHONY: package
package: $(VENV)/.installed
	uv build

.PHONY: test-package
test-package:
	@set -eu; \
	tmpdir=$$(mktemp -d); \
	trap 'rm -rf -- "$$tmpdir"' EXIT; \
	uv build --force-pep517 --python 3.13 --out-dir "$$tmpdir/dist"; \
	for archive in "$$tmpdir"/dist/*.whl "$$tmpdir"/dist/*.tar.gz; do \
		export UV_PROJECT_ENVIRONMENT="$$tmpdir/$${archive##*/}-venv"; \
		bin="$$UV_PROJECT_ENVIRONMENT/bin"; \
		uv sync --python 3.13 --locked --no-install-project; \
		uv pip install --python "$$bin/python" --no-deps "$$archive"; \
		uv pip check --python "$$bin/python"; \
		"$$bin/python" -I test/check_distribution.py "$$archive"; \
		"$$bin/it-depends" --help; \
	done

.PHONY: edit
edit:
	$(EDITOR) $(ALL_PY_SRCS)
