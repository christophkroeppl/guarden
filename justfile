# guarden development tasks. `just` with no argument lists the recipes.

set shell := ["bash", "-euo", "pipefail", "-c"]

# list the recipes
default:
    @just --list

# run every scenario, each in a throwaway VM with the real tools (the first run builds the golden VM)
test:
    tests/lxc.sh provision
    python3 tests/scenarios/driver.py

# run one scenario: just test-one s3 [--keep] [--vm NAME] [--from STEP]
test-one scenario *args:
    @python3 tests/scenarios/driver.py "{{scenario}}" {{args}}

# build the golden VM without running anything against it
provision:
    tests/lxc.sh provision

# throw away the golden VM
deprovision:
    tests/lxc.sh destroy

# check that no program reaches past the standard library and python3-yaml/python3-jinja2
check:
    @if [ -x .venv/bin/python ]; then .venv/bin/python tools/check-deps; else python3 tools/check-deps; fi

# lint the programs with ruff (fails when ruff is not installed)
lint:
    @command -v ruff >/dev/null || { echo "error: ruff is not installed" >&2; exit 1; }
    ruff check src tools/check-deps tests

# resolve the root .env.schema and print it (reports, rather than fails, when varlock is absent)
env:
    @if command -v varlock >/dev/null; then varlock load -p .env.schema; else echo "varlock not installed"; fi

# run the lint, the unit tests and the scenarios
ci: lint unit test

# run the Python unit tests (tests/units/*.py)
unit:
    @py=python3; [ ! -x .venv/bin/python ] || py=.venv/bin/python; \
        PYTHONPATH=src "$py" -m unittest discover -s tests/units -p '*.py' -v

# throw the machine away and run the golden VM (minutes, manual)
golden-vm:
    tools/golden-vm

# build a source tarball (*.tar.gz) of guarden
package-tarball:
    packaging/build-tarball.sh

# build a Debian package (.deb) of guarden
package-deb:
    packaging/build-deb.sh

# build both packages
package: package-tarball package-deb

# build packages for CI
ci-package: package-tarball package-deb
