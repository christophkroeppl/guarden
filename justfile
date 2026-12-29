# guarden development tasks. `just` with no argument lists the recipes.

set shell := ["bash", "-euo", "pipefail", "-c"]

# list the recipes
default:
    @just --list

# run every scenario, each in a throwaway VM with the real tools (the first run builds the golden VM)
test:
    tests/lxc.sh provision
    python3 tests/scenarios/driver.py

# run one scenario: just test-one s3 (or one old suite: just test-one t30-create)
test-one pattern *args:
    @case "{{pattern}}" in s[0-9]) python3 tests/scenarios/driver.py "{{pattern}}" {{args}} ;; *) tests/lxc.sh run "{{pattern}}" {{args}} ;; esac

# cut a fresh machine per test file, whatever any suite declares
test-fresh:
    tests/lxc.sh run "" --fresh

# cut one machine for the whole run, whatever any suite declares
test-shared:
    tests/lxc.sh run "" --shared

# run the suites in the opposite order, on machines of their own
test-reverse:
    tests/lxc.sh run "" --reverse

# run every suite and record the results, inheriting nothing (what a release gate uses)
test-gate:
    tests/lxc.sh run "" --no-cache

# throw the recorded suite results away, keeping the golden
test-cache-clear:
    rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/guarden/suite-results"
    @echo "cleared the suite cache"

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

# run the lint, the unit tests and the VM test suite
ci: lint unit test

# run the Python unit tests (tests/units/*.py and the old tests/test_*.py)
unit:
    @py=python3; [ ! -x .venv/bin/python ] || py=.venv/bin/python; export PYTHONPATH=src; \
        rc=0; "$py" -m unittest discover -s tests/units -p '*.py' -v || rc=1; \
        "$py" -m unittest discover -s tests -p 'test_*.py' -v || rc=1; exit $rc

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
