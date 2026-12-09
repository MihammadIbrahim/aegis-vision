"""The detector snapshot of an alert (decision D-032).

When the rules emit an event, ``SnapshotCapturer`` writes ONE compact JPEG of the triggering frame. Only emitted
events get one; frames are never stored otherwise. It goes to the live tier, where the Core API reads it:

    <CCTV_STORAGE_ROOT>/live/<organization>/<campus>/<camera>/snapshots/<detection id>.jpg

The event then carries ``snapshot_ref = "<camera>/snapshots/<detection id>.jpg"``. The Core API keeps the snapshot
24 hours ("Last 24 Hours" on the Evidence page). Within that time a person can save it to the permanent vault,
which makes an independent copy, or a CONFIRMED_THREAT / FALSE_ALARM verdict can hold it 30 days for offline model
review. After that the Core API's hourly cleanup erases it.

The JPEG is typically 50–150 KB. A frame larger than ``max_side`` is scaled down, and the event's box and frame size
are scaled with it, so the box always matches the stored image.

A file is removed again when the backend did not create an alert from the event (REPEATED, DUPLICATE, refused or
undelivered), so no orphan stays on disk. A file that already existed, because the same detection was sent again,
is never overwritten or removed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import cv2
import numpy as np

from src.schemas import BoundingBox, DetectionEvent, Frame

logger = logging.getLogger(__name__)

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

Location = Callable[[], tuple[UUID, UUID] | None]  # (organization_id, campus_id) of the camera, when known


class SnapshotCapturer:
    def __init__(
        self, storage_root: Path, location: Location, *, jpeg_quality: int = 80, max_side: int = 1280
    ) -> None:
        if not 30 <= jpeg_quality <= 95:
            raise ValueError("jpeg_quality must be between 30 and 95")
        if max_side < 160:
            raise ValueError("max_side must be at least 160")
        self._root = storage_root
        self._location = location
        self._quality = jpeg_quality
        self._max_side = max_side
        self._written: set[str] = set()  # refs this capturer created (and may remove again)
        self.saved = 0
        self.discarded = 0
        self.failed = 0

    def _folder(self, camera_id: UUID) -> Path | None:
        place = self._location()
        if place is None:
            return None
        organization_id, campus_id = place
        return self._root / "live" / str(organization_id) / str(campus_id) / str(camera_id) / "snapshots"

    def capture(self, frame: Frame, event: DetectionEvent) -> DetectionEvent:
        """The event with ``snapshot_ref`` set (and its box scaled to the stored image). On any failure the event
        is returned without a snapshot: an alert is never lost because a JPEG could not be written."""
        folder = self._folder(event.camera_id)
        if folder is None or frame.image is None:
            return event
        name = _UNSAFE.sub("_", event.detection_id)[:150] + ".jpg"
        ref = f"{event.camera_id}/snapshots/{name}"
        target = folder / name
        image, scale = self._scaled(frame.image)
        scaled = _scale_event(event, scale, image)
        if target.exists():  # the same detection sent again: keep the original snapshot as it is
            return replace(scaled, snapshot_ref=ref)
        try:
            ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), self._quality])
            if not ok:
                raise ValueError("JPEG encoding failed")
            folder.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            partial.write_bytes(encoded.tobytes())
            partial.replace(target)
        except (OSError, ValueError, cv2.error) as error:
            self.failed += 1
            logger.warning("detection %s: snapshot not saved (%s)", event.detection_id, type(error).__name__)
            return event
        self._written.add(ref)
        self.saved += 1
        return replace(scaled, snapshot_ref=ref)

    def discard(self, event: DetectionEvent) -> None:
        """Removes the snapshot this capturer wrote for an event that created no alert."""
        ref = event.snapshot_ref
        if ref is None or ref not in self._written:
            return
        self._written.discard(ref)
        folder = self._folder(event.camera_id)
        if folder is None:
            return
        try:
            (folder / Path(ref).name).unlink(missing_ok=True)
            self.discarded += 1
        except OSError as error:
            logger.warning("detection %s: unused snapshot not removed (%s)", event.detection_id, error)

    def keep(self, event: DetectionEvent) -> None:
        """The backend created an alert with this snapshot: it is the Core API's from now on."""
        if event.snapshot_ref is not None:
            self._written.discard(event.snapshot_ref)

    def _scaled(self, image: np.ndarray) -> tuple[np.ndarray, float]:
        height, width = image.shape[:2]
        longest = max(height, width)
        if longest <= self._max_side:
            return image, 1.0
        scale = self._max_side / longest
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        return cv2.resize(image, size, interpolation=cv2.INTER_AREA), scale


def _scale_event(event: DetectionEvent, scale: float, image: np.ndarray) -> DetectionEvent:
    height, width = image.shape[:2]
    box = event.box
    if box is not None and scale != 1.0:
        box = BoundingBox(box.x1 * scale, box.y1 * scale, box.x2 * scale, box.y2 * scale)
    return replace(event, box=box, frame_width=int(width), frame_height=int(height))
