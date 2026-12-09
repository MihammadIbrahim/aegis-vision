"""The pictures of a 2-file personnel import (decision D-030).

The Admin uploads the information sheet together with the members' pictures: one ``.zip`` archive of ``.jpg`` /
``.jpeg`` / ``.png`` files, or the image files themselves. Each picture is named after the Member ID of its row in
the sheet (``12.jpg`` → the row whose ``id`` is 12; ``012.jpg`` is the same picture).

Here the pictures are only received and checked one by one (name, type by content, size) and kept in the batch's
folder as ``pictures/<number>.<jpg|png>`` with a ``manifest.json``. Whether every row has exactly one picture and
every picture has a row is decided when the sheet is validated (``validator.py``), because only then is the
mapping of the sheet's ``id`` column known. Nothing is imported here.

Archive safety: only regular files are read, by their base name (folders inside the archive are ignored, never
recreated); each entry is read with a size cap whatever its header claims; the total unpacked size and the number
of pictures are limited; system files that archivers add (``__MACOSX``, ``.DS_Store``, ``Thumbs.db``, ``._*``) are
skipped.
"""

import json
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from src.domain.exceptions.domain_errors import ValidationFailed

PICTURE_SIGNATURES = {b"\xff\xd8\xff": ("image/jpeg", "jpg"), b"\x89PNG\r\n\x1a\n": ("image/png", "png")}
PICTURE_EXTENSIONS = (".jpg", ".jpeg", ".png")
MANIFEST = "manifest.json"
_NUMBER = re.compile(r"^[0-9]{1,9}$")
_SYSTEM_FILES = {".ds_store", "thumbs.db", "desktop.ini"}


@dataclass(frozen=True, slots=True)
class RejectedPicture:
    name: str
    code: str
    message: str


@dataclass
class PictureBundle:
    """``names``: Member ID → the uploaded file names carrying it (more than one is a duplicate);
    ``stored``: Member ID → (stored file name, content type) of the first good picture."""

    names: dict[int, list[str]] = field(default_factory=dict)
    stored: dict[int, tuple[str, str]] = field(default_factory=dict)
    rejected: list[RejectedPicture] = field(default_factory=list)

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.names.values()) + len(self.rejected)

    def to_json(self) -> str:
        return json.dumps(
            {
                "names": {str(k): v for k, v in self.names.items()},
                "stored": {str(k): list(v) for k, v in self.stored.items()},
                "rejected": [[r.name, r.code, r.message] for r in self.rejected],
            }
        )

    @classmethod
    def from_json(cls, text: str) -> "PictureBundle":
        data = json.loads(text)
        return cls(
            names={int(k): list(v) for k, v in data["names"].items()},
            stored={int(k): (v[0], v[1]) for k, v in data["stored"].items()},
            rejected=[RejectedPicture(*r) for r in data["rejected"]],
        )


def _skipped(name: str) -> bool:
    parts = PurePosixPath(name.replace("\\", "/")).parts
    base = parts[-1] if parts else ""
    return "__MACOSX" in parts or base.lower() in _SYSTEM_FILES or base.startswith("._")


class PictureIntake:
    """Collects pictures into ``folder`` (``.../pictures``) and remembers what it saw."""

    def __init__(self, folder: Path, *, max_picture_bytes: int, max_pictures: int, max_total_bytes: int) -> None:
        self._folder = folder
        self._max_picture = max_picture_bytes
        self._max_pictures = max_pictures
        self._max_total = max_total_bytes
        self._total = 0
        self.bundle = PictureBundle()

    def _reject(self, name: str, code: str, message: str) -> None:
        self.bundle.rejected.append(RejectedPicture(name, code, message))

    def _counted(self) -> None:
        if self.bundle.count >= self._max_pictures:
            raise ValidationFailed(
                f"More than {self._max_pictures} pictures were uploaded (PERSONNEL_IMPORT_MAX_PICTURES). Nothing "
                "was imported.",
                code="TOO_MANY_PICTURES",
            )

    def add(self, raw_name: str, data: bytes) -> None:
        """One picture. ``data`` may be one byte longer than the limit (to detect an oversized file)."""
        if _skipped(raw_name):
            return
        name = PurePosixPath(raw_name.replace("\\", "/")).name[:255] or "picture"
        self._counted()
        stem, dot, extension = name.rpartition(".")
        if not dot or f".{extension.lower()}" not in PICTURE_EXTENSIONS:
            self._reject(name, "INVALID_PICTURE_TYPE", f"{name}: only .jpg, .jpeg and .png pictures can be imported.")
            return
        if not _NUMBER.match(stem):
            self._reject(
                name,
                "UNMATCHED_PICTURE_NAME",
                f"{name}: a picture must be named after the member's ID in the sheet, for example 12.jpg.",
            )
            return
        if not data:
            self._reject(name, "INVALID_PICTURE", f"{name} is empty.")
            return
        if len(data) > self._max_picture:
            self._reject(name, "PICTURE_TOO_LARGE", f"{name} is larger than {self._max_picture} bytes.")
            return
        kind = next((v for signature, v in PICTURE_SIGNATURES.items() if data.startswith(signature)), None)
        if kind is None:
            self._reject(name, "INVALID_PICTURE", f"{name} is not a JPEG or PNG image.")
            return
        self._total += len(data)
        if self._total > self._max_total:
            raise ValidationFailed(
                "The pictures unpack to more than this server accepts (PERSONNEL_IMPORT_MAX_UNCOMPRESSED_BYTES). "
                "Nothing was imported.",
                code="PICTURES_TOO_LARGE",
            )
        number = int(stem)
        self.bundle.names.setdefault(number, []).append(name)
        if number not in self.bundle.stored:
            stored = f"{number}.{kind[1]}"
            self._folder.mkdir(parents=True, exist_ok=True)
            (self._folder / stored).write_bytes(data)
            self.bundle.stored[number] = (stored, kind[0])

    def add_archive(self, path: Path, archive_name: str) -> None:
        try:
            with zipfile.ZipFile(path) as archive:
                for entry in self._entries(archive):
                    with archive.open(entry) as stream:
                        self.add(entry.filename, stream.read(self._max_picture + 1))
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, OSError) as error:
            raise ValidationFailed(
                f"{archive_name} is not a readable .zip archive. Nothing was imported.", code="INVALID_PICTURE_ARCHIVE"
            ) from error

    @staticmethod
    def _entries(archive: zipfile.ZipFile) -> Iterator[zipfile.ZipInfo]:
        for entry in archive.infolist():
            if entry.is_dir() or entry.flag_bits & 0x1:  # folders; encrypted entries cannot be read
                continue
            yield entry

    def save(self) -> PictureBundle:
        self._folder.mkdir(parents=True, exist_ok=True)
        (self._folder / MANIFEST).write_text(self.bundle.to_json(), encoding="utf-8")
        return self.bundle


def load_bundle(folder: Path) -> PictureBundle | None:
    path = folder / MANIFEST
    if not path.is_file():
        return None
    return PictureBundle.from_json(path.read_text(encoding="utf-8"))


def parse_member_number(value: object) -> int | None:
    """A Member ID cell: 12, 12.0 (Excel numbers), "12" or "012". None when it is not a whole number 1..999999999."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        number = int(value)
    else:
        text = str(value).strip()
        if text.endswith(".0"):
            text = text[:-2]
        if not _NUMBER.match(text):
            return None
        number = int(text)
    return number if 1 <= number <= 999_999_999 else None
