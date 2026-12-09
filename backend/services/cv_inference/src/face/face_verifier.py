"""Known / Unknown recognition of campus members on live cameras (decisions D-030, D-031).

* ``FaceOnnxEmbedder``: an aligned face → an L2-normalised vector, from a face-embedding model packaged with a
  manifest (task ``face_embedding``: EdgeFace, AdaFace or ArcFace, 112 × 112; ``export_to_onnx.py face``). The tests
  use a generated ONNX graph, so no accuracy claim exists until a licensed model is installed and evaluated.
* Faces are found by the YuNet face detector and aligned on five landmarks (``face_detector.FaceAnalyzer``), with a
  minimum face size and a frontal check, **identically for the member photos (enrolment) and the live frames**.
* ``MemberGallery`` + ``match``: the campus's enrolled members (one vector per member photo, keyed by the member's
  unchanging internal ID) and cosine matching. A face is KNOWN only when the best member reaches the threshold
  **and** clearly beats the second best (``margin``); otherwise it is UNKNOWN. An UNKNOWN person is never reported
  as a named person.
* No usable face (none found, too small, turned away, blurred by the detector's score) is **UNDETERMINED**: neither
  KNOWN nor UNKNOWN. A track keeps its last determined result while later checks are undetermined.
* ``MemberGallerySync``: keeps the gallery in step with the Core API (``GET /internal/cameras/{id}/member-gallery``
  and each changed photo), every ``poll_seconds``; while face recognition is off for the camera (409) the gallery is
  empty. Removed members disappear at the next poll, so they become UNKNOWN. A photo without a usable face is
  skipped (counted), never enrolled from a guess.
* ``MemberRecognizer`` (pipeline annotator): for each person track, the face is searched in the upper part of the
  box (``face_search_region``), checked, aligned, embedded and matched (cached per track, re-checked every
  ``every_n_frames``). The Live overlay shows KNOWN with the Member ID (looked up by the Core API at read time) or
  UNKNOWN; an UNDETERMINED person gets no identity label. When the camera's area is a restricted area, only a
  confirmed person with a **clear, unmatched face** (UNKNOWN) becomes a ``restricted_area`` detection, which the
  event rules turn into a RESTRICTED_AREA alert (confirmation frames and cooldown as for any label).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import cv2
import httpx
import numpy as np

from src.detectors.base_detector import DetectorError
from src.face.face_detector import FaceAnalyzer
from src.manifest import ModelManifest, load_model
from src.model_loader import Device, ModelAdapter
from src.schemas import BoundingBox, Detection, Frame, ModelInfo, Track

logger = logging.getLogger(__name__)

KNOWN, UNKNOWN, UNDETERMINED = "KNOWN", "UNKNOWN", "UNDETERMINED"
RESTRICTED_LABEL = "restricted_area"


class FaceOnnxEmbedder:
    def __init__(
        self,
        manifest_path: Path | str,
        *,
        device: Device = "cpu",
        verify_checksum: bool = True,
        adapter: ModelAdapter | None = None,
    ) -> None:
        if adapter is None:
            self.manifest, loaded = load_model(
                manifest_path, expected_task="face_embedding", device=device, verify_checksum=verify_checksum
            )
            self.adapter: ModelAdapter = loaded
        else:
            self.manifest = ModelManifest.load(manifest_path)
            self.adapter = adapter
        if self.manifest.output.format != "l2-normalized-embedding":
            raise DetectorError("The manifest does not describe an embedding model.")
        self.info: ModelInfo = self.manifest.model_info()
        self.dimension = int(self.manifest.output.shape[-1])
        spec = self.manifest.input
        self._size = (spec.width, spec.height)
        self._mean = np.asarray(spec.mean, np.float32)
        self._std = np.asarray(spec.std, np.float32)
        if "match" not in self.manifest.thresholds:
            raise DetectorError("The face model's manifest has no calibrated match threshold.")
        self.match_threshold = float(self.manifest.thresholds["match"])

    @property
    def input_size(self) -> tuple[int, int]:
        """(width, height) the aligned face is warped to."""
        return self._size

    def preprocess(self, image: np.ndarray) -> np.ndarray:
        spec = self.manifest.input
        h, w = image.shape[:2]
        resized = image if (w, h) == self._size else cv2.resize(image, self._size, interpolation=cv2.INTER_LINEAR)
        rgb = resized[:, :, ::-1] if spec.color_order == "RGB" else resized
        array = (rgb.astype(np.float32) * spec.scale - self._mean) / self._std
        return np.ascontiguousarray(array.transpose(2, 0, 1)[None])

    def embed(self, image: np.ndarray) -> np.ndarray:
        """A BGR face image → a unit vector of length ``dimension``."""
        if image.ndim != 3 or image.shape[0] < 2 or image.shape[1] < 2:
            raise DetectorError("The face image is too small.")
        try:
            outputs = self.adapter.run({self.manifest.input.name: self.preprocess(image)})
        except Exception as error:
            raise DetectorError(f"Face embedding failed: {type(error).__name__}") from error
        if not outputs:
            raise DetectorError("The model returned no output.")
        vector = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
        if vector.shape[0] != self.dimension or not np.isfinite(vector).all():
            raise DetectorError(f"Unexpected embedding shape {vector.shape}.")
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm > 0 else vector

    def close(self) -> None:
        self.adapter.close()


def face_search_region(box: BoundingBox, frame_width: int, frame_height: int) -> BoundingBox | None:
    """Where a person's face is looked for: the top 45 % of the box, 10 % wider on each side (the detector finds the
    face itself; this only ties the face to its track)."""
    width, height = box.x2 - box.x1, box.y2 - box.y1
    x1 = max(0.0, box.x1 - 0.10 * width)
    x2 = min(float(frame_width), box.x2 + 0.10 * width)
    y1 = max(0.0, box.y1 - 0.05 * height)
    y2 = min(float(frame_height), box.y1 + 0.45 * height)
    if x2 - x1 < 2 or y2 - y1 < 2:
        return None
    return BoundingBox(x1, y1, x2, y2)


@dataclass(frozen=True, slots=True)
class Match:
    personnel_id: UUID | None  # None: UNKNOWN (or UNDETERMINED without a usable face)
    score: float  # cosine similarity of the best member (-1 without members or without a face)
    usable: bool = True  # False: no usable face was seen, so nothing is claimed

    @property
    def identity(self) -> str:
        if self.personnel_id is not None:
            return KNOWN
        return UNKNOWN if self.usable else UNDETERMINED


NO_FACE = Match(None, -1.0, usable=False)


@dataclass
class MemberGallery:
    """Enrolled members of one campus: internal ID → unit vector (and the photo version it came from)."""

    threshold: float = 0.6
    margin: float = 0.05
    vectors: dict[UUID, np.ndarray] = field(default_factory=dict)
    versions: dict[UUID, str] = field(default_factory=dict)

    def put(self, personnel_id: UUID, vector: np.ndarray, version: str) -> None:
        self.vectors[personnel_id] = vector.astype(np.float32)
        self.versions[personnel_id] = version

    def keep_only(self, personnel_ids: set[UUID]) -> None:
        for gone in [p for p in self.vectors if p not in personnel_ids]:
            del self.vectors[gone]
            self.versions.pop(gone, None)

    def clear(self) -> None:
        self.vectors.clear()
        self.versions.clear()

    def match(self, vector: np.ndarray) -> Match:
        if not self.vectors:
            return Match(None, -1.0)
        ids = list(self.vectors)
        scores = np.stack([self.vectors[p] for p in ids]) @ vector.astype(np.float32)
        order = np.argsort(-scores)
        best = float(scores[order[0]])
        second = float(scores[order[1]]) if len(order) > 1 else -1.0
        if best < self.threshold or best - second < self.margin:
            return Match(None, best)  # not similar enough, or two members too close to tell apart
        return Match(ids[int(order[0])], best)


class MemberGallerySync:
    """Keeps a ``MemberGallery`` in step with the camera's campus members (service token, never a user token)."""

    def __init__(
        self,
        camera_id: UUID,
        client: httpx.Client,
        token: str,
        faces: FaceAnalyzer,
        gallery: MemberGallery,
        *,
        poll_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.camera_id = camera_id
        self._client = client
        self._token = token
        self._faces = faces
        self.gallery = gallery
        self._poll = poll_seconds
        self._clock = clock
        self._checked_at: float | None = None
        self.enabled = False
        self.restricted_area = False
        self.last_error: str | None = None
        self.photos_skipped = 0  # unreadable photos and photos without a usable face
        self.photos_without_face = 0

    def _get(self, path: str) -> httpx.Response:
        return self._client.get(
            f"/api/v1/internal/cameras/{self.camera_id}/member-gallery{path}", headers={"X-Service-Token": self._token}
        )

    def refresh(self, *, force: bool = False) -> None:
        now = self._clock()
        if not force and self._checked_at is not None and now - self._checked_at < self._poll:
            return
        self._checked_at = now
        try:
            response = self._get("")
        except httpx.HTTPError as error:
            self.last_error = f"Core API unreachable: {type(error).__name__}"
            return  # keep the last gallery
        if response.status_code == 409:
            self.enabled, self.restricted_area = False, False
            self.gallery.clear()  # face recognition is off for this camera: nobody is recognised
            return
        if response.status_code != 200:
            self.last_error = f"member gallery refused ({response.status_code})"
            return
        body = response.json()
        self.enabled = True
        self.restricted_area = bool(body.get("restricted_area"))
        listed: dict[UUID, str] = {UUID(m["personnel_id"]): str(m["photo_version"]) for m in body.get("members", [])}
        self.gallery.keep_only(set(listed))
        for person, version in listed.items():
            if self.gallery.versions.get(person) == version:
                continue
            self._enrol(person, version)
        self.last_error = None

    def _enrol(self, person: UUID, version: str) -> None:
        try:
            response = self._get(f"/{person}/photo")
        except httpx.HTTPError:
            self.photos_skipped += 1
            return
        image = (
            cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            if response.status_code == 200
            else None
        )
        if image is None:
            self.photos_skipped += 1
            return
        try:
            vector = self._faces.embed(image)  # the same detection, checks and alignment as live frames
        except DetectorError:
            self.photos_skipped += 1
            return
        if vector is None:
            self.photos_skipped += 1
            self.photos_without_face += 1
            logger.warning("member photo %s has no usable face; not enrolled", person)
            return
        self.gallery.put(person, vector, version)


@dataclass
class _Seen:
    match: Match
    checked_frame: int


class MemberRecognizer:
    """Labels person tracks KNOWN / UNKNOWN; adds ``restricted_area`` detections for UNKNOWN persons in a
    restricted area. Runs only while ``allowed()`` (the camera's face recognition) and the gallery sync is on."""

    def __init__(
        self,
        faces: FaceAnalyzer,
        sync: MemberGallerySync,
        *,
        allowed: Callable[[], bool] | None = None,
        every_n_frames: int = 5,
    ) -> None:
        self._faces = faces
        self.sync = sync
        self._allowed = allowed or (lambda: True)
        self._every = max(1, every_n_frames)
        self._seen: dict[tuple[UUID, int], _Seen] = {}
        self.matches = 0
        self.embeddings = 0
        self.undetermined = 0  # checks without a usable face

    def active(self) -> bool:
        return self._allowed() and self.sync.enabled

    def identity(self, camera_id: UUID, track_id: int) -> tuple[str, UUID | None] | None:
        seen = self._seen.get((camera_id, track_id))
        return None if seen is None else (seen.match.identity, seen.match.personnel_id)

    def annotate(self, frame: Frame, tracks: Sequence[Track]) -> list[Track]:
        if not self._allowed():
            self._seen.clear()
            return list(tracks)
        self.sync.refresh()
        if not self.sync.enabled:
            self._seen.clear()
            return list(tracks)
        height, width = frame.image.shape[:2]
        alive: set[tuple[UUID, int]] = set()
        derived: list[Track] = []
        for track in tracks:
            if track.detection.label.lower() != "person" or track.track_id is None:
                continue
            key = (frame.camera_id, track.track_id)
            alive.add(key)
            seen = self._seen.get(key)
            if seen is None or frame.index - seen.checked_frame >= self._every:
                found = self._recognise(frame, track, width, height)
                # A later check without a usable face does not erase what was determined before.
                if not found.usable and seen is not None and seen.match.usable:
                    found = seen.match
                seen = _Seen(found, frame.index)
                self._seen[key] = seen
            if self.sync.restricted_area and track.confirmed and seen.match.identity == UNKNOWN:
                detection = Detection(RESTRICTED_LABEL, track.detection.confidence, track.detection.box)
                derived.append(
                    Track(track.track_id, detection, track.hits, track.first_frame_index, track.camera_id, True)
                )
        for gone in [k for k in self._seen if k[0] == frame.camera_id and k not in alive]:
            del self._seen[gone]
        return [*tracks, *derived]

    def _recognise(self, frame: Frame, track: Track, width: int, height: int) -> Match:
        region = face_search_region(track.detection.box, width, height)
        if region is None:
            self.undetermined += 1
            return NO_FACE
        area = frame.image[int(region.y1) : int(np.ceil(region.y2)), int(region.x1) : int(np.ceil(region.x2))]
        try:
            vector = self._faces.embed(np.ascontiguousarray(area))
        except DetectorError:
            vector = None
        if vector is None:
            self.undetermined += 1
            return NO_FACE
        self.embeddings += 1
        found = self.sync.gallery.match(vector)  # a clear face with nobody enrolled is UNKNOWN
        self.matches += found.personnel_id is not None
        return found

    def close(self) -> None:
        self._faces.close()
        close = getattr(self._faces.embedder, "close", None)
        if callable(close):
            close()
