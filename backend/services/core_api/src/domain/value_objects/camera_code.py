"""The location-based Camera ID (``camera_code``, decision D-029).

Users see and copy this structured ID; the internal ``cameras.id`` UUID never changes, so alerts, recordings,
evidence, incidents and audit records stay linked when a camera is unassigned or reassigned.

    Indoor building:            <BUILDING_CODE>-F<FLOOR>-<AREA_CODE>-<SEQ>     SEN-F02-BP-001
    Outdoor perimeter:          <PERIMETER_CODE>-OUT-<AREA_CODE>-<SEQ>         PER-OUT-MG-001
    Indoor, no floor chosen:    <BUILDING_CODE>-ALL-<AREA_CODE>-<SEQ>          SEN-ALL-BP-001
    No area chosen:             ...-GEN-<SEQ>                                  SEN-F02-GEN-001, PER-OUT-GEN-001

The location names have no separate code field, so every segment is derived **deterministically** from the names
and the floor level:

* **Building, perimeter, area:** one word → its first three letters (``Senate`` → ``SEN``, ``Perimeter`` →
  ``PER``); several words → their initials, a number kept whole (``Basement Parking`` → ``BP``, ``Main Gate`` →
  ``MG``, ``Block 12`` → ``B12``). Accents are folded; "of", "the", "and" are skipped. A name with no Latin letter
  or digit falls back to ``BLD`` / ``PER`` / ``AR``.
* **Floor:** ``F`` and the floor level with two digits (``F02``, ground ``F00``), basements ``FB01``. A floor
  without a level uses its name: ``Floor 2`` → ``F02``, ``Mezzanine`` → ``FMEZ``.
* **Fallback segments:** ``ALL`` when an indoor building is chosen without a floor, ``GEN`` when no area is chosen.
* **Sequence:** at least three digits. The database keeps one counter per exact place (building, floor, area;
  ``camera_code_sequences``, migration 0035); it only ever increases, so a number is never handed out twice and an
  ID that was unassigned or replaced is never reused. A prefix belongs to one place only: when a second place's
  names abbreviate to a prefix another place already has (*Main Gate* and *Maintenance Garage*, both ``MG``), the
  second place gets the next free variant of the last segment (``PER-OUT-MG2``), with its own ``001, 002, …``. A
  place keeps the prefix of its first Generate ID.
"""

import re
import unicodedata
from dataclasses import dataclass
from uuid import UUID

from src.domain.exceptions.domain_errors import ValidationFailed

OUTDOOR_SEGMENT = "OUT"
WHOLE_BUILDING_SEGMENT = "ALL"
NO_AREA_SEGMENT = "GEN"
SEQUENCE_WIDTH = 3
MAX_SEGMENT = 8

_SKIPPED = frozenset({"OF", "THE", "AND"})
_FLOOR_WORDS = frozenset({"FLOOR", "LEVEL", "FL", "LVL"})
_CODE = re.compile(r"^(?P<prefix>[A-Z0-9]{1,8}-[A-Z0-9]{1,8}-[A-Z0-9]{1,8})-(?P<seq>[0-9]{3,9})$")


def _words(name: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").upper()
    return re.findall(r"[A-Z0-9]+", folded)


def name_segment(name: str, fallback: str) -> str:
    """The code segment of a building, perimeter or area name (see the module docstring)."""
    words = _words(name)
    kept = [w for w in words if w not in _SKIPPED] or words
    if not kept:
        return fallback
    if len(kept) == 1:
        word = kept[0]
        return word[:4] if word.isdigit() else word[:3]
    segment = "".join(w[:3] if w.isdigit() else w[0] for w in kept)
    return segment[:6]


def floor_segment(name: str, level: int | None) -> str:
    """``F`` + the floor level (``F02``, basements ``FB01``), or derived from the name without a level."""
    if level is not None:
        return f"F{level:02d}" if level >= 0 else f"FB{-level:02d}"
    words = [w for w in _words(name) if w not in _FLOOR_WORDS]
    if len(words) == 1 and words[0].isdigit():
        return f"F{int(words[0][:3]):02d}"
    return "F" + name_segment(" ".join(words), "X")[:5]


@dataclass(frozen=True, slots=True)
class PlaceKey:
    """The exact place a Camera ID counter belongs to (decision D-029, migration 0035)."""

    building_id: UUID
    floor_id: UUID | None = None
    area_id: UUID | None = None


MAX_PREFIX_VARIANTS = 99


def prefix_variants(base: str) -> list[str]:
    """``base`` first, then ``…-MG2``, ``…-MG3`` …: the last segment gets a number (kept within its 8 characters)."""
    head, _, last = base.rpartition("-")
    variants = [base]
    for n in range(2, MAX_PREFIX_VARIANTS + 1):
        suffix = str(n)
        variants.append(f"{head}-{last[: MAX_SEGMENT - len(suffix)]}{suffix}")
    return variants


@dataclass(frozen=True, slots=True)
class CodeLocation:
    """What the Camera ID is derived from: the target building or perimeter, optional floor, optional area."""

    building_name: str
    outdoor: bool
    floor_name: str | None = None
    floor_level: int | None = None
    area_name: str | None = None


def code_prefix(location: CodeLocation) -> str:
    """Everything before the sequence number, e.g. ``SEN-F02-BP``."""
    building = name_segment(location.building_name, "PER" if location.outdoor else "BLD")
    if location.outdoor:
        middle = OUTDOOR_SEGMENT
    elif location.floor_name is not None:
        middle = floor_segment(location.floor_name, location.floor_level)
    else:
        middle = WHOLE_BUILDING_SEGMENT
    area = NO_AREA_SEGMENT if location.area_name is None else name_segment(location.area_name, "AR")
    return f"{building}-{middle}-{area}"


def format_code(prefix: str, sequence: int) -> str:
    return f"{prefix}-{sequence:0{SEQUENCE_WIDTH}d}"


def parse_code(value: str) -> tuple[str, int]:
    """(prefix, sequence) of a Camera ID as typed or pasted (case and outer spaces ignored)."""
    match = _CODE.match(value.strip().upper())
    if match is None:
        raise ValidationFailed(
            "This is not a valid Camera ID. Use Generate ID to create one.", code="INVALID_CAMERA_CODE"
        )
    return match["prefix"], int(match["seq"])
