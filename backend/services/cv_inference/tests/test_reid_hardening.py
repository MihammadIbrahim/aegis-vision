"""Re-ID false-match hardening (decision D-031): the CCTV crop filter (size floor, occlusion, exposure, sharpness at a
fixed reference size), the ambiguity margin, quality-weighted tracklet pooling with the ID-switch guard, the
track-maturity cap on LIKELY_MATCH, the observation rate limit, the throttled gallery sweep, and the settings.
No model is loaded: a NumPy stand-in returns chosen unit vectors, so these run on any CPU in milliseconds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import numpy as np
import pytest

from src.config import PipelineSettings
from src.reid.embedding_store import CampusGallery
from src.reid.reid_extractor import (
    CropAssessment,
    CropQualityFilter,
    MatchBand,
    MemoryObservationSink,
    ReIdMatcher,
    ReIdTrackObserver,
    ambiguous,
    covered_fraction,
)
from src.schemas import BoundingBox, Detection, Frame, Track

T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
DIM = 8


def unit(*values: float) -> np.ndarray:
    v = np.zeros(DIM, np.float32)
    v[: len(values)] = values
    return v / np.linalg.norm(v)


def at(similarity: float, sign: float = 1.0) -> np.ndarray:
    """A unit vector with cosine ``similarity`` to e0, leaning towards +e1 (sign 1) or -e1 (sign -1)."""
    return unit(similarity, sign * float(np.sqrt(1 - similarity**2)))


def frame(camera, index: int, seconds: float = 0.0, image: np.ndarray | None = None) -> Frame:
    img = image if image is not None else np.full((240, 200, 3), 120, np.uint8)
    return Frame(camera_id=camera, source_id="t", index=index, timestamp=T0 + timedelta(seconds=seconds), image=img)


def person(track_id: int, camera, box: BoundingBox = BoundingBox(50, 40, 110, 180), confidence: float = 0.9) -> Track:
    return Track(track_id, Detection("person", confidence, box), hits=5, first_frame_index=0, camera_id=camera)


class StubEmbedder:
    """``embed`` returns the vector registered for the frame index (a stand-in for the ONNX model)."""

    dimension = DIM

    def __init__(self, vectors: dict[int, np.ndarray]) -> None:
        self.vectors = vectors

    def embed(self, frame: Frame, box: BoundingBox) -> np.ndarray:
        return self.vectors[frame.index]

    def close(self) -> None:
        return None


class StubQuality:
    """Accepts every crop with the quality registered for the frame index (default 1.0)."""

    def __init__(self, qualities: dict[int, float] | None = None) -> None:
        self.qualities = qualities or {}
        self.current = 0

    def assess(self, frame: Frame, track: Track, others=()) -> CropAssessment:  # type: ignore[no-untyped-def]
        return CropAssessment(None, quality=self.qualities.get(frame.index, 1.0))


# --- A7: CCTV crop quality ------------------------------------------------------------------------------------------


def textured(size=(240, 200), luma: int = 120, stripes: bool = True) -> np.ndarray:
    img = np.full((*size, 3), luma, np.uint8)
    if stripes:
        img[::2] = np.clip(luma + 50, 0, 255)
    return img


def test_default_floor_is_48x96_and_legacy_sizes_stay_configurable() -> None:
    cam = uuid4()
    small = person(1, cam, BoundingBox(40, 20, 80, 110))  # 40 x 90
    assert CropQualityFilter().reason_to_skip(frame(cam, 0, image=textured()), small) == "too_small"
    assert CropQualityFilter(min_width=32, min_height=64).reason_to_skip(frame(cam, 0, image=textured()), small) is None
    assert CropQualityFilter().reason_to_skip(frame(cam, 0, image=textured()), person(1, cam)) is None  # 60 x 140


def test_dark_overexposed_and_occluded_crops_are_skipped() -> None:
    cam = uuid4()
    track = person(1, cam)
    quality = CropQualityFilter()
    assert quality.reason_to_skip(frame(cam, 0, image=textured(luma=5, stripes=False)), track) == "too_dark"
    assert quality.reason_to_skip(frame(cam, 0, image=np.full((240, 200, 3), 252, np.uint8)), track) == "overexposed"
    covering = BoundingBox(60, 40, 120, 180)  # covers 5/6 of the crop
    beside = BoundingBox(140, 40, 190, 180)
    assert covered_fraction(track.detection.box, covering) == pytest.approx(50 / 60)
    assert quality.reason_to_skip(frame(cam, 0, image=textured()), track, [covering]) == "occluded"
    assert quality.reason_to_skip(frame(cam, 0, image=textured()), track, [beside]) is None
    assert quality.reason_to_skip(frame(cam, 0, image=textured()), track) is None  # no other boxes: not checked


def test_sharpness_is_measured_at_a_reference_size_so_scale_does_not_decide() -> None:
    """The same striped person at 2x the pixels scores alike at the reference size; raw-pixel sharpness does not."""
    cam = uuid4()
    pattern = np.zeros((140, 60), np.uint8)
    pattern[::4] = 200
    pattern[1::4] = 200
    big = np.kron(pattern, np.ones((2, 2), np.uint8))  # the same person, twice as close
    small_img, big_img = textured(), textured(size=(480, 400))
    small_img[40:180, 50:110] = pattern[..., None]
    big_img[80:360, 100:220] = big[..., None]
    small_track, big_track = person(1, cam), person(2, cam, BoundingBox(100, 80, 220, 360))
    ref = CropQualityFilter()
    a, b = ref.assess(frame(cam, 0, image=small_img), small_track), ref.assess(frame(cam, 1, image=big_img), big_track)
    assert a.reason is None and b.reason is None
    assert abs(a.sharpness - b.sharpness) / max(a.sharpness, b.sharpness) < 0.35
    raw = CropQualityFilter(sharpness_reference=None)
    ra, rb = raw.assess(frame(cam, 0, image=small_img), small_track), raw.assess(frame(cam, 1, image=big_img), big_track)
    assert abs(ra.sharpness - rb.sharpness) / max(ra.sharpness, rb.sharpness) > abs(a.sharpness - b.sharpness) / max(a.sharpness, b.sharpness)
    assert b.quality > a.quality  # a bigger crop of the same sharpness weighs more


# --- A3: ambiguity margin -------------------------------------------------------------------------------------------


def matcher_with(entries: list[tuple[np.ndarray, int]], margin: float = 0.05) -> tuple[ReIdMatcher, object, object]:
    gallery = CampusGallery(DIM, window_seconds=600, use_faiss=False)
    campus, query_cam = uuid4(), uuid4()
    for vector, track_id in entries:
        gallery.upsert(campus, uuid4(), track_id, vector, T0)
    return ReIdMatcher(gallery, likely_threshold=0.8, uncertain_threshold=0.5, margin=margin), campus, query_cam


def test_a_close_different_looking_rival_turns_likely_into_uncertain() -> None:
    query = unit(1.0)
    matcher, campus, cam = matcher_with([(at(0.92, +1), 1), (at(0.90, -1), 2)])  # the two candidates differ (cos 0.66)
    band, ranked = matcher.match(campus, cam, query, T0)
    assert band is MatchBand.UNCERTAIN and [c.band for c in ranked] == [MatchBand.UNCERTAIN, MatchBand.UNCERTAIN]
    assert matcher.downgraded == 2


def test_two_tracks_of_the_same_looking_person_are_not_rivals() -> None:
    matcher, campus, cam = matcher_with([(at(0.92, +1), 1), (at(0.90, +1), 2)])  # same appearance (cos 0.999)
    band, ranked = matcher.match(campus, cam, unit(1.0), T0)
    assert band is MatchBand.LIKELY_MATCH and ranked[1].band is MatchBand.LIKELY_MATCH


def test_a_rival_outside_the_margin_or_a_zero_margin_keeps_likely() -> None:
    matcher, campus, cam = matcher_with([(at(0.95, +1), 1), (at(0.85, -1), 2)])  # 0.10 apart
    assert matcher.match(campus, cam, unit(1.0), T0)[0] is MatchBand.LIKELY_MATCH
    matcher, campus, cam = matcher_with([(at(0.92, +1), 1), (at(0.90, -1), 2)], margin=0.0)
    assert matcher.match(campus, cam, unit(1.0), T0)[0] is MatchBand.LIKELY_MATCH
    assert matcher.match(campus, cam, unit(1.0), T0, allow_likely=False)[0] is MatchBand.UNCERTAIN
    assert ambiguous(0, [0.9, 0.88], [None, None], margin=0.05, same_person=0.8) is True  # unknown vectors: safe side
    with pytest.raises(ValueError):
        ReIdMatcher(CampusGallery(DIM), likely_threshold=0.8, uncertain_threshold=0.5, margin=1.5)


# --- A6: tracklet pooling, ID-switch guard, maturity cap, rate limit ------------------------------------------------


def observer_for(vectors, qualities=None, **kw) -> tuple[ReIdTrackObserver, MemoryObservationSink, CampusGallery, object]:  # type: ignore[no-untyped-def]
    gallery = CampusGallery(DIM, window_seconds=600, use_faiss=False)
    sink = MemoryObservationSink()
    campus = uuid4()
    observer = ReIdTrackObserver(StubEmbedder(vectors), ReIdMatcher(gallery, likely_threshold=0.8, uncertain_threshold=0.5),
                                 campus_id=campus, sink=sink, quality=StubQuality(qualities), **kw)  # type: ignore[arg-type]  # fmt: skip
    return observer, sink, gallery, campus


def test_the_track_mean_is_quality_weighted() -> None:
    a, b = unit(1.0), unit(0.0, 1.0)
    observer, _, _, _ = observer_for({0: a, 1: b}, {0: 0.9, 1: 0.1}, id_switch_min_cosine=-1.0, emit_interval_seconds=0)
    cam = uuid4()
    for i in (0, 1):
        observer.observe(frame(cam, i, i), [person(1, cam)])
    mean = observer._tracks[(cam, 1)].mean
    assert float(mean @ a) > 0.99 > 0.2 > float(mean @ b)  # the sharp, confident crop dominates (equal mean: 0.707 each)


def test_an_id_switch_crop_is_rejected_and_a_persistent_one_restarts_the_track() -> None:
    a, a2, c = unit(1.0, 0.1), unit(1.0, -0.1), unit(0.0, 0.0, 1.0)
    observer, _, _, _ = observer_for({0: a, 1: a2, 2: c, 3: c, 4: c}, emit_interval_seconds=0)
    cam = uuid4()
    for i in (0, 1, 2):
        observer.observe(frame(cam, i, i), [person(1, cam)])
    state = observer._tracks[(cam, 1)]
    assert observer.stats.crops_skipped == {"id_switch": 1} and state.crops == 2 and float(state.mean @ a) > 0.99
    for i in (3, 4):  # the other person stays: after 3 disagreeing crops in a row the track restarts on them
        observer.observe(frame(cam, i, i), [person(1, cam)])
    assert observer.stats.track_resets == 1 and float(observer._tracks[(cam, 1)].mean @ c) > 0.99
    assert observer.stats.crops_skipped["id_switch"] == 3


def test_likely_needs_min_track_crops() -> None:
    vectors = {i: unit(1.0, 0.05 * i) for i in range(4)}
    observer, sink, gallery, campus = observer_for(vectors, emit_interval_seconds=0)
    other_cam, cam = uuid4(), uuid4()
    gallery.upsert(campus, other_cam, 99, unit(1.0), T0)  # the same person, already seen elsewhere
    for i in range(3):
        observer.observe(frame(cam, i, i), [person(1, cam)])
    assert [o.band for o in sink.observations] == [MatchBand.UNCERTAIN, MatchBand.UNCERTAIN, MatchBand.LIKELY_MATCH]
    assert sink.observations[0].candidates[0].similarity >= 0.8  # similar enough, but the track was too young


def test_observations_are_rate_limited_but_band_rises_and_better_crops_get_through() -> None:
    same = unit(1.0)
    vectors = {i: same for i in range(8)}
    qualities = {0: 0.3, 1: 0.3, 2: 0.3, 3: 0.3, 4: 0.3, 5: 0.6, 6: 0.6, 7: 0.6}
    observer, sink, gallery, campus = observer_for(vectors, qualities, emit_interval_seconds=10.0, min_track_crops=3)
    cam = uuid4()
    gallery.upsert(campus, uuid4(), 99, same, T0)
    times = {0: 0, 1: 2, 2: 4, 3: 6, 4: 8, 5: 9, 6: 11, 7: 20}
    for i, s in times.items():
        observer.observe(frame(cam, i, s), [person(1, cam)])
    emitted = [(o.frame_index, o.band) for o in sink.observations]
    # 0: first; 2: band rises to LIKELY (third crop); 5: quality doubles; 7: 11 s after the last emission
    assert emitted == [(0, MatchBand.UNCERTAIN), (2, MatchBand.LIKELY_MATCH), (5, MatchBand.LIKELY_MATCH), (7, MatchBand.LIKELY_MATCH)]
    assert observer.stats.suppressed == 4 and observer.stats.embeddings == 8 and gallery.size(campus) == 2


def test_occluded_persons_are_found_from_the_other_tracks_in_the_frame() -> None:
    observer, sink, _, _ = observer_for({0: unit(1.0)}, emit_interval_seconds=0)
    observer.quality = CropQualityFilter()
    cam = uuid4()
    hidden, front = person(1, cam), person(2, cam, BoundingBox(55, 45, 115, 185))
    observer.observe(frame(cam, 0, image=textured()), [hidden, front])
    assert observer.stats.crops_skipped.get("occluded") == 2  # each hides most of the other


# --- A11: throttled gallery sweep -----------------------------------------------------------------------------------


def test_the_gallery_sweeps_at_most_once_per_interval_and_never_returns_stale_entries() -> None:
    gallery = CampusGallery(DIM, window_seconds=60, use_faiss=False, expire_interval_seconds=1.0)
    campus, cam = uuid4(), uuid4()
    for i in range(50):  # 50 inserts within half a second: one sweep
        gallery.upsert(campus, cam, i, unit(1.0, i / 50), T0 + timedelta(milliseconds=10 * i))
    assert gallery.expire_runs == 1
    gallery.upsert(campus, cam, 1000, unit(1.0), T0 + timedelta(seconds=2))
    assert gallery.expire_runs == 2
    late = T0 + timedelta(seconds=61.5)  # most entries are now past the window but not yet swept
    assert all((late - c.entry.seen_at).total_seconds() <= 60 for c in gallery.search(campus, unit(1.0), late, k=60))
    small = CampusGallery(DIM, max_entries_per_campus=3, use_faiss=False, expire_interval_seconds=3600)
    for i in range(5):  # over capacity: swept at once regardless of the interval
        small.upsert(campus, cam, i, unit(1.0, i), T0 + timedelta(milliseconds=i))
    assert small.size(campus) == 3


# --- Settings -------------------------------------------------------------------------------------------------------


def test_settings_defaults_and_validation() -> None:
    settings = PipelineSettings(_env_file=None)
    assert (settings.reid_match_margin, settings.reid_min_track_crops, settings.reid_id_switch_min_cosine, settings.reid_emit_interval_seconds) == (0.05, 3, 0.40, 10.0)
    quality = CropQualityFilter(**settings.reid_quality_filter_kwargs())
    assert (quality.min_width, quality.min_height, quality.min_luma, quality.max_luma, quality.max_covered) == (48, 96, 18.0, 245.0, 0.45)
    with pytest.raises(ValueError, match="MIN_LUMA"):
        PipelineSettings(_env_file=None, reid_min_luma=200, reid_max_luma=100)
    with pytest.raises(ValueError):
        PipelineSettings(_env_file=None, reid_min_track_crops=0)
