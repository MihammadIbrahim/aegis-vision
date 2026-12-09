"""Decision D-029 domain rules without a database: MAC address normalization and search, the location-based Camera
ID (indoor, outdoor perimeter, no-floor and no-area fallbacks, sequence format and parsing) and the camera list
search / status filter."""

from uuid import uuid4

import pytest

from src.application.use_cases.camera_use_cases import CameraFilter, default_display_name
from src.domain.entities.camera import AssignmentStatus, Camera
from src.domain.exceptions.domain_errors import ValidationFailed
from src.domain.value_objects.camera_code import (
    CodeLocation,
    code_prefix,
    floor_segment,
    format_code,
    name_segment,
    parse_code,
    prefix_variants,
)
from src.domain.value_objects.location_path import LocationPath
from src.domain.value_objects.mac_address import mac_search_term, normalize_mac

# --- MAC address ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed",
    ["A4:14:37:2B:9C:01", "a4:14:37:2b:9c:01", "A4-14-37-2B-9C-01", "a4-14-37-2B-9c-01", "  A4:14:37:2b:9C:01  "],
)
def test_mac_addresses_are_normalized_to_upper_case_with_colons(typed: str) -> None:
    assert normalize_mac(typed) == "A4:14:37:2B:9C:01"


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "A4:14:37:2B:9C",  # five pairs
        "A4:14:37:2B:9C:01:02",  # seven pairs
        "A4:14:37-2B:9C:01",  # mixed separators
        "A414372B9C01",  # no separators
        "A4:14:37:2B:9C:0G",  # not hex
        "A4 14 37 2B 9C 01",
        "A4.14.37.2B.9C.01",
        "A4:14:37:2B:9C:1",
    ],
)
def test_invalid_mac_addresses_are_refused(typed: str) -> None:
    with pytest.raises(ValidationFailed) as refused:
        normalize_mac(typed)
    assert refused.value.code == "INVALID_MAC_ADDRESS"


@pytest.mark.parametrize(
    ("typed", "term"),
    [
        ("a4-14-37", "A4:14:37"),
        ("A4:14:37:2b:9c:01", "A4:14:37:2B:9C:01"),
        ("2b-9C-0", "2B:9C:0"),
        ("sen-f02", None),  # a Camera ID, not a MAC address
        ("a4", None),  # without a separator it is just text
        ("lobby", None),
        ("", None),
    ],
)
def test_search_terms_that_look_like_part_of_a_mac_address(typed: str, term: str | None) -> None:
    assert mac_search_term(typed) == term


# --- Location-based Camera ID ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "segment"),
    [
        ("Senate", "SEN"),
        ("Perimeter", "PER"),
        ("Basement Parking", "BP"),
        ("Main Gate", "MG"),
        ("Block 12", "B12"),
        ("Faculty of the Arts", "FA"),  # "of", "the" skipped
        ("Café Lounge", "CL"),  # accents folded
        ("The", "THE"),  # only skipped words: keep them
        ("Room 101", "R101"),
        ("101", "101"),
        ("مسجد", "BLD"),  # no Latin letter or digit: the fallback
        ("North Gate East Wing Annex Two Extra", "NGEWAT"),  # at most six characters
    ],
)
def test_name_segments(name: str, segment: str) -> None:
    assert name_segment(name, "BLD") == segment


@pytest.mark.parametrize(
    ("name", "level", "segment"),
    [
        ("Second Floor", 2, "F02"),
        ("Ground", 0, "F00"),
        ("Basement", -1, "FB01"),
        ("Roof", 12, "F12"),
        ("Floor 3", None, "F03"),
        ("Level 7", None, "F07"),
        ("Mezzanine", None, "FMEZ"),
        ("Ground Floor", None, "FGRO"),
    ],
)
def test_floor_segments(name: str, level: int | None, segment: str) -> None:
    assert floor_segment(name, level) == segment


@pytest.mark.parametrize(
    ("location", "prefix"),
    [
        # Indoor: <BUILDING_CODE>-F<FLOOR>-<AREA_CODE>
        (CodeLocation("Senate", False, "Second Floor", 2, "Basement Parking"), "SEN-F02-BP"),
        # Outdoor perimeter (no floor): <PERIMETER_CODE>-OUT-<AREA_CODE>
        (CodeLocation("Perimeter", True, None, None, "Main Gate"), "PER-OUT-MG"),
        # No-area fallbacks: a floor without an area, a building or perimeter alone, an area without a floor.
        (CodeLocation("Senate", False, "Second Floor", 2, None), "SEN-F02-GEN"),
        (CodeLocation("Senate", False), "SEN-ALL-GEN"),
        (CodeLocation("Perimeter", True), "PER-OUT-GEN"),
        (CodeLocation("Senate", False, None, None, "Basement Parking"), "SEN-ALL-BP"),
        (CodeLocation("", True, None, None, ""), "PER-OUT-AR"),
    ],
)
def test_camera_id_prefixes_for_every_hierarchy_level(location: CodeLocation, prefix: str) -> None:
    assert code_prefix(location) == prefix


def test_camera_ids_have_a_three_digit_sequence_and_parse_back() -> None:
    assert format_code("SEN-F02-BP", 1) == "SEN-F02-BP-001"
    assert format_code("PER-OUT-MG", 42) == "PER-OUT-MG-042"
    assert format_code("SEN-F02-BP", 1000) == "SEN-F02-BP-1000"  # grows past 999, never wraps
    assert parse_code("SEN-F02-BP-001") == ("SEN-F02-BP", 1)
    assert parse_code("  sen-f02-bp-007 ") == ("SEN-F02-BP", 7)  # pasted in lower case
    assert parse_code("SEN-ALL-GEN-1000") == ("SEN-ALL-GEN", 1000)


@pytest.mark.parametrize("typed", ["", "SEN-F02-BP", "SEN-F02-BP-01", "SEN_F02_BP_001", "SEN-F02-BP-001-X", "A-B-C-D"])
def test_malformed_camera_ids_are_refused(typed: str) -> None:
    with pytest.raises(ValidationFailed) as refused:
        parse_code(typed)
    assert refused.value.code == "INVALID_CAMERA_CODE"


# --- Search and status filter -----------------------------------------------------------------------------------


def _camera(name: str, mac: str | None, code: str | None, url: str | None = None) -> Camera:
    building = uuid4()
    return Camera(
        id=uuid4(),
        organization_id=uuid4(),
        campus_id=uuid4(),
        display_name=name,
        stream_url=url,
        mac_address=mac,
        assignment_status=AssignmentStatus.ASSIGNED if code else AssignmentStatus.UNASSIGNED,
        camera_code=code,
        location=LocationPath(building, "Senate", "INDOOR") if code else None,
    )


def test_the_camera_list_finds_mac_addresses_camera_ids_names_and_stream_urls() -> None:
    gate = _camera("Gate", "A4:14:37:2B:9C:01", "SEN-F02-BP-001", "rtsp://10.0.0.5/live")
    spare = _camera("Spare", "A4:14:37:2B:9C:02", None)
    legacy = _camera("Legacy", None, None)
    cameras = [gate, spare, legacy]

    def found(text: str | None = None, status: AssignmentStatus | None = None) -> list[str]:
        where = CameraFilter(text=text, status=status)
        return [c.display_name for c in cameras if where.matches(c)]

    assert found("a4-14-37-2b-9c-01") == ["Gate"]  # dashes, lower case
    assert found("A4:14:37:2B:9C:02") == ["Spare"]
    assert found("a4-14-37") == ["Gate", "Spare"]  # part of an address
    assert found("sen-f02-bp-001") == ["Gate"]  # the Camera ID, any case
    assert found("BP-001") == ["Gate"]
    assert found("spare") == ["Spare"]
    assert found("10.0.0.5") == ["Gate"]
    assert found(str(legacy.id)[:8]) == ["Legacy"]
    assert found(status=AssignmentStatus.ASSIGNED) == ["Gate"]
    assert found(status=AssignmentStatus.UNASSIGNED) == ["Spare", "Legacy"]
    assert found("a4-14-37", AssignmentStatus.UNASSIGNED) == ["Spare"]
    assert found("   ") == ["Gate", "Spare", "Legacy"]


def test_a_camera_registered_without_a_name_is_named_after_its_mac_address() -> None:
    assert default_display_name("A4:14:37:2B:9C:01") == "Camera A4:14:37:2B:9C:01"


# --- Prefix variants (migration 0035: one prefix per place) ---------------------------------------------------


def test_a_place_whose_prefix_is_taken_gets_the_next_variant_within_eight_characters() -> None:
    variants = prefix_variants("PER-OUT-MG")
    assert variants[:3] == ["PER-OUT-MG", "PER-OUT-MG2", "PER-OUT-MG3"]
    assert prefix_variants("SEN-F02-ABCDEFGH")[1] == "SEN-F02-ABCDEFG2"  # the segment stays 8 characters
    assert prefix_variants("SEN-F02-ABCDEFGH")[9] == "SEN-F02-ABCDEF10"
    assert len(set(variants)) == len(variants) == 99
    for variant in variants:
        assert parse_code(format_code(variant, 1)) == (variant, 1)
