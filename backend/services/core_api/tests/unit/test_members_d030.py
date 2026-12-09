"""Decision D-030 rules without a database: Member ID display and parsing, the ``id`` column suggestion, the
pictures of a 2-file import (names, types, sizes, archives), the import's Member ID and picture checks, and the
Personnel page unlock token."""

import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from src.application.services.personnel_import.mapping import MEMBER_TARGET, Confidence, suggest
from src.application.services.personnel_import.pictures import PictureIntake, load_bundle, parse_member_number
from src.application.services.personnel_import.reader import SheetReader
from src.application.services.personnel_import.validator import ColumnMapping, ImportValidation
from src.domain.entities.personnel import format_member_number
from src.domain.exceptions.domain_errors import AuthenticationFailed, ValidationFailed
from src.infrastructure.security.jwt import (
    create_access_token,
    create_personnel_unlock_token,
    decode_access_token,
    decode_personnel_unlock_token,
)
from tests.unit.test_personnel_import_engine import CSV, LOCATIONS, RULES, TODAY, Lookup, csv_file

JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 32
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
SECRET = "unit-test-secret-0123456789abcdef"


def test_member_ids_are_shown_with_two_digits_and_read_from_cells() -> None:
    assert [format_member_number(n) for n in (1, 9, 11, 105, None)] == ["01", "09", "11", "105", None]
    for cell, number in ((12, 12), (12.0, 12), ("12", 12), (" 012 ", 12), ("12.0", 12)):
        assert parse_member_number(cell) == number, cell
    for cell in (0, -3, 1.5, "x", "1e3", True, "", "1234567890"):
        assert parse_member_number(cell) is None, cell


def test_an_id_column_is_suggested_as_the_member_id() -> None:
    found = suggest(["id", "Member ID", "Employee ID"], [])
    assert [(s.target, s.confidence) for s in found] == [
        (MEMBER_TARGET, Confidence.SYNONYM),
        (None, Confidence.NONE),  # the Member ID is already suggested for the first column
        ("external_id", Confidence.SYNONYM),
    ]
    assert suggest(["Member ID"], [])[0].target == MEMBER_TARGET


def intake(folder: Path, **limits: int) -> PictureIntake:
    return PictureIntake(
        folder,
        max_picture_bytes=limits.get("picture", 1000),
        max_pictures=limits.get("count", 50),
        max_total_bytes=limits.get("total", 10_000),
    )


def test_pictures_are_checked_by_name_type_and_size(tmp_path: Path) -> None:
    pictures = intake(tmp_path / "pictures")
    for name, data in (
        ("12.jpg", JPEG),
        ("013.PNG", PNG),
        ("12.jpeg", JPEG),  # a second picture for 12
        ("face.jpg", JPEG),
        ("14.gif", b"GIF89a"),
        ("15.jpg", b"not an image"),
        ("16.jpg", b""),
        ("17.png", PNG + b"\0" * 2000),
        ("folder/18.jpg", JPEG),
        ("__MACOSX/._18.jpg", b"junk"),
        (".DS_Store", b"x"),
    ):
        pictures.add(name, data)
    bundle = pictures.save()
    assert bundle.names == {12: ["12.jpg", "12.jpeg"], 13: ["013.PNG"], 18: ["18.jpg"]}
    assert bundle.stored == {12: ("12.jpg", "image/jpeg"), 13: ("13.png", "image/png"), 18: ("18.jpg", "image/jpeg")}
    assert [(r.name, r.code) for r in bundle.rejected] == [
        ("face.jpg", "UNMATCHED_PICTURE_NAME"),
        ("14.gif", "INVALID_PICTURE_TYPE"),
        ("15.jpg", "INVALID_PICTURE"),
        ("16.jpg", "INVALID_PICTURE"),
        ("17.png", "PICTURE_TOO_LARGE"),
    ]
    assert (tmp_path / "pictures" / "13.png").read_bytes() == PNG
    assert load_bundle(tmp_path / "pictures") == bundle and load_bundle(tmp_path / "none") is None


def test_picture_archives_are_read_safely_with_limits(tmp_path: Path) -> None:
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a/b/1.jpg", JPEG)
        z.writestr("2.png", PNG)
        z.writestr("dir/", b"")
    pictures = intake(tmp_path / "pictures")
    pictures.add_archive(archive, "p.zip")
    assert sorted(pictures.bundle.names) == [1, 2] and not list((tmp_path / "pictures").rglob("a"))
    (tmp_path / "bad.zip").write_bytes(b"not a zip")
    with pytest.raises(ValidationFailed) as bad:
        intake(tmp_path / "x").add_archive(tmp_path / "bad.zip", "bad.zip")
    assert bad.value.code == "INVALID_PICTURE_ARCHIVE"
    many = intake(tmp_path / "y", count=2)
    many.add("1.jpg", JPEG)
    many.add("2.jpg", JPEG)
    with pytest.raises(ValidationFailed) as too_many:
        many.add("3.jpg", JPEG)
    assert too_many.value.code == "TOO_MANY_PICTURES"
    heavy = intake(tmp_path / "z", total=50)
    heavy.add("1.jpg", JPEG)
    with pytest.raises(ValidationFailed) as too_big:
        heavy.add("2.jpg", JPEG)
    assert too_big.value.code == "PICTURES_TOO_LARGE"


async def test_member_ids_must_continue_in_order_and_pictures_must_match(tmp_path: Path) -> None:
    pictures = intake(tmp_path / "pictures")
    for name in ("5.jpg", "6.jpg", "8.jpg", "9.jpg", "9.png"):
        pictures.add(name, JPEG if name.endswith("jpg") else PNG)
    headers = ["id", "Name", "Type", "ID"]
    targets = (MEMBER_TARGET, "full_name", "category", "external_id")
    path = csv_file(
        tmp_path / "m.csv",
        [headers,
         ["5", "A", "Employee", "E1"],   # next free ID is 5: fine
         ["", "B", "Employee", "E2"],    # empty: 6 automatically
         ["4", "C", "Employee", "E3"],   # already used
         ["9", "D", "Employee", "E4"],   # should be 8
         ["5", "E", "Employee", "E5"],   # duplicate
         ["", "F", "Employee", "E6"]],   # 10: no picture
    )  # fmt: skip
    check = ImportValidation(
        RULES, ColumnMapping(targets), headers, LOCATIONS, Lookup(), TODAY, member_start=5, pictures=pictures.bundle
    )
    valid = [row async for chunk in check.chunks(SheetReader(path, CSV)) for row in chunk]
    assert [(r.values.full_name, r.member_number) for r in valid] == [("A", 5), ("B", 6)]
    errors = [i for i in check.issues if i.severity.value == "ERROR"]  # (rows without contact details also warn)
    assert sorted((i.row_number or 0, i.code, i.column_name) for i in errors) == [
        (0, "UNMATCHED_PICTURE", "8.jpg"),
        (0, "UNMATCHED_PICTURE", "9.jpg"),
        (0, "UNMATCHED_PICTURE", "9.png"),
        (4, "MEMBER_ID_TAKEN", "id"),
        (5, "MEMBER_ID_NOT_SEQUENTIAL", "id"),
        (6, "DUPLICATE_IN_FILE", "id"),
        (7, "MISSING_PICTURE", None),
    ]
    # Without pictures and without an id column, rows are numbered in order.
    plain = ImportValidation(
        RULES, ColumnMapping(targets[1:]), headers[1:], LOCATIONS, Lookup(), TODAY, member_start=12
    )
    rows = [headers[1:], ["A", "Employee", "E1"], ["B", "Employee", "E2"]]
    reader = SheetReader(csv_file(tmp_path / "p.csv", rows), CSV)
    numbers = [r.member_number async for chunk in plain.chunks(reader) for r in chunk]
    assert numbers == [12, 13] and not plain.error_count


def test_the_unlock_token_is_its_own_kind_and_expires() -> None:
    user = uuid4()
    token = create_personnel_unlock_token(user, secret=SECRET, algorithm="HS256", expires_minutes=15)
    found, issued, expires = decode_personnel_unlock_token(token, secret=SECRET, algorithm="HS256")
    assert found == user and timedelta(minutes=14) < expires - issued <= timedelta(minutes=15)
    with pytest.raises(AuthenticationFailed):
        decode_access_token(token, secret=SECRET, algorithm="HS256")  # never an access token
    access = create_access_token(user, secret=SECRET, algorithm="HS256", expires_minutes=5)
    with pytest.raises(AuthenticationFailed):
        decode_personnel_unlock_token(access, secret=SECRET, algorithm="HS256")  # and the reverse
    old = create_personnel_unlock_token(
        user, secret=SECRET, algorithm="HS256", expires_minutes=1, now=datetime.now(UTC) - timedelta(minutes=5)
    )
    with pytest.raises(AuthenticationFailed):
        decode_personnel_unlock_token(old, secret=SECRET, algorithm="HS256")
    with pytest.raises(AuthenticationFailed):
        decode_personnel_unlock_token(token, secret="another-secret-0123456789abcdefgh", algorithm="HS256")
