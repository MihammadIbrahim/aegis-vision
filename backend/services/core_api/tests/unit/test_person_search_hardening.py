"""Person Search false-match hardening (decision D-031): one result per (camera, track), the LIKELY_MATCH margin rule,
and the photo pre-processing shared with the vision workers (EXIF orientation, OpenCV resize, colour order, parity).
No database, no model: a fake repository and synthetic pictures; ONNX Runtime is never imported."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import numpy as np
import pytest
from PIL import Image

from src.application.use_cases.person_search_use_cases import MAX_FETCH, PersonSearchService, SearchScope
from src.domain.entities.person_search import Band, Observation, best_per_track, margin_bands, rivals_to_check
from src.infrastructure.ml import reid_embedder
from src.infrastructure.ml.reid_embedder import OnnxReIdEmbedder, ReIdModelUnavailable, preprocess_photo

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
CAM_A, CAM_B, CAM_C = uuid4(), uuid4(), uuid4()


def obs(camera: UUID, track: int, seconds: int = 0) -> Observation:
    return Observation(uuid4(), camera, "cam", None, track, NOW - timedelta(seconds=seconds), 0.8, False, "reid-r50ibn-1.0.0")


def unit(*values: float) -> list[float]:
    v = np.zeros(8)
    v[: len(values)] = values
    return list(v / np.linalg.norm(v))


# --- A4: one result per (camera, track) ------------------------------------------------------------------------------


def test_best_per_track_keeps_the_closest_observation_of_each_track() -> None:
    a1, a2, a3, b1, a_other = obs(CAM_A, 1), obs(CAM_A, 1, 5), obs(CAM_A, 1, 9), obs(CAM_B, 1), obs(CAM_A, 2)
    rows = [(a2, None, 0.80), (a1, None, 0.91), (b1, None, 0.85), (a3, None, 0.60), (a_other, None, 0.70)]
    kept = best_per_track(rows)
    assert [(r[0].id, r[2]) for r in kept] == [(a1.id, 0.91), (b1.id, 0.85), (a_other.id, 0.70)]  # same track id, other camera: kept


# --- A3: the margin rule -------------------------------------------------------------------------------------------


def test_a_close_different_looking_rival_makes_both_uncertain() -> None:
    sims = [0.70, 0.68, 0.50]
    vectors = [unit(1, 0), unit(0, 1), unit(0, 0, 1)]  # the two leaders are different people
    assert rivals_to_check(sims, 0.566, 0.05) == [0, 1]
    assert margin_bands(sims, vectors, 0.566, 0.3993, 0.05) == [Band.UNCERTAIN, Band.UNCERTAIN, Band.UNCERTAIN]


def test_the_same_person_on_two_cameras_is_not_a_rival() -> None:
    sims = [0.70, 0.68]
    vectors = [unit(1, 0.1), unit(1, -0.1)]  # 0.98 alike: one person
    assert margin_bands(sims, vectors, 0.566, 0.3993, 0.05) == [Band.LIKELY_MATCH, Band.LIKELY_MATCH]


def test_no_rival_within_the_margin_keeps_likely_and_weak_results_are_dropped() -> None:
    sims = [0.80, 0.50, 0.30]
    assert rivals_to_check(sims, 0.566, 0.05) == []  # nothing to fetch
    assert margin_bands(sims, [None, None, None], 0.566, 0.3993, 0.05) == [Band.LIKELY_MATCH, Band.UNCERTAIN, None]
    assert margin_bands([0.70, 0.69], [None, None], 0.566, 0.3993, 0.0) == [Band.LIKELY_MATCH, Band.LIKELY_MATCH]
    assert margin_bands([0.70, 0.69], [None, None], 0.566, 0.3993, 0.05) == [Band.UNCERTAIN, Band.UNCERTAIN]  # unknown: safe side


def test_a_lower_likely_behind_a_better_different_person_is_uncertain_and_the_leader_stays_likely() -> None:
    sims = [0.80, 0.60]  # 0.20 apart: the leader has no rival; the second has a better, different-looking one above it
    assert rivals_to_check(sims, 0.566, 0.05) == [0, 1]
    assert margin_bands(sims, [unit(1, 0), unit(0, 1)], 0.566, 0.3993, 0.05) == [Band.LIKELY_MATCH, Band.UNCERTAIN]
    assert margin_bands(sims, [unit(1, 0.1), unit(1, -0.1)], 0.566, 0.3993, 0.05) == [Band.LIKELY_MATCH, Band.LIKELY_MATCH]


# --- The service: over-fetch, group, margin, trim -------------------------------------------------------------------


class FakeRepo:
    def __init__(self, rows: list[tuple[Observation, str | None, float]], vectors: dict[UUID, list[float]]) -> None:
        self.rows, self._vectors = rows, vectors
        self.limit: int | None = None
        self.vector_requests: list[list[UUID]] = []
        self.added: list[tuple[int, UUID, float, Band]] = []

    async def nearest(self, vector: str, *, limit: int, **_: Any) -> tuple[list[Any], int]:
        self.limit = limit
        return self.rows[:limit], len(self.rows)

    async def vectors(self, ids: list[UUID]) -> dict[UUID, list[float]]:
        self.vector_requests.append(list(ids))
        return {i: self._vectors[i] for i in ids if i in self._vectors}

    async def camera_coverage(self, *_: Any) -> list[Any]:
        return []

    async def add_search(self, *_: Any, **__: Any) -> None:
        return None

    async def add_candidate(self, search_id: UUID, rank: int, observation: Observation, similarity: float, band: Band, crop: Any) -> None:
        self.added.append((rank, observation.id, similarity, band))

    async def set_candidate_count(self, *_: Any) -> None:
        return None

    async def search(self, search_id: UUID) -> object:
        return object()


class Nothing:
    async def record(self, *_: Any, **__: Any) -> None:
        return None

    async def commit(self) -> None:
        return None


def run(repo: FakeRepo, *, max_results: int = 50, margin: float = 0.05) -> FakeRepo:
    service = PersonSearchService(repo, SimpleNamespace(), Nothing(), Nothing(), likely=0.566, uncertain=0.3993, max_results=max_results, margin=margin, clock=lambda: NOW)  # type: ignore[arg-type]  # fmt: skip
    actor = SimpleNamespace(organization_id=uuid4(), campus_id=uuid4())
    asyncio.run(service._run(actor, kind="OBSERVATION", vector="[1]", scope=SearchScope(), reference_observation=None, reference_bytes=None, model_version=None))  # type: ignore[arg-type]  # fmt: skip
    return repo


def test_the_service_groups_tracks_before_banding_and_limits_results_after() -> None:
    walk = [obs(CAM_A, 7, s) for s in range(6)]  # one person walking past camera A: six observations
    other = obs(CAM_B, 3)
    rows = [(o, None, 0.90 - 0.01 * i) for i, o in enumerate(walk)] + [(other, None, 0.50)]
    repo = run(FakeRepo(rows, {}), max_results=2)
    assert repo.limit == 20  # max_results x 10 read, so the grouping still fills the page
    assert [(c[1], c[3]) for c in repo.added] == [(walk[0].id, Band.LIKELY_MATCH), (other.id, Band.UNCERTAIN)]
    assert repo.vector_requests == []  # no LIKELY result had a close neighbour
    assert run(FakeRepo(rows, {}), max_results=500).limit == MAX_FETCH


def test_the_service_downgrades_an_ambiguous_likely_and_fetches_only_the_vectors_it_needs() -> None:
    a, b, far = obs(CAM_A, 1), obs(CAM_B, 2), obs(CAM_C, 3)
    rows = [(a, None, 0.72), (b, None, 0.70), (far, None, 0.45)]
    repo = run(FakeRepo(rows, {a.id: unit(1, 0), b.id: unit(0, 1)}))
    assert [c[3] for c in repo.added] == [Band.UNCERTAIN, Band.UNCERTAIN, Band.UNCERTAIN]
    assert repo.vector_requests == [[a.id, b.id]]
    same = run(FakeRepo(rows, {a.id: unit(1, 0.1), b.id: unit(1, -0.1)}))  # one person on two cameras
    assert [c[3] for c in same.added] == [Band.LIKELY_MATCH, Band.LIKELY_MATCH, Band.UNCERTAIN]
    off = run(FakeRepo(rows, {}), margin=0.0)
    assert [c[3] for c in off.added][:2] == [Band.LIKELY_MATCH, Band.LIKELY_MATCH] and off.vector_requests == []


# --- A1: photo pre-processing = the vision workers' --------------------------------------------------------------------


def png(array: np.ndarray, orientation: int | None = None) -> bytes:
    image = Image.fromarray(array)
    out = io.BytesIO()
    if orientation is None:
        image.save(out, format="PNG")
    else:
        exif = Image.Exif()
        exif[0x0112] = orientation
        image.save(out, format="PNG", exif=exif)
    return out.getvalue()


def worker_preprocess(rgb: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """``services/cv_inference`` ``PersonReIdOnnxEmbedder.preprocess`` on the same picture (it receives BGR crops)."""
    import cv2

    bgr = rgb[:, :, ::-1]
    h, w = bgr.shape[:2]
    interpolation = cv2.INTER_AREA if size[0] * size[1] < w * h else cv2.INTER_LINEAR
    resized = bgr if (w, h) == size else cv2.resize(bgr, size, interpolation=interpolation)
    mean, std = np.asarray([0.485, 0.456, 0.406], np.float32), np.asarray([0.229, 0.224, 0.225], np.float32)
    array = (resized[:, :, ::-1].astype(np.float32) * (1 / 255) - mean) / std
    return np.ascontiguousarray(array.transpose(2, 0, 1)[None])


@pytest.mark.parametrize("shape", [(600, 300), (100, 50), (256, 128), (333, 97)])
def test_photo_preprocessing_matches_the_workers_exactly(shape: tuple[int, int]) -> None:
    assert reid_embedder._cv2 is not None
    rgb = np.random.default_rng(shape[0]).integers(0, 256, (*shape, 3), dtype=np.uint8)
    ours = preprocess_photo(png(rgb), (128, 256))
    assert ours.shape == (1, 3, 256, 128) and ours.dtype == np.float32
    assert np.array_equal(ours, worker_preprocess(rgb, (128, 256)))
    fallback = preprocess_photo(png(rgb), (128, 256), use_cv2=False)  # Pillow without OpenCV: close, not exact
    assert fallback.shape == ours.shape and float(np.abs(fallback - ours).mean()) < 0.5


def test_a_phone_photo_is_turned_upright_from_its_exif_orientation() -> None:
    upright = np.zeros((64, 32, 3), np.uint8)
    upright[:32] = (255, 0, 0)  # red head, blue legs
    upright[32:] = (0, 0, 255)
    stored = np.ascontiguousarray(np.rot90(upright))  # saved sideways (90 degrees counter-clockwise) ...
    tagged = preprocess_photo(png(stored, orientation=6), (32, 64))  # ... with "rotate 90 clockwise to view"
    assert np.array_equal(tagged, preprocess_photo(png(upright), (32, 64)))
    assert not np.array_equal(preprocess_photo(png(stored), (32, 64)), tagged)


def test_colour_order_and_unreadable_photos() -> None:
    rgb = np.random.default_rng(1).integers(0, 256, (64, 32, 3), dtype=np.uint8)
    plain = {"mean": (0, 0, 0), "std": (1, 1, 1)}
    as_rgb = preprocess_photo(png(rgb), (32, 64), color_order="RGB", **plain)
    as_bgr = preprocess_photo(png(rgb), (32, 64), color_order="BGR", **plain)
    assert np.array_equal(as_bgr, as_rgb[:, ::-1])
    with pytest.raises(ValueError):
        preprocess_photo(b"not a picture", (32, 64))


def test_a_manifest_that_failed_its_parity_check_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))  # never the real runtime here
    manifest = tmp_path / "reid.manifest.json"
    manifest.write_text(json.dumps({"task": "person_reid", "file": "x.onnx", "export": {"parity_passed": False}}))
    with pytest.raises(ReIdModelUnavailable, match="parity"):
        OnnxReIdEmbedder(manifest)
    manifest.write_text(json.dumps({"task": "person_reid", "file": "missing.onnx", "export": {"parity_passed": True}}))
    with pytest.raises(ReIdModelUnavailable, match="missing"):  # past the parity check
        OnnxReIdEmbedder(manifest)
