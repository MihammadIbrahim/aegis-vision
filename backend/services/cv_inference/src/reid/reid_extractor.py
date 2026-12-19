"""Cross-camera person re-identification (requirements 4 C, 14.2) on top of the person tracker.

* ``PersonReIdOnnxEmbedder`` (``Embedder``): a crop of a tracked person → a 512-D L2-normalised vector,
  from the OSNet / ResNet50-IBN model trained in ``ml_training`` (ONNX + manifest). The crop is resized like in
  training (``resize_interpolation``: area averaging when shrinking, bilinear when growing). A manifest with
  ``embedding_tta: hflip_mean`` has the mirror-image averaging inside the graph, exactly as the bands were
  calibrated, so nothing is flipped here.
* ``CropQualityFilter``: only crops that are large (48 x 96 px by default), upright, unoccluded, neither too
  dark nor blown out, sharp (measured at a fixed reference size) and confidently detected are embedded; each
  usable crop gets a quality weight.
* ``ReIdMatcher``: queries the campus gallery within a time window, **excluding the same camera**
  (a camera-local track is already one person), and labels the best candidate with a band from the
  manifest's calibrated thresholds:
  ``LIKELY_MATCH`` (≥ likely threshold, no different-looking rival within ``margin``, track mature enough),
  ``UNCERTAIN`` (≥ uncertain threshold, or a LIKELY that failed those guards), ``NO_RELIABLE_MATCH``.
* ``ReIdTrackObserver`` (``TrackObserver``): attaches to the pipeline, embeds confirmed person tracks
  every ``every_n_frames`` (quality-weighted mean per track with an ID-switch guard), records a rate-limited
  ``ReIdObservation`` through a sink, and adds the track to the gallery.

Hard rules, enforced in code and not configurable:
* a band is never ``CONFIRMED``; every observation is a *candidate* for a Supervisor's review;
* an ``UNCERTAIN`` candidate is reported as uncertain, never upgraded;
* embeddings are scoped to one campus and expire with the gallery window;
* observations go to a local JSONL file, memory or the Core API's Person Search intake
  (``ReIdObservationSink``), never to the alert intake and never as an alert.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import UUID

import cv2
import numpy as np

from src.detectors.base_detector import DetectorError
from src.manifest import ModelManifest, load_model
from src.model_loader import Device, ModelAdapter
from src.reid.embedding_store import CampusGallery, Candidate
from src.schemas import BoundingBox, Frame, ModelInfo, Track

logger = logging.getLogger(__name__)

PERSON_LABELS = frozenset({"person"})


class Embedder(Protocol):
    info: ModelInfo
    dimension: int

    def embed(self, frame: Frame, box: BoundingBox) -> np.ndarray:
        """A float32 vector of length ``dimension`` with unit L2 norm."""
        ...

    def close(self) -> None: ...


class MatchBand(StrEnum):
    LIKELY_MATCH = "LIKELY_MATCH"
    UNCERTAIN = "UNCERTAIN"
    NO_RELIABLE_MATCH = "NO_RELIABLE_MATCH"


def crop(image: np.ndarray, box: BoundingBox, *, margin: float = 0.0) -> np.ndarray:
    h, w = image.shape[:2]
    bw, bh = box.x2 - box.x1, box.y2 - box.y1
    x1 = max(0, int(np.floor(box.x1 - margin * bw)))
    y1 = max(0, int(np.floor(box.y1 - margin * bh)))
    x2 = min(w, int(np.ceil(box.x2 + margin * bw)))
    y2 = min(h, int(np.ceil(box.y2 + margin * bh)))
    if x2 - x1 < 1 or y2 - y1 < 1:
        raise DetectorError("The box lies outside the frame.")
    return image[y1:y2, x1:x2]


def resize_interpolation(src_w: int, src_h: int, dst_w: int, dst_h: int) -> int:
    """The Re-ID crop resize rule shared with training (``ml_training/data_utils/reid_datasets.py``): area averaging
    when the crop shrinks, bilinear when it grows."""
    return cv2.INTER_AREA if dst_w * dst_h < src_w * src_h else cv2.INTER_LINEAR


class PersonReIdOnnxEmbedder:
    def __init__(self, manifest_path: Path | str, *, device: Device = "cpu", verify_checksum: bool = True, adapter: ModelAdapter | None = None) -> None:
        if adapter is None:
            self.manifest, loaded = load_model(manifest_path, expected_task="person_reid", device=device, verify_checksum=verify_checksum)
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
        self.embedding_tta = self.manifest.embedding_tta  # "hflip_mean": done inside the graph
        self.likely_threshold = float(self.manifest.thresholds.get("likely_match", 0.75))
        self.uncertain_threshold = float(self.manifest.thresholds.get("uncertain", 0.55))

    def preprocess(self, image: np.ndarray) -> np.ndarray:
        spec = self.manifest.input
        h, w = image.shape[:2]
        if (w, h) == self._size:
            resized = image
        else:
            resized = cv2.resize(image, self._size, interpolation=resize_interpolation(w, h, *self._size))
        rgb = resized[:, :, ::-1] if spec.color_order == "RGB" else resized
        array = (rgb.astype(np.float32) * spec.scale - self._mean) / self._std
        return np.ascontiguousarray(array.transpose(2, 0, 1)[None])

    def embed(self, frame: Frame, box: BoundingBox) -> np.ndarray:
        tensor = self.preprocess(crop(frame.image, box))
        try:
            outputs = self.adapter.run({self.manifest.input.name: tensor})
        except Exception as error:
            raise DetectorError(f"Re-ID embedding failed: {type(error).__name__}") from error
        if not outputs:
            raise DetectorError("The model returned no output.")
        vector = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
        if vector.shape[0] != self.dimension or not np.isfinite(vector).all():
            raise DetectorError(f"Unexpected embedding shape {vector.shape}.")
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm > 0 else vector

    def close(self) -> None:
        self.adapter.close()


def covered_fraction(box: BoundingBox, other: BoundingBox) -> float:
    """Share of ``box``'s area covered by ``other`` (0..1): how much of this person another person hides."""
    iw = min(box.x2, other.x2) - max(box.x1, other.x1)
    ih = min(box.y2, other.y2) - max(box.y1, other.y1)
    if iw <= 0 or ih <= 0:
        return 0.0
    return float(iw * ih / ((box.x2 - box.x1) * (box.y2 - box.y1)))


@dataclass(frozen=True, slots=True)
class CropAssessment:
    """``reason``: why the crop is skipped (None = usable); ``quality``: 0..1 weight for tracklet pooling."""

    reason: str | None
    quality: float = 0.0
    sharpness: float = 0.0
    luma: float = 0.0


@dataclass(frozen=True, slots=True)
class CropQualityFilter:
    """Which person crops are worth embedding. Defaults are for real CCTV (decision D-031 hardening): a person
    smaller than 48 x 96 pixels gives an unreliable vector, so it is tracked but not re-identified."""

    min_width: int = 48
    min_height: int = 96
    min_aspect: float = 1.2  # height / width: people are taller than wide
    max_aspect: float = 4.5
    min_confidence: float = 0.5
    # Variance of the Laplacian of the grey crop, measured after resizing it to ``sharpness_reference`` (w, h), so a
    # large and a small crop of the same scene score alike. ``None``: measured on the crop's own pixels (legacy).
    min_sharpness: float = 20.0
    sharpness_reference: tuple[int, int] | None = (64, 128)
    min_luma: float = 18.0  # mean grey level: below = too dark to carry appearance (night without IR)
    max_luma: float = 245.0  # above = blown out (headlights, sun, IR glare)
    max_covered: float = 0.45  # skip when another person box covers more than this share of the crop
    border_margin: int = 2  # boxes touching the frame edge are usually cut off
    # Quality weight: confidence x min(1, sqrt(area / full_quality_area)) x min(1, sharpness / full_quality_sharpness)
    full_quality_area: int = 128 * 256
    full_quality_sharpness: float = 200.0

    def assess(self, frame: Frame, track: Track, others: Sequence[BoundingBox] = ()) -> CropAssessment:
        """``others``: the boxes of the other persons in the same frame (occlusion check); empty = not checked."""
        box, detection = track.detection.box, track.detection
        w, h = box.x2 - box.x1, box.y2 - box.y1
        if detection.confidence < self.min_confidence:
            return CropAssessment("low_confidence")
        if w < self.min_width or h < self.min_height:
            return CropAssessment("too_small")
        aspect = h / w
        if not self.min_aspect <= aspect <= self.max_aspect:
            return CropAssessment("bad_aspect")
        if box.x1 <= self.border_margin or box.y1 <= self.border_margin or box.x2 >= frame.width - self.border_margin or box.y2 >= frame.height - self.border_margin:
            return CropAssessment("touches_border")
        if others and max((covered_fraction(box, other) for other in others), default=0.0) > self.max_covered:
            return CropAssessment("occluded")
        grey = cv2.cvtColor(crop(frame.image, box), cv2.COLOR_BGR2GRAY)
        luma = float(grey.mean())
        if luma < self.min_luma:
            return CropAssessment("too_dark", luma=luma)
        if luma > self.max_luma:
            return CropAssessment("overexposed", luma=luma)
        if self.sharpness_reference is not None:
            rw, rh = self.sharpness_reference
            gh, gw = grey.shape[:2]
            if (gw, gh) != (rw, rh):
                grey = cv2.resize(grey, (rw, rh), interpolation=resize_interpolation(gw, gh, rw, rh))
        sharpness = float(cv2.Laplacian(grey, cv2.CV_64F).var())
        if sharpness < self.min_sharpness:
            return CropAssessment("blurred", sharpness=sharpness, luma=luma)
        area_factor = min(1.0, float(np.sqrt(w * h / self.full_quality_area)))
        sharp_factor = min(1.0, sharpness / self.full_quality_sharpness)
        quality = float(detection.confidence) * area_factor * max(sharp_factor, 1e-3)
        return CropAssessment(None, quality=quality, sharpness=sharpness, luma=luma)

    def reason_to_skip(self, frame: Frame, track: Track, others: Sequence[BoundingBox] = ()) -> str | None:
        return self.assess(frame, track, others).reason


@dataclass(frozen=True, slots=True)
class ReIdCandidate:
    camera_id: UUID
    track_id: int
    seen_at: datetime
    similarity: float
    band: MatchBand


@dataclass(frozen=True, slots=True)
class ReIdObservation:
    """A person track and its cross-camera candidates. Never an identity; never an alert."""

    campus_id: UUID
    camera_id: UUID
    track_id: int
    frame_index: int
    observed_at: datetime
    band: MatchBand
    candidates: list[ReIdCandidate] = field(default_factory=list)
    review_required: bool = True  # always: decided by a Supervisor, not by this code
    # Sent to the Core API's Person Search intake (decision D-024); not written to JSONL files.
    embedding: list[float] | None = field(default=None, repr=False)
    crop_jpeg: bytes | None = field(default=None, repr=False)
    quality: float | None = None

    def as_dict(self) -> dict[str, object]:
        data = asdict(self)
        data.pop("embedding", None)
        data.pop("crop_jpeg", None)
        data["band"] = self.band.value
        for candidate in data["candidates"]:
            candidate["band"] = MatchBand(candidate["band"]).value
        return json.loads(json.dumps(data, default=str))


class ReIdObservationSink(Protocol):
    def record(self, observation: ReIdObservation) -> None: ...

    def close(self) -> None: ...


class MemoryObservationSink:
    def __init__(self) -> None:
        self.observations: list[ReIdObservation] = []

    def record(self, observation: ReIdObservation) -> None:
        self.observations.append(observation)

    def close(self) -> None:
        return None


class JsonlObservationSink:
    """One JSON object per line. Core API has no Re-ID intake yet; this is the hand-over point."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self._path.open("a", encoding="utf-8")

    def record(self, observation: ReIdObservation) -> None:
        self._handle.write(json.dumps(observation.as_dict()) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def ambiguous(index: int, similarities: Sequence[float], vectors: Sequence[np.ndarray | None], *, margin: float, same_person: float) -> bool:
    """True when candidate ``index`` has a **rival**: another candidate scoring within ``margin`` of it (or higher)
    that the model does not consider the same person (their own similarity < ``same_person``). Two tracks of one
    person seen by two cameras are not rivals; a query halfway between two different-looking people is ambiguous.
    A candidate whose vector is unknown counts as a rival (the safe side)."""
    if margin <= 0:
        return False
    own = vectors[index]
    for j, similarity in enumerate(similarities):
        if j == index or similarity <= similarities[index] - margin:
            continue
        other = vectors[j]
        if own is None or other is None or float(np.dot(own, other)) < same_person:
            return True
    return False


class ReIdMatcher:
    """Bands for the best gallery candidates. ``LIKELY_MATCH`` needs: similarity >= the likely threshold, **no rival**
    within ``margin`` (``ambiguous``; the face matcher's ``CV_FACE_MATCH_MARGIN`` idea, decision D-031), and
    ``allow_likely`` (the observer withholds it from tracks with too few crops). Otherwise it is ``UNCERTAIN``."""

    def __init__(
        self,
        gallery: CampusGallery,
        *,
        likely_threshold: float,
        uncertain_threshold: float,
        window_seconds: float | None = None,
        top_k: int = 5,
        margin: float = 0.05,
    ) -> None:
        if not -1.0 <= uncertain_threshold <= likely_threshold <= 1.0:
            raise ValueError("−1 <= uncertain_threshold <= likely_threshold <= 1")
        if not 0.0 <= margin <= 1.0:
            raise ValueError("0 <= margin <= 1")
        self.gallery = gallery
        self.likely = likely_threshold
        self.uncertain = uncertain_threshold
        self.window = window_seconds
        self.top_k = top_k
        self.margin = margin
        self.downgraded = 0  # LIKELY candidates turned UNCERTAIN by the margin rule

    def band(self, similarity: float) -> MatchBand:
        if similarity >= self.likely:
            return MatchBand.LIKELY_MATCH
        if similarity >= self.uncertain:
            return MatchBand.UNCERTAIN
        return MatchBand.NO_RELIABLE_MATCH

    def match(self, campus_id: UUID, camera_id: UUID, embedding: np.ndarray, now: datetime, *, allow_likely: bool = True) -> tuple[MatchBand, list[ReIdCandidate]]:
        candidates: list[Candidate] = self.gallery.search(campus_id, embedding, now, k=self.top_k, exclude_camera=camera_id, window_seconds=self.window)
        similarities = [float(c.similarity) for c in candidates]
        vectors = [c.entry.embedding for c in candidates]
        ranked = []
        for i, c in enumerate(candidates):
            band = self.band(c.similarity)
            if band is MatchBand.LIKELY_MATCH and not allow_likely:
                band = MatchBand.UNCERTAIN
            elif band is MatchBand.LIKELY_MATCH and ambiguous(i, similarities, vectors, margin=self.margin, same_person=self.likely):
                band = MatchBand.UNCERTAIN
                self.downgraded += 1
            ranked.append(ReIdCandidate(c.entry.camera_id, c.entry.track_id, c.entry.seen_at, round(c.similarity, 4), band))
        overall = ranked[0].band if ranked else MatchBand.NO_RELIABLE_MATCH
        return overall, ranked


@dataclass
class ReIdStats:
    tracks_seen: int = 0
    crops_skipped: dict[str, int] = field(default_factory=dict)  # quality reasons + "id_switch"
    embeddings: int = 0
    observations: int = 0  # recorded through the sink
    suppressed: int = 0  # matched but not recorded (rate limit)
    bands: dict[str, int] = field(default_factory=dict)
    track_resets: int = 0  # a track whose crops kept disagreeing: restarted as a new appearance


@dataclass
class _TrackState:
    total: np.ndarray  # quality-weighted sum of the accepted unit vectors
    weight: float = 0.0
    crops: int = 0
    disagreements: int = 0  # consecutive crops rejected by the ID-switch guard
    last_emit: datetime | None = None
    best_emitted_quality: float = 0.0
    last_band_rank: int = -1

    @property
    def mean(self) -> np.ndarray:
        norm = float(np.linalg.norm(self.total))
        return self.total / norm if norm > 0 else self.total


_BAND_RANK = {MatchBand.NO_RELIABLE_MATCH: 0, MatchBand.UNCERTAIN: 1, MatchBand.LIKELY_MATCH: 2}


class ReIdTrackObserver:
    """``TrackObserver``: embeds confirmed person tracks and records cross-camera candidates.

    Tracklet pooling (decision D-031 hardening): every usable crop's vector joins the track's **quality-weighted**
    mean (``CropQualityFilter.assess``: confidence x size x sharpness). Once a track has ``id_switch_guard_after``
    crops, a crop whose similarity to that mean is below ``id_switch_min_cosine`` is rejected (the tracker probably
    jumped to another person); ``id_switch_reset_after`` such crops in a row restart the track's mean. A track needs
    ``min_track_crops`` crops before its best candidate can be ``LIKELY_MATCH`` (earlier it is capped at UNCERTAIN).
    Observations reach the sink on a track's first match, when its band rises, when its best crop quality improves by
    ``emit_quality_gain``, and otherwise at most every ``emit_interval_seconds`` (0 = every embedding)."""

    def __init__(
        self,
        embedder: Embedder,
        matcher: ReIdMatcher,
        *,
        campus_id: UUID,
        sink: ReIdObservationSink,
        quality: CropQualityFilter | None = None,
        every_n_frames: int = 5,
        person_labels: frozenset[str] = PERSON_LABELS,
        allowed: Callable[[], bool] | None = None,
        min_track_crops: int = 3,
        id_switch_min_cosine: float = 0.40,
        id_switch_guard_after: int = 2,
        id_switch_reset_after: int = 3,
        emit_interval_seconds: float = 10.0,
        emit_quality_gain: float = 0.25,
    ) -> None:
        if every_n_frames < 1:
            raise ValueError("every_n_frames >= 1")
        if min_track_crops < 1 or id_switch_guard_after < 1 or id_switch_reset_after < 1:
            raise ValueError("min_track_crops, id_switch_guard_after and id_switch_reset_after must be >= 1")
        if not -1.0 <= id_switch_min_cosine <= 1.0 or emit_interval_seconds < 0 or emit_quality_gain < 0:
            raise ValueError("-1 <= id_switch_min_cosine <= 1, emit_interval_seconds >= 0, emit_quality_gain >= 0")
        self.embedder = embedder
        self.matcher = matcher
        self.campus_id = campus_id
        self.sink = sink
        self.quality = quality if quality is not None else CropQualityFilter()
        self.every = every_n_frames
        self.person_labels = person_labels
        self.allowed = allowed  # the camera's AI configuration (decision D-024); None = always
        self.min_track_crops = min_track_crops
        self.id_switch_min_cosine = id_switch_min_cosine
        self.id_switch_guard_after = id_switch_guard_after
        self.id_switch_reset_after = id_switch_reset_after
        self.emit_interval = emit_interval_seconds
        self.emit_quality_gain = emit_quality_gain
        self.stats = ReIdStats()
        self._tracks: dict[tuple[UUID, int], _TrackState] = {}
        self._first_seen: set[tuple[UUID, int]] = set()

    def _skip(self, reason: str) -> None:
        self.stats.crops_skipped[reason] = self.stats.crops_skipped.get(reason, 0) + 1

    def _should_emit(self, state: _TrackState, band: MatchBand, quality: float, now: datetime) -> bool:
        if state.last_emit is None or self.emit_interval <= 0:
            return True
        if _BAND_RANK[band] > state.last_band_rank:
            return True
        if quality >= state.best_emitted_quality * (1.0 + self.emit_quality_gain) and quality > state.best_emitted_quality:
            return True
        return (now - state.last_emit).total_seconds() >= self.emit_interval

    def observe(self, frame: Frame, tracks: Sequence[Track]) -> None:
        if self.allowed is not None and not self.allowed():
            return
        persons = [t for t in tracks if t.detection.label in self.person_labels]
        for track in tracks:
            if not track.confirmed or track.track_id is None or track.detection.label not in self.person_labels:
                continue
            key = (frame.camera_id, track.track_id)
            if key not in self._first_seen:
                self._first_seen.add(key)
                self.stats.tracks_seen += 1
            if track.hits % self.every:
                continue
            others = [p.detection.box for p in persons if p is not track]
            assessment = self.quality.assess(frame, track, others)
            if assessment.reason:
                self._skip(assessment.reason)
                continue
            vector = self.embedder.embed(frame, track.detection.box)
            self.stats.embeddings += 1
            state = self._tracks.get(key)
            if state is None:
                state = self._tracks[key] = _TrackState(total=np.zeros_like(vector, dtype=np.float32))
            if state.crops >= self.id_switch_guard_after and float(np.dot(state.mean, vector)) < self.id_switch_min_cosine:
                self._skip("id_switch")
                state.disagreements += 1
                if state.disagreements < self.id_switch_reset_after:
                    continue
                # the new appearance persisted: the track now follows someone else; start its mean again
                self.stats.track_resets += 1
                state = self._tracks[key] = _TrackState(total=np.zeros_like(vector, dtype=np.float32))
            weight = max(assessment.quality, 1e-3)
            state.total = state.total + weight * vector
            state.weight += weight
            state.crops += 1
            state.disagreements = 0
            mean = state.mean
            band, candidates = self.matcher.match(self.campus_id, frame.camera_id, mean, frame.timestamp, allow_likely=state.crops >= self.min_track_crops)
            self.matcher.gallery.upsert(self.campus_id, frame.camera_id, track.track_id, mean, frame.timestamp)
            if not self._should_emit(state, band, assessment.quality, frame.timestamp):
                self.stats.suppressed += 1
                continue
            media: dict[str, object] = {}
            if getattr(self.sink, "wants_media", False):
                encoded, jpeg = cv2.imencode(".jpg", crop(frame.image, track.detection.box), [cv2.IMWRITE_JPEG_QUALITY, 85])
                media = {
                    "embedding": [float(v) for v in mean],
                    "crop_jpeg": jpeg.tobytes() if encoded else None,
                    "quality": round(float(assessment.quality), 4),
                }
            observation = ReIdObservation(self.campus_id, frame.camera_id, track.track_id, frame.index, frame.timestamp, band, candidates, **media)  # type: ignore[arg-type]
            self.sink.record(observation)
            state.last_emit = frame.timestamp
            state.best_emitted_quality = max(state.best_emitted_quality, assessment.quality)
            state.last_band_rank = max(state.last_band_rank, _BAND_RANK[band])
            self.stats.observations += 1
            self.stats.bands[band.value] = self.stats.bands.get(band.value, 0) + 1

    def close(self) -> None:
        self.sink.close()
        self.embedder.close()
