"""CUHK03 evaluation protocol (decision D-031 hardening, A8): the standard multi-shot CMC by default (as published on
the 767/700 split); the reference code's single-gallery-shot CMC only on request, with one gallery image of every
identity (not only of the query's). NumPy only: no model, no GPU."""

from __future__ import annotations

import numpy as np
import pytest

from evaluation.metrics_reid import evaluate_rank, use_cuhk03_single_shot

# One query (person 1, camera 0). Person 5 fills ranks 1-3 with three images; person 1 is at rank 4; person 7 last.
DIST = np.array([[0.1, 0.2, 0.3, 0.4, 0.5]])
G_PIDS, G_CAMS = [5, 5, 5, 1, 7], [1, 1, 2, 1, 1]


def test_single_shot_is_opt_in_and_only_for_cuhk03() -> None:
    assert use_cuhk03_single_shot("cuhk03") is False
    assert use_cuhk03_single_shot("cuhk03", True) is True
    assert use_cuhk03_single_shot("market1501", True) is False
    assert use_cuhk03_single_shot("msmt17", True) is False


def test_multi_shot_counts_every_gallery_image() -> None:
    report = evaluate_rank(DIST, [1], G_PIDS, [0], G_CAMS, ranks=(1, 2, 4), cuhk03_protocol=False)
    assert report.cmc == {1: 0.0, 2: 0.0, 4: 1.0}
    assert report.mAP == pytest.approx(1 / 4)


def test_single_shot_keeps_one_image_of_every_identity() -> None:
    """Person 5's three images count once, so person 1 is second. (The old rule kept every negative image: rank 4.)"""
    report = evaluate_rank(DIST, [1], G_PIDS, [0], G_CAMS, ranks=(1, 2, 3), cuhk03_protocol=True, repeats=10)
    assert report.cmc == {1: 0.0, 2: 1.0, 3: 1.0}
    assert report.mAP == pytest.approx(1 / 4)  # the average precision always uses the full list


def test_with_one_image_per_identity_both_protocols_agree() -> None:
    rng = np.random.default_rng(3)
    q_pids, q_cams = np.arange(6), np.zeros(6, int)
    g_pids, g_cams = np.arange(10), np.ones(10, int)
    dist = rng.random((6, 10))
    multi = evaluate_rank(dist, q_pids, g_pids, q_cams, g_cams, ranks=(1, 5), cuhk03_protocol=False)
    single = evaluate_rank(dist, q_pids, g_pids, q_cams, g_cams, ranks=(1, 5), cuhk03_protocol=True)
    assert single.cmc == pytest.approx(multi.cmc) and single.mAP == pytest.approx(multi.mAP)


def test_single_shot_is_reproducible_and_stays_within_the_multi_shot_bounds() -> None:
    rng = np.random.default_rng(7)
    g_pids = np.repeat(np.arange(20), 4)
    g_cams = np.tile([1, 2, 3, 4], 20)
    q_pids, q_cams = np.arange(20), np.zeros(20, int)
    dist = rng.random((20, 80))
    a = evaluate_rank(dist, q_pids, g_pids, q_cams, g_cams, ranks=(1, 5), cuhk03_protocol=True, seed=1)
    b = evaluate_rank(dist, q_pids, g_pids, q_cams, g_cams, ranks=(1, 5), cuhk03_protocol=True, seed=1)
    assert a.cmc == b.cmc and a.mAP == b.mAP
    assert all(0.0 <= v <= 1.0 for v in a.cmc.values()) and a.cmc[1] <= a.cmc[5]
