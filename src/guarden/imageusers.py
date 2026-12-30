"""Who a service's images run as: the user each image declares, the answer in the record, and
the one `UserNS=` line that pins it."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from guarden import (
    conf,
    errors,
    images,
    paths,
    registry,
    render,
    tool,
    units,
    unitsource,
    users,
)
from guarden import manifest as manifest_mod
from guarden import modules as modules_mod
from guarden import overrides as overrides_mod


def ensure_owner_line(name: str, escaped_ref: str | None = None) -> None:
    """Probe what the record does not answer yet, record it, and put guarden's
    `UserNS=` line where the generator reads it, before the units are started.

    `weedr service start` calls this in front of `start_units`. A first start
    probes each DISTINCT image the installed units name, as the service user,
    and writes the answers into the registry — `owner_uid`/`owner_gid` for a
    service whose units name one image, those plus a per-unit `owner_units` map
    when they name several. A service whose images disagree is refused, because
    a pod shares one user namespace, and a unit whose image cannot be read or
    resolved raises the probe's one line rather than being skipped.

    **The line is a DROP-IN on the pod, and not a line in either base unit**
    (`<pod>.pod.d/50-guarden-keepid.conf` in the uid-scoped search path), which
    is what lets an admin's own `90-admin.conf` override it by name order alone.
    It is all an answer changes, so it is written here and nothing is rendered:
    the instances of a service share one home and one record, and a render at the
    start would read the files and the answer of whichever deployed last.

    A later start finds every unit answered and does not probe again. An edited
    record is written through rather than overwritten by a second probe, a unit
    a re-ingest added (or an image that changed) is the probe's condition again,
    and a record with the probe removed is probed again.

    A module-installed service is rendered first when the shipped module source's
    wanted container set, source fingerprint, or host-path mount allows differ
    from what is installed.
    """
    record = registry.load(name)
    if record is None:
        raise errors.GuardenError(
            f"{name} has no registry entry, so there is nothing to start",
            errors.HOST_NOT_AS_ASSUMED,
        )
    if _module_render_needed(name, record, escaped_ref):
        units.install(modules_mod.source_of(record.installed_by, name), name, escaped_ref)
    plan = _owner_plan(name, record, escaped_ref)
    if plan:
        probed = {reference: _probe_image(name, reference) for reference in plan}
        with conf.lock(f"record-{name}", "registry"):
            current = registry.load(name)
            if current is None:
                raise errors.GuardenError(
                    f"{name} lost its registry entry while its image user was being probed",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            _record_owners(current, name, escaped_ref, probed)
            registry.save(current, (0, users.group_id(units.GUARDEN_GROUP)))
        record = current
    unit_images = installed_images(name, escaped_ref)
    pin = render.pin_of(
        [
            (stem, image, record.answer_for(stem, image))
            for stem, image in sorted(unit_images.items())
        ]
    )
    if pin is not None:
        for stem, unit in _installed_units(name, escaped_ref).items():
            render.refuse_pinned_user(unit, pin, f"{name}: the unit {stem}.container")
    _pin_pods(record, escaped_ref, pin)


def _refuse_no_pod(name: str, pods: list[str], pin: str | None) -> None:
    if pin is not None and not pods:
        raise errors.GuardenError(
            f"{name}: its image user needs the line UserNS={pin}, and its units declare no "
            f"pod to carry it; deploy it again from a manifest",
            errors.HOST_NOT_AS_ASSUMED,
        )


def _pin_pods(record, escaped_ref: str | None, pin: str | None) -> None:
    """Guarden's own drop-in on each installed pod: exactly this pin, or no file.

    A template-created service has no pod, and none is needed while its images run
    as root.
    """
    name = record.service
    pods = units.pods_of(name, escaped_ref)
    _refuse_no_pod(name, pods, pin)
    for pod in pods:
        entry = units.entry_stem(pod, escaped_ref)
        target = paths.admin_pod_dropin_dir(record.uid, entry) / paths.KEEPID_DROPIN
        if pin is None:
            units.remove_admin_dropin(target)
        else:
            units.write_admin_dropin(target, render.pin_dropin(name, pin))


def _module_render_needed(name: str, record, escaped_ref: str | None) -> bool:
    if not record.installed_by:
        return False
    shipped = modules_mod.source_of(record.installed_by, name)
    if not manifest_mod.in_tree(shipped).is_file():
        return False
    quadlet = shipped / ".guarden" / "quadlet"
    if quadlet.is_dir():
        wanted = sorted(path.stem for path in quadlet.glob("*.container"))
        if wanted != units.units_of(name, escaped_ref):
            return True
    granted = overrides_mod.load(name).mounts
    if any(mount not in granted for mount in units.host_mounts(shipped)):
        return True
    if any(mount in units.RETIRED_MOUNTS.get(name, ()) for mount in granted):
        return True
    return record.source_hash != units.module_source_hash(shipped)


_ROOT_DECLARATIONS = frozenset({"", "0", "root"})


def _installed_units(name: str, escaped_ref: str | None) -> dict[str, unitsource.Unit]:
    directory = units.unit_dir(name, escaped_ref)
    return {
        stem: unitsource.parse(directory / f"{stem}.container")
        for stem in units.units_of(name, escaped_ref)
    }


def images_of(name: str, declared: dict[str, unitsource.Unit]) -> dict[str, str]:
    """The image each unit names, or the reference this service's build tags."""
    return {
        stem: (unit.one("Container", "Image") or "").strip() or images.reference_for(name)
        for stem, unit in declared.items()
    }


def refuse_image_users(
    name: str,
    record,
    declared: dict[str, unitsource.Unit],
    images_named: dict[str, str],
    candidates: dict[str, str] | None = None,
) -> str | None:
    """What a start would refuse about the images' users, asked while the old version runs.
    Returns the pin that start would write.

    `candidates` maps an image to the tag its build has just made. The answers are not
    recorded: the start reads them from the image it runs.
    """
    candidates = candidates or {}
    probed: dict[str, tuple[int, int]] = {}
    answers = []
    for stem, image in sorted(images_named.items()):
        pair = None if image in candidates else record.answer_for(stem, image)
        if pair is None:
            if image not in probed:
                tag = candidates.get(image, image)
                try:
                    probed[image] = _probe_image(name, tag)
                except errors.GuardenError as exc:
                    raise errors.GuardenError(
                        exc.message.replace(tag, image), exc.code
                    ) from None
            pair = probed[image]
        answers.append((stem, image, pair))
    pin = render.pin_of(answers)
    if pin is not None:
        for stem, unit in sorted(declared.items()):
            render.refuse_pinned_user(unit, pin, f"{name}: the unit {stem}.container")
    return pin


def refuse_installed_users(name: str, record, escaped_ref: str | None) -> None:
    """`refuse_image_users` for the installed units. Every image is read again: the record's
    answer may be from the image a reference named before."""
    named = installed_images(name, escaped_ref)
    pin = refuse_image_users(
        name, record, _installed_units(name, escaped_ref), named,
        {image: image for image in named.values()},
    )
    _refuse_no_pod(name, units.pods_of(name, escaped_ref), pin)


def _is_root_declaration(declared: str) -> bool:
    """Whether `Config.User` declares container root, in any of its spellings."""
    return declared.partition(":")[0] in _ROOT_DECLARATIONS


def installed_images(name: str, escaped_ref: str | None) -> dict[str, str]:
    """Every installed unit and the image it names, keyed by unit.

    The probe's question is per unit: two units of one service may
    name two images, and each image's user is its own answer, so this is the
    lookup the plan and the record are both built from — not the first file the
    directory hands back. A unit that names no image is answered the reference
    its own build tags (images.reference_for), which is the fallback the
    single-image probe gave the whole directory.
    """
    return images_of(name, _installed_units(name, escaped_ref))


def _owner_plan(name: str, record, escaped_ref: str | None) -> list[str]:
    """The images a probe still owes this record, and `[]` when it owes none.

    Not probed at all (`owner_uid is None`) is every distinct image in the
    directory; after that, only the units the record does not answer: one it
    holds no entry for, or one whose `Image=` has changed since its pair was
    read from that image.
    """
    unit_images = installed_images(name, escaped_ref)
    if record.owner_uid is None or record.owner_gid is None:
        return sorted(set(unit_images.values())) or [images.reference_for(name)]
    return sorted(
        {image for stem, image in unit_images.items() if record.answer_for(stem, image) is None}
    )


def _record_owners(current, name: str, escaped_ref: str | None,
                   probed: dict[str, tuple[int, int]]) -> None:
    """Write the probe's answers into the record: the service-level anchor and,
    when the units name more than one image, the per-unit map the renderer
    answers each unit from.

    Two shapes on purpose. A service whose units name one image keeps exactly
    the record it has always had — `owner_uid`/`owner_gid`, the drift anchor
    (ticket 277) and the field an operator edits by hand — plus `owner_image`,
    so a unit that later names another image is the probe's condition again
    rather than a unit that pair answers. Only a service whose units DISAGREE
    grows `owner_units`, and its anchor stays the first unit's pair, so the
    single-number fields never disappear and never change meaning.
    """
    unit_images = installed_images(name, escaped_ref)
    pairs: dict[str, tuple[str, int, int]] = {}
    for stem, image in sorted(unit_images.items()):
        if image in probed:
            uid, gid = probed[image]
        else:
            held = current.answer_for(stem, image)
            if held is None:
                raise errors.GuardenError(
                    f"{name}: the registry entry holds no probed image user for the unit "
                    f"{stem} after the probe, so that unit's line has no source",
                    errors.HOST_NOT_AS_ASSUMED,
                )
            uid, gid = held
        pairs[stem] = (image, uid, gid)
    render.pin_of(
        [(stem, image, (uid, gid)) for stem, (image, uid, gid) in pairs.items()]
    )
    if pairs and len({image for image, _, _ in pairs.values()}) > 1:
        image, uid, gid = pairs[sorted(pairs)[0]]
        current.owner_uid, current.owner_gid = uid, gid
        current.owner_image = image
        current.owner_units = {
            stem: registry.OwnerUnit(image=owned, uid=owned_uid, gid=owned_gid)
            for stem, (owned, owned_uid, owned_gid) in sorted(pairs.items())
        }
        return
    if pairs:
        image, uid, gid = next(iter(pairs.values()))
    else:
        image = images.reference_for(name)
        uid, gid = probed[image]
    current.owner_uid, current.owner_gid = uid, gid
    current.owner_image = image
    current.owner_units = {}


def invalidate_owner(name: str, references: list[str]) -> None:
    """Take the probe's answer away from a rebuilt image, so the next start is
    the probe's condition again for the units that name it.

    `owner_image` records the REFERENCE and the build re-tags it, which is
    why the reference is not an anchor: whatever the record holds for one of
    `references` was read from the image that tag used to point at. Under the
    registry lock and re-read inside it, the way every other registry writer
    does it (spec 3.5) — a start probing this record must not have its answer
    overwritten by a copy read before the build finished.

    Two shapes, matching what the record holds. The scalar anchor goes whole:
    `owner_uid`, `owner_gid` and `owner_image` are ONE answer, and a record
    missing the uid is the probe's condition for every image. A per-unit entry
    goes only for the image it names, so a service whose other unit names an
    untouched image keeps that pair — and the probe's plan then asks for the
    rebuilt one alone.
    """
    with conf.lock(f"record-{name}", "registry"):
        record = registry.load(name)
        if record is None:
            return
        stale = {images.full(reference) for reference in references}
        touched = False
        if record.owner_image and images.full(record.owner_image) in stale:
            record.owner_uid = None
            record.owner_gid = None
            record.owner_image = None
            touched = True
        for stem, entry in list(record.owner_units.items()):
            if images.full(entry.image) in stale:
                del record.owner_units[stem]
                touched = True
        if touched:
            registry.save(record, (0, users.group_id(units.GUARDEN_GROUP)))


def _probe_image(name: str, reference: str) -> tuple[int, int]:
    """The uid and gid THIS image declares, read at first start — one image at
    a time, because a service's units may name several.

    `podman image inspect` gives `Config.User` — a number, a `uid:gid`, a name,
    or nothing — and every shape is resolved by ONE table:

        `Config.User`     the answer
        ----------------  --------------------------------------------------
        empty             the entrypoint's handoff, else (0, 0)
        `0`, `root`       the same row: one declaration, one path
        a number          that uid; its gid from `:gid`, its passwd row, or 0
        a name            that passwd row, then `:group` or the row's own gid

    The last two rows read the image's OWN `/etc/passwd` and `/etc/group`, by
    running the image as container root: a probe that started the container as
    the declared user could not answer the one case that matters, an image
    whose declared user does not exist in it. A missing image is pulled first,
    once, because the start that asked for it needs the image either way.

    Exit `1` when the image is not on the host and cannot be pulled — the
    filesystem — and `2` when the image names a user or group it does not
    carry, or a uid or gid field of those files is not the number it has to
    be: the declaration is the input, and it is rejected where it is
    visible. Every one of these is one line naming the service (spec 1.2).
    """
    user, entrypoint, command = _image_config(name, reference)
    declared = user
    if _is_root_declaration(declared):
        handoff = _entrypoint_user(name, reference, [*entrypoint, *command])
        if handoff is None:
            return (0, 0)
        declared = handoff
    uid_text, separator, gid_text = declared.partition(":")
    if _is_number(uid_text):
        uid = int(uid_text)
        if separator:
            if _is_number(gid_text):
                return (uid, int(gid_text))
            group = _image_file(name, reference, "/etc/group")
            if group is None:
                raise _cannot_run(name, reference, gid_text)
            found = _named(group, gid_text)
            if found is None:
                raise _no_such_group(name, reference, gid_text)
            where = f"the gid of the group {gid_text!r} in /etc/group"
            return (uid, _number(name, reference, found[2], where))
        passwd = _image_file(name, reference, "/etc/passwd")
        if passwd is None:
            raise _cannot_run(name, reference, declared)
        entry = _uid_entry(passwd, uid)
        if entry is not None:
            where = f"the gid of uid {uid} in /etc/passwd"
            return (uid, _number(name, reference, entry[3], where))
        return (uid, 0)
    passwd = _image_file(name, reference, "/etc/passwd")
    if passwd is None:
        raise _cannot_run(name, reference, declared)
    entry = _named(passwd, uid_text)
    if entry is None:
        raise errors.GuardenError(
            f"{name}: the image {reference} declares the user {declared!r}, which its "
            "/etc/passwd does not name",
            errors.REJECTED_INPUT,
        )
    uid_where = f"the uid of the user {uid_text!r} in /etc/passwd"
    uid_text_read = _row_field(name, reference, entry, 2, "uid", "/etc/passwd", uid_text)
    if not separator:
        gid_where = f"the gid of the user {uid_text!r} in /etc/passwd"
        gid_text_read = _row_field(name, reference, entry, 3, "gid", "/etc/passwd", uid_text)
        return (_number(name, reference, uid_text_read, uid_where),
                _number(name, reference, gid_text_read, gid_where))
    uid = _number(name, reference, uid_text_read, uid_where)
    if _is_number(gid_text):
        return (uid, int(gid_text))
    group = _image_file(name, reference, "/etc/group")
    if group is None:
        raise _cannot_run(name, reference, gid_text)
    found = _named(group, gid_text)
    if found is None:
        raise _no_such_group(name, reference, gid_text)
    where = f"the gid of the group {gid_text!r} in /etc/group"
    return (uid, _number(name, reference, found[2], where))


def warn_root_magic(name: str, reference: str) -> None:
    """Warn if the image's entrypoint uses su-exec/gosu to drop privileges.

    Under rootless podman, setgroups() is rejected (EPERM), so the container
    exits immediately. The warning tells the operator to use an entrypoint
    override in their manifest instead.

    Called from `weedr service start` after `ensure_owner_line`. Never fails
    the start — a warning only.
    """
    try:
        user, entrypoint, command = _image_config(name, reference)
        handoff = _entrypoint_user(name, reference, [*entrypoint, *command])
        if handoff:
            sys.stderr.write(
                f"warning: {name}'s image {reference} uses su-exec/gosu to drop "
                f"to {handoff}; this fails under rootless podman "
                f"(setgroups: EPERM). Add an `entrypoint:` override to "
                f".guarden/service.yml to bypass it.\n"
            )
    except errors.GuardenError:
        pass


def template_nonroot_uid(template_dir: Path) -> tuple[int, int] | None:
    """Whether the template ships an image that runs as a non-root user.

    Inspects each ``.container`` file's ``Image=`` as root, pulling once if the
    image is not present locally. Returns the first non-root ``(uid, gid)``
    found, or ``None`` when every image is root-like, not declared, or could
    not be inspected.
    """
    for path in sorted(template_dir.rglob("*.container")):
        unit = unitsource.parse(path)
        image = unit.one("Container", "Image")
        if not image or not image.strip():
            continue
        reference = image.strip()
        result = tool.call(["podman", "image", "inspect", reference])
        if not result.ok:
            result = tool.call(["podman", "pull", reference], limit=tool.LONG_LIMIT)
            if not result.ok:
                continue
            result = tool.call(["podman", "image", "inspect", reference])
            if not result.ok:
                continue
        try:
            document = json.loads(result.stdout)
        except ValueError:
            continue
        items = document if isinstance(document, list) else [document]
        for item in items:
            if not isinstance(item, dict):
                continue
            config = item.get("Config") or {}
            if not isinstance(config, dict):
                continue
            user = config.get("User")
            if isinstance(user, int):
                if user == 0:
                    continue
                return (user, 0)
            if not isinstance(user, str):
                user = ""
            user = user.strip()
            if not user or _is_root_declaration(user):
                continue
            uid_text, _, gid_text = user.partition(":")
            if not _is_number(uid_text):
                continue
            uid = int(uid_text)
            if uid == 0:
                continue
            if _is_number(gid_text):
                return (uid, int(gid_text))
            return (uid, 0)
    return None


def _row_field(name: str, reference: str, row: list[str], index: int, field: str,
               database: str, subject: str) -> str:
    """One field of a passwd or group row, or a refusal when the row does not
    carry it.

    A row is a list of fields, and the resolver reads the uid at index 2 and
    the gid at index 3 of a passwd row. A row that stops short of them —
    `app:x:1000` names a user and a uid and no gid — says nothing about the
    gid the container would run with, so it is the image's own declaration and
    it is incomplete.

    **A missing field is the same class as a field that is not a number**, and
    the refusal is the same refusal: one line naming the service, the
    database and the field, exit `2` (spec 1.2). The difference is only that
    the missing one was an `IndexError` out of the probe — a traceback where
    the spec promises one line — while the other was already refused
    (measured: `app:x:1000` came back as `IndexError: list index out of
    range` from `entry[3]`).
    """
    if len(row) > index:
        return row[index]
    raise errors.GuardenError(
        f"{name}: the image {reference} carries {subject!r} in its {database} without "
        f"a {field}, and a uid or a gid is a field of that row",
        errors.REJECTED_INPUT,
    )


def _cannot_run(name: str, reference: str, declared: str) -> errors.GuardenError:
    """The image could not be run to resolve the name it declares: the host
    cannot execute what it is being asked about (spec 1.2, exit 1)."""
    return errors.GuardenError(
        f"{name}: the image {reference} declares {declared!r} and could not be run to "
        f"resolve it",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _no_such_group(name: str, reference: str, group: str) -> errors.GuardenError:
    return errors.GuardenError(
        f"{name}: the image {reference} declares the group {group!r}, which its "
        "/etc/group does not name",
        errors.REJECTED_INPUT,
    )


def _is_number(value: str) -> bool:
    """Whether a uid or gid field is a number — THE predicate, the one every
    field the resolver reads goes through: both halves of `Config.User` and
    every uid/gid field of the image's own `/etc/passwd` and `/etc/group`.

    `isdecimal`, not `isdigit`: every decimal digit is one `int()` accepts
    (`int('٣')` is 3), while `isdigit` also counts the superscripts and
    fractions `int()` refuses — `'²'.isdigit()` is True and `int('²')`
    raises ValueError. A guard that is a strict superset of the `int()` behind
    it lets a field through the guard and kills it in the conversion, which is
    what an image-controlled field did: a passwd uid of `²` walked out of
    `weedr service start` as a traceback instead of the refusal it is
    (measured).
    """
    return value.isdecimal()


def _number(name: str, reference: str, value: str, where: str) -> int:
    """One uid or gid field read out of the image's OWN passwd or group.

    Every one of them is a field of a file the image wrote, so a field that is
    not a number is the image's declaration rejected where it is visible: an
    `int()` allowed to raise instead walks out of the probe as a traceback, and
    the probe promises one line naming the service (spec 1.2). The check is
    `_is_number` and not a `try`, because the same predicate decides which
    fields the resolver treats as numbers at all — and while that predicate
    was `isdigit` the equivalence was false, `isdigit` being a superset of
    what `int()` takes (see `_is_number`).
    """
    if not _is_number(value):
        raise errors.GuardenError(
            f"{name}: the image {reference} carries {value!r} as {where}, and a uid "
            "or a gid is a number",
            errors.REJECTED_INPUT,
        )
    return int(value)


def _named(document: str, name: str) -> list[str] | None:
    """A passwd or group record by its name, or `None` when the databases do
    not carry one.

    **A row is only a row for the fields it carries.** The passwd row
    `app:x:1000` names a user and a uid and stops: the gid the container
    would run with is a field of that row which the row does not carry, and
    the caller read it out of the row unguarded — so the short row came back
    as an `IndexError` out of `weedr service start` (measured), a
    traceback where spec 1.2 promises one line.

    A missing field is the same class of the image's own declaration as a
    field that is not a number, and the refusal is the same refusal.
    So the reader answers with the row it found and the CALLER
    checks that the row carries the fields it is about to read, naming the
    service and the field when it does not.
    """
    for line in document.splitlines():
        fields = line.split(":")
        if len(fields) >= 3 and fields[0] == name:
            return fields
    return None


def _uid_entry(passwd: str, uid: int) -> list[str] | None:
    for line in passwd.splitlines():
        fields = line.split(":")
        if len(fields) >= 4 and fields[2] == str(uid):
            return fields
    return None


def _image_config(name: str, reference: str) -> tuple[str, list[str], list[str]]:
    """`Config.User`, `Config.Entrypoint` and `Config.Cmd` from the service
    user's own store, pulling once if the image is not there yet.

    The whole `inspect` document rather than a `--format` template: the three
    fields are three shapes (a string and two lists) and JSON is the one
    spelling that carries all three without the template's own escaping
    standing between the value and the reader. All three from one call because
    the empty-user case needs the other two."""
    result = images.podman(name, "image", "inspect", reference)
    if not result.ok:
        pull = images.podman(name, "pull", reference)
        if not pull.ok:
            raise errors.GuardenError(
                f"{name}: the image {reference} is not in {name}'s podman store and podman "
                f"pull failed: {_detail(pull)}",
                errors.HOST_NOT_AS_ASSUMED,
            )
        result = images.podman(name, "image", "inspect", reference)
        if not result.ok:
            raise errors.GuardenError(
                f"{name}: podman could not read {reference} after pulling it: {_detail(result)}",
                errors.HOST_NOT_AS_ASSUMED,
            )
    try:
        document = json.loads(result.stdout)
    except ValueError as exc:
        raise errors.GuardenError(
            f"{name}: podman image inspect {reference} answered a document that is not JSON: "
            f"{errors.oneline(str(exc))}",
            errors.HOST_NOT_AS_ASSUMED,
        ) from None
    items = document if isinstance(document, list) else [document]
    for item in items:
        if not isinstance(item, dict):
            continue
        config = item.get("Config") or {}
        if not isinstance(config, dict):
            continue
        user = config.get("User")
        return (
            user.strip() if isinstance(user, str) else "",
            _strlist(config.get("Entrypoint")),
            _strlist(config.get("Cmd")),
        )
    raise errors.GuardenError(
        f"{name}: podman image inspect {reference} carries no Config to read a user from",
        errors.HOST_NOT_AS_ASSUMED,
    )


def _strlist(value) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return []


_HANDOFF_TARGET = r"(?:[A-Za-z_][A-Za-z0-9_.\-]*|\d+)(?::(?:[A-Za-z_][A-Za-z0-9_.\-]*|\d+))?"

_HANDOFF = re.compile(r"(?:^|[\s;|&])(?:gosu|su-exec)\s+(" + _HANDOFF_TARGET + ")")

_HANDOFF_COMMANDS = frozenset({"gosu", "su-exec"})

_HANDOFF_USER = re.compile(_HANDOFF_TARGET)


def _entrypoint_user(name: str, reference: str, argv: list[str]) -> str | None:
    """The user the entrypoint hands execution to, and only that.

    Asked of the words of `Entrypoint`/`Cmd` first — `sh -c 'exec gosu app …'`
    carries the name inside one element, and the exec form
    `["su-exec", "app", …]` carries it as the word after a bare handoff
    command, with or without a `user:group` spec — and then of every `.sh`
    script ANY of those words names, at whatever position it sits: the stock
    supervisor shape
    `["/sbin/tini", "--", "/docker-entrypoint.sh"]` names its script second,
    and a read gated on `argv[0].endswith(".sh")` never opened it, so the
    probe answered "no handoff" from having looked at nothing. **Only a `.sh`
    name is read**: a word naming a script that does not end in `.sh` is not
    opened, because reading every argv element as a script would refuse every
    image — the gate is the code's narrowing, and it is the narrowing this
    docstring states. A passwd row
    alone is never the answer: an entrypoint that is the application itself
    declares nothing to hand off to, and choosing a row would pin the line
    onto a uid nobody asked for. None means "no defensible user", which the
    caller records as root — a script that could not be READ raises instead,
    because that is the host failing to answer and not an answer of "nobody".
    """
    for index, word in enumerate(argv):
        if word in _HANDOFF_COMMANDS:
            if index + 1 < len(argv) and _HANDOFF_USER.fullmatch(argv[index + 1]):
                return argv[index + 1]
            continue
        found = _HANDOFF.search(word)
        if found:
            return found.group(1)
    for word in argv:
        if not word.endswith(".sh"):
            continue
        script = _image_file(name, reference, word)
        if script is None:
            raise _cannot_run(name, reference, word)
        found = _HANDOFF.search(script)
        if found:
            return found.group(1)
    return None


_RESOLVE_THEN_CAT = """found=$(command -v "$1")
if [ -n "$found" ]; then
    target=$found
else
    target=$1
fi
cat -- "$target"
"""


def _image_file(name: str, reference: str, path: str) -> str | None:
    """The image's own file, read by running the image as container root —
    `--user 0` and not the declared user, for the reason _probe_image gives.

    `None` is a read that FAILED and never an answer: podman could not run,
    the file is not there, the name resolves to nothing. Every caller turns it
    into `_cannot_run`'s one line (spec 1.2), because reading it as "no such
    row / no handoff" is what settled the record on root while the host had
    simply not been able to look.

    A name with no slash goes through the shell above; a path — `/etc/passwd`,
    `/etc/group`, an entrypoint the image names absolutely — goes to `cat`
    verbatim, exactly as it always did.
    """
    if "/" in path:
        result = images.podman(
            name, "run", "--rm", "--user", "0", "--entrypoint", "cat", reference, path
        )
    else:
        result = images.podman(
            name,
            "run",
            "--rm",
            "--user",
            "0",
            "--entrypoint",
            "sh",
            reference,
            "-c",
            _RESOLVE_THEN_CAT,
            "sh",
            path,
        )
    if not result.ok:
        return None
    return result.stdout


def _detail(result) -> str:
    text = result.stderr.strip() or result.stdout.strip()
    return errors.oneline(text) or f"{result.argv[0]} exited {result.returncode}"
