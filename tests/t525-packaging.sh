#!/usr/bin/env bash
# The packages ship what `soil install` reads, and the .deb's postinst
# mutates nothing.
#
# A host installed from the tarball gets its modules by copying `modules/`
# beside `src/` (hostprep._modules_source), so a tarball without `modules/`
# installs a host with no modules and no complaint. The .deb stages the
# same tree into /usr/lib/guarden, and its postinst must not converge the
# host: `soil install --apply` is the operator's deliberate step (README
# "From the scripts"), while the unattended path is tools/install.sh,
# which an operator runs by name. The postinst prints that command instead
# of running soil, and hides nothing behind `|| true`.

. "$(dirname "$0")/lib.sh"

WORK="$GUARDEN_FIXTURES/t525"
mkdir -p "$WORK"

# --- the tarball carries modules, templates and the package list -----------

rm -rf "$GUARDEN_ROOT/dist"
run bash "$GUARDEN_ROOT/packaging/build-tarball.sh"
assert_exit 0

tarball=$(ls "$GUARDEN_ROOT"/dist/guarden-*.tar.gz)
[ -f "$tarball" ] || _fail "no tarball under $GUARDEN_ROOT/dist"

run tar -tzf "$tarball"
assert_exit 0
assert_stdout_has "modules/gate-traefik/module.toml"
assert_stdout_has "packages/packages.toml"
assert_stdout_has "src/guarden/templates/guarden.toml"
assert_stdout_has "tools/install.sh"

mkdir -p "$WORK/tar"
run tar -xzf "$tarball" -C "$WORK/tar"
assert_exit 0
tree=$(ls -d "$WORK"/tar/guarden-*)

run diff -r "$GUARDEN_ROOT/modules" "$tree/modules"
assert_exit 0
run diff -r "$GUARDEN_ROOT/src/guarden/templates" "$tree/src/guarden/templates"
assert_exit 0
run cmp -s "$GUARDEN_ROOT/packages/packages.toml" "$tree/packages/packages.toml"
assert_exit 0

tarver=${tree##*/guarden-}
assert_file_has "$tree/VERSION" "$tarver"

# --- the .deb carries the same tree, at the same version -------------------

run bash "$GUARDEN_ROOT/packaging/build-deb.sh"
assert_exit 0

deb=$(ls "$GUARDEN_ROOT"/dist/guarden_*_all.deb)
[ -f "$deb" ] || _fail "no .deb under $GUARDEN_ROOT/dist"

debver=$(dpkg-deb -f "$deb" Version)
[ "$debver" = "${tarver}-1" ] || _fail "deb version $debver is not tarball version $tarver-1"

run dpkg-deb -c "$deb"
assert_exit 0
assert_stdout_has "usr/lib/guarden/modules/gate-traefik/module.toml"
assert_stdout_has "usr/lib/guarden/templates/guarden.toml"
assert_stdout_has "usr/lib/guarden/packages/packages.toml"
assert_stdout_has "usr/lib/guarden/bin/soil"
assert_stdout_has "usr/bin/soil"

# --- installing the .deb names the next command and converges nothing ------

rm -rf /usr/lib/guarden
rm -f /etc/guarden/guarden.toml /usr/bin/soil /usr/bin/weedr /usr/bin/loom \
    /usr/bin/roots /usr/bin/twig /usr/bin/furrow /usr/bin/hose /usr/bin/stakes

run dpkg -i "$deb"
assert_exit 0
assert_stdout_has "soil install --apply"
assert_file_missing /etc/guarden/guarden.toml

run diff -r "$GUARDEN_ROOT/modules" /usr/lib/guarden/modules
assert_exit 0
run diff -r "$GUARDEN_ROOT/src/guarden/templates" /usr/lib/guarden/templates
assert_exit 0
run cmp -s "$GUARDEN_ROOT/packages/packages.toml" /usr/lib/guarden/packages/packages.toml
assert_exit 0
assert_file_exists /usr/lib/guarden/installed-files

run env -u PYTHONPATH /usr/bin/soil --help
assert_exit 0
assert_stdout_has "soil"

# An installed host with no checkout reads its own modules and does not warn.
rm -rf /usr/local/src/guarden
run env -u PYTHONPATH /usr/bin/soil install --check
assert_exit 1
if grep -q 'no modules directory' "$GUARDEN_STDERR"; then
    _fail "an installed host warns about its modules"
fi

# --- soil says when the modules beside its source tree are missing ---------

partial="$WORK/partial"
mkdir -p "$partial"
cp -a "$GUARDEN_ROOT/src" "$partial/src"
cp -a "$GUARDEN_ROOT/packages" "$partial/packages"

guarden_prefix "$WORK/host"

run env "PYTHONPATH=$partial/src" python3 -m guarden.soil install --check
assert_exit 1
assert_stderr_has "warning: no modules directory beside"
warnings=$(grep -c '^warning: no modules directory' "$GUARDEN_STDERR" || true)
[ "$warnings" = 1 ] || _fail "the missing-modules warning fired $warnings times, not once"

echo "t525-packaging: ok"
