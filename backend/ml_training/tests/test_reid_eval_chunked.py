"""The memory-bounded Re-ID evaluation (chunked ranking + histogram band calibration) against the full-matrix
reference: identical CMC / mAP, band thresholds within 1e-4, exact counts for applied bands."""

from __future__ import annotations

import numpy as np
import pytest

from evaluation.metrics_reid import (
    _normalized,
    calibrate_bands,
    calibrate_bands_from_histogram,
    evaluate_rank,
    evaluate_rank_and_bands,
    pair_similarities,
)


def _split(seed: int, num_q: int = 60, num_g: int = 400, people: int = 40, cams: int = 4, dim: int = 16):
    rng = np.random.default_rng(seed)
    identity = rng.normal(size=(people, dim))
    q_pids = rng.integers(0, people, num_q)
    g_pids = rng.integers(0, people, num_g)
    g_pids[:12] = -1  # junk gallery images are ignored by both paths
    q_feats = identity[q_pids] + rng.normal(scale=0.9, size=(num_q, dim))
    g_feats = identity[np.where(g_pids < 0, 0, g_pids)] + rng.normal(scale=0.9, size=(num_g, dim))
    return q_feats, g_feats, q_pids, g_pids, rng.integers(0, cams, num_q), rng.integers(0, cams, num_g)


@pytest.mark.parametrize("cuhk03_protocol", [False, True])
@pytest.mark.parametrize("chunk_size", [1, 7, 256])
def test_chunked_ranking_equals_the_full_matrix_reference(cuhk03_protocol: bool, chunk_size: int) -> None:
    q, g, qp, gp, qc, gc = _split(seed=3)
    reference = evaluate_rank(1.0 - _normalized(q) @ _normalized(g).T, qp, gp, qc, gc, cuhk03_protocol=cuhk03_protocol)
    chunked, _, _ = evaluate_rank_and_bands(q, g, qp, gp, qc, gc, cuhk03_protocol=cuhk03_protocol, chunk_size=chunk_size)
    assert chunked.cmc == reference.cmc
    assert chunked.mAP == reference.mAP
    assert (chunked.queries_evaluated, chunked.queries_skipped) == (reference.queries_evaluated, reference.queries_skipped)


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
def test_histogram_bands_match_the_sorted_reference_within_1e4(seed: int) -> None:
    q, g, qp, gp, qc, gc = _split(seed=seed, num_q=120, num_g=900)
    sims, is_match = pair_similarities(q, g, qp, gp, qc, gc)
    reference = calibrate_bands(sims, is_match, likely_precision=0.95, uncertain_precision=0.5)
    _, streamed, _ = evaluate_rank_and_bands(q, g, qp, gp, qc, gc, chunk_size=17)
    assert abs(streamed.likely_threshold - reference.likely_threshold) <= 1e-4
    assert abs(streamed.uncertain_threshold - reference.uncertain_threshold) <= 1e-4
    assert (streamed.positive_pairs, streamed.negative_pairs) == (reference.positive_pairs, reference.negative_pairs)
    assert streamed.positive_similarity_mean == pytest.approx(reference.positive_similarity_mean, abs=1e-6)
    assert streamed.negative_similarity_mean == pytest.approx(reference.negative_similarity_mean, abs=1e-6)
    # Same rule as the full sort; only the reference's 1 - (1 - x) rounding can reorder near-ties.
    assert streamed.likely_precision == pytest.approx(reference.likely_precision, abs=1e-3)
    assert streamed.uncertain_precision == pytest.approx(reference.uncertain_precision, abs=1e-3)
    assert streamed.likely_precision >= 0.95 and streamed.uncertain_precision >= 0.5


def test_applied_bands_are_counted_exactly() -> None:
    q, g, qp, gp, qc, gc = _split(seed=7)
    sims, is_match = pair_similarities(q, g, qp, gp, qc, gc)
    bands = {"likely_match": 0.8, "uncertain": 0.5}
    _, _, applied = evaluate_rank_and_bands(q, g, qp, gp, qc, gc, chunk_size=9, bands=bands)
    above, between = sims >= 0.8, (sims >= 0.5) & (sims < 0.8)
    assert applied is not None
    assert applied["likely_match"]["pairs"] == int(above.sum())
    assert applied["likely_match"]["precision"] == round(float(is_match[above].mean()), 4)
    assert applied["uncertain"]["pairs"] == int(between.sum())
    assert applied["uncertain"]["precision"] == round(float(is_match[between].mean()), 4)
    assert applied["recall_of_true_matches_as_likely"] == round(float((above & is_match).sum() / is_match.sum()), 4)


def test_bin_level_fallback_stays_within_one_bin() -> None:
    """With the exact refinement disabled (``max_refine_pairs=0``), the bin-level bands are reported: each threshold
    is a bin edge and its precision is exactly that of applying it."""
    q, g, qp, gp, qc, gc = _split(seed=2, num_q=120, num_g=900)
    sims, is_match = pair_similarities(q, g, qp, gp, qc, gc)
    _, binned, _ = evaluate_rank_and_bands(q, g, qp, gp, qc, gc, max_refine_pairs=0)
    assert binned.likely_precision == pytest.approx(float(is_match[sims >= binned.likely_threshold].mean()), abs=1e-3)
    assert binned.likely_precision >= 0.95 and binned.uncertain_precision >= 0.5


def test_histogram_calibration_edge_cases() -> None:
    edges = np.linspace(-1.0, 1.0, 5)  # 4 bins
    none_ok = calibrate_bands_from_histogram(np.array([0, 0, 0, 0]), np.array([5, 5, 5, 5]), edges)
    assert (none_ok.likely_threshold, none_ok.likely_precision) == (1.0, 0.0)
    clean = calibrate_bands_from_histogram(np.array([0, 0, 0, 10]), np.array([10, 10, 0, 0]), edges)
    assert clean.likely_threshold == 0.5 and clean.likely_precision == 1.0  # everything >= 0.5 is a match
    with pytest.raises(ValueError):
        calibrate_bands_from_histogram(np.ones(4), np.ones(4), edges, likely_precision=0.4, uncertain_precision=0.5)
