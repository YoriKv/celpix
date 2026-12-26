"""What an entry reads through while a format it names is not installed.

A format id outlives the plugin or preset that provided it, and every reader of
one needs an id the registry has. So a missing format is replaced by a stand-in,
and the holder of the field, an :class:`~celpix.project.entry.Entry` or its
:class:`~celpix.project.entry.EntrySession`, records what it wanted. Three things
read the record: a save, which writes the wanted id (:func:`wanted_id`); the
repair pass, which puts it back once the registry has it
(:func:`~celpix.project.entrystate.repair_presets`); and undo, whose steps hold
wanted ids and land them against the registry of the moment (:func:`land_format`).

A record **stands** only while the field still holds its stand-in. A field that
holds anything else was given another format by the user, which is the answer.

``stand_ins`` mappings are replaced, never mutated: a copied session shares its
mapping with the original, and :class:`~celpix.project.projectfile.EntryDictMemo`
sees only a replacement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from celpix.core.errors import Stage

if TYPE_CHECKING:
    from celpix.core.document import ViewOptions
    from celpix.plugins.registry import Registry
    from celpix.project.entry import Entry, EntrySession

#: Every field, on a session or an entry, whose missing format is stood in for.
#: The byte stages an entry is *read* through (container, reshape, compression)
#: are not here: those keep their id and resolve at the point of use
#: (:meth:`~celpix.plugins.registry.Registry.resolve_stage`).
FORMAT_FIELDS: dict[str, Stage] = {
    "pixel_preset_id": Stage.INTERPRET_PIXEL,
    "palette_preset_id": Stage.INTERPRET_PALETTE,
    "palette_view_preset_id": Stage.INTERPRET_PALETTE,
    "preview_compression_id": Stage.COMPRESSION,
    "tilemap_preset_id": Stage.INTERPRET_TILEMAP,
}


@dataclass(frozen=True)
class StandIn:
    """``used`` is in the field because ``wanted`` is not installed."""

    wanted: str
    used: str


#: ``(tile offset, byte nudge, palette row)``: the view values counted in units
#: the format decides.
ViewPlace = tuple[int, int, int]


@dataclass(frozen=True)
class StandInView:
    """Where a view stood under the wanted format.

    A stand-in with other tile and palette sizes clamps these, so without the
    record a project opened and saved would lose its place. ``shown`` is where
    the stand-in's first draw left the view; once the view is anywhere else the
    user has moved it, and ``wanted`` no longer applies. ``None`` until drawn.
    """

    wanted: ViewPlace
    shown: ViewPlace | None = None


def usable_id(field: str, wanted: str, registry: Registry) -> str:
    """``wanted``, or what stands in for it where ``registry`` lacks it."""
    stage = FORMAT_FIELDS[field]
    if stage is Stage.COMPRESSION:
        return registry.resolve_stage(stage, wanted)[0]
    return registry.resolve_preset(stage, wanted)


def wanted_id(
    holder: Entry | EntrySession, field: str, shown: str | None = None
) -> str:
    """The id ``holder`` wants in ``field``: what a save writes and undo keeps.

    ``shown`` is the id to ask about where the caller has a newer one than the
    field, such as a picker's or the open document's.
    """
    if shown is None:
        shown = getattr(holder, field)
    record = holder.stand_ins.get(field)
    return record.wanted if record is not None and record.used == shown else shown


def is_stood_in(holder: Entry | EntrySession, field: str) -> bool:
    """Whether ``field`` holds a stand-in rather than a format somebody chose."""
    return wanted_id(holder, field) != getattr(holder, field)


def set_format(
    holder: Entry | EntrySession, field: str, wanted: str, used: str
) -> None:
    """Put ``used`` in ``field``, recorded as a stand-in where it is not
    ``wanted``."""
    setattr(holder, field, used)
    records = {k: v for k, v in holder.stand_ins.items() if k != field}
    if used != wanted:
        records[field] = StandIn(wanted, used)
    if records != holder.stand_ins:
        holder.stand_ins = records


def land_format(
    holder: Entry | EntrySession, field: str, wanted: str, registry: Registry
) -> str:
    """Give ``field`` the format ``wanted``, or its stand-in; the id that landed.

    The one way a pick, an undo or a redo sets one of these fields. Landing the
    stand-in already in the field keeps its record: the format did not move, and
    a step about something else (a palette offset, say) carries the shown id.
    """
    if is_stood_in(holder, field) and wanted == getattr(holder, field):
        return wanted
    used = usable_id(field, wanted, registry) if wanted else wanted
    set_format(holder, field, wanted, used)
    return used


def geometry_stood_in(entry: Entry) -> bool:
    """Whether the format that sizes ``entry``'s tiles or cells is a stand-in."""
    session = entry.session
    return is_stood_in(entry, "tilemap_preset_id") or (
        session is not None and is_stood_in(session, "pixel_preset_id")
    )


def view_place(view: ViewOptions) -> ViewPlace:
    return view.tile_offset, view.byte_nudge, view.palette_row


def wanted_place(entry: Entry, view: ViewOptions) -> ViewPlace:
    """``view``'s place as a save writes it: the wanted format's while the entry
    is on a stand-in and the view has not been moved."""
    place = view_place(view)
    session = entry.session
    record = session.stand_in_view if session is not None else None
    if record is None or not geometry_stood_in(entry):
        return place
    return record.wanted if record.shown in (None, place) else place
