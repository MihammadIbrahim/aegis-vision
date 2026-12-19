"""Re-identification evaluation: CMC (Rank-k) and mAP under the standard Market-1501 protocol, and
the calibration of cosine-similarity bands for the runtime.

Protocol (Zheng et al., 2015), as implemented in the reference evaluation code: for each query,
gallery images with the **same person id and the same camera** are removed (they are the same
tracklet, not a re-identification), junk images (pid −1) are removed, and the remaining ranked list
gives the CMC curve and the average precision. Queries with no valid match are skipped.

CUHK03 (767/700 split, Zhong et al. 2017) is evaluated with this same **multi-shot** protocol by default, as the
published results on that split are. ``cuhk03_protocol=True`` is the opt-in legacy **single-gallery-shot** CMC of the
reference code (torchreid ``eval_cuhk03``): per repeat, one random gallery image of **every** identity is kept, the
CMC is averaged over ``repeats``; the average precision always uses the full ranked list. Choose it with
``use_cuhk03_single_shot`` (``evaluate_reid.py --cuhk03-single-shot``, training config ``eval.cuhk03_single_shot``).

Bands: the runtime labels a candidate ``LIKELY_MATCH``, ``UNCERTAIN`` or ``NO_RELIABLE_MATCH`` from
its cosine similarity. ``calibrate_bands`` picks the two thresholds from validation pairs so that
``LIKELY_MATCH`` reaches a target precision (default 0.95) and ``UNCERTAIN`` a lower one (0.5). A
``LIKELY_MATCH`` is still a candidate for human review, never a confirmed identity.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np


def cosine_distance(query: np.ndarray, gallery: np.ndarray) -> np.ndarray:
    q = query / np.clip(np.linalg.norm(query, axis=1, keepdims=True), 1e-12, None)
    g = gallery / np.clip(np.linalg.norm(gallery, axis=1, keepdims=True), 1e-12, None)
    return 1.0 - q @ g.T


@dataclass
class ReidReport:
    cmc: dict[int, float]
    mAP: float
    queries_evaluated: int
    queries_skipped: int

    def as_dict(self) -> dict[str, object]:
        return {
            **{f"rank{k}": round(v, 4) for k, v in self.cmc.items()},
            "mAP": round(self.mAP, 4),
            "queries_evaluated": self.queries_evaluated,
            "queries_skipped": self.queries_skipped,
        }


def use_cuhk03_single_shot(layout: str, single_shot: bool = False) -> bool:
    """The ``cuhk03_protocol`` argument for a dataset layout: single-gallery-shot only when asked for, and only for
    CUHK03 (every other layout, and CUHK03 by default, uses the standard multi-shot protocol)."""
    return layout == "cuhk03" and bool(single_shot)


def evaluate_rank(
    distmat: np.ndarray,
    q_pids: Sequence[int],
    g_pids: Sequence[int],
    q_camids: Sequence[int],
    g_camids: Sequence[int],
    *,
    ranks: Sequence[int] = (1, 5, 10),
    cuhk03_protocol: bool = False,
    repeats: int = 10,
    seed: int = 0,
) -> ReidReport:
    q_pids_a, g_pids_a = np.asarray(q_pids), np.asarray(g_pids)
    q_cams, g_cams = np.asarray(q_camids), np.asarray(g_camids)
    num_q, num_g = distmat.shape
    max_rank = max(ranks)
    if num_g < max_rank:
        max_rank = num_g
    indices = np.argsort(distmat, axis=1)
    matches = (g_pids_a[indices] == q_pids_a[:, None]).astype(np.int32)
    all_cmc, all_ap = [], []
    rng = np.random.default_rng(seed)
    skipped = 0
    for qi in range(num_q):
        scored = _score_query(indices[qi], matches[qi], q_pids_a[qi], q_cams[qi], g_pids_a, g_cams, max_rank=max_rank, cuhk03_protocol=cuhk03_protocol, repeats=repeats, rng=rng)
        if scored is None:
            skipped += 1
            continue
        all_cmc.append(scored[0])
        all_ap.append(scored[1])
    if not all_cmc:
        raise ValueError("no query had a valid cross-camera match in the gallery")
    cmc_mean = np.mean(np.stack(all_cmc), axis=0)
    return ReidReport({k: float(cmc_mean[k - 1]) for k in ranks if k <= max_rank}, float(np.mean(all_ap)), len(all_ap), skipped)


def _score_query(
    order: np.ndarray,
    match_row: np.ndarray,
    q_pid: int,
    q_cam: int,
    g_pids: np.ndarray,
    g_cams: np.ndarray,
    *,
    max_rank: int,
    cuhk03_protocol: bool,
    repeats: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, float] | None:
    """CMC curve (``max_rank`` long) and average precision of one query from its gallery ranking ``order``
    (``match_row[j]`` = gallery ``order[j]`` is the query's person). ``None`` when no valid match remains."""
    remove = (g_pids[order] == q_pid) & (g_cams[order] == q_cam)
    remove |= g_pids[order] == -1
    keep = ~remove
    raw = match_row[keep]
    if not raw.any():
        return None
    if cuhk03_protocol:
        # single-gallery-shot: one random gallery image per identity (positives and negatives alike), kept in rank order
        kept_g_pids = g_pids[order][keep]
        identities = int(np.unique(kept_g_pids).size)
        cmc_accum = np.zeros(identities)
        for _ in range(repeats):
            by_pid = np.lexsort((rng.random(len(kept_g_pids)), kept_g_pids))  # per identity, a random order
            first = np.ones(len(by_pid), dtype=bool)
            first[1:] = kept_g_pids[by_pid][1:] != kept_g_pids[by_pid][:-1]
            chosen = np.sort(by_pid[first])
            cmc = np.cumsum(raw[chosen])
            cmc[cmc > 1] = 1
            cmc_accum += cmc
        cmc_curve = cmc_accum / repeats
    else:
        cmc_curve = np.cumsum(raw)
        cmc_curve[cmc_curve > 1] = 1
    # A copy, not a view: a kept slice would pin the query's whole gallery-length curve (1.6 GB over MSMT17's queries).
    cmc_out = cmc_curve[:max_rank].copy() if len(cmc_curve) >= max_rank else np.pad(cmc_curve, (0, max_rank - len(cmc_curve)), constant_values=cmc_curve[-1])
    num_rel = raw.sum()
    tmp = np.cumsum(raw) / np.arange(1, len(raw) + 1)
    return cmc_out, float((tmp * raw).sum() / num_rel)


@dataclass
class BandCalibration:
    likely_threshold: float
    uncertain_threshold: float
    likely_precision: float
    uncertain_precision: float
    positive_pairs: int
    negative_pairs: int
    positive_similarity_mean: float
    negative_similarity_mean: float

    def as_dict(self) -> dict[str, float | int]:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in vars(self).items()}


def pair_similarities(q_feats: np.ndarray, g_feats: np.ndarray, q_pids: Sequence[int], g_pids: Sequence[int], q_camids: Sequence[int], g_camids: Sequence[int]) -> tuple[np.ndarray, np.ndarray]:
    """Cosine similarities of every cross-camera query/gallery pair and whether the pair is a true
    match. Same-camera pairs are excluded, as in the runtime, which never matches within one camera."""
    sims = 1.0 - cosine_distance(q_feats, g_feats)
    same_pid = np.asarray(q_pids)[:, None] == np.asarray(g_pids)[None, :]
    cross_camera = np.asarray(q_camids)[:, None] != np.asarray(g_camids)[None, :]
    valid = cross_camera & (np.asarray(g_pids)[None, :] != -1)
    return sims[valid], same_pid[valid]


def calibrate_bands(similarities: np.ndarray, is_match: np.ndarray, *, likely_precision: float = 0.95, uncertain_precision: float = 0.5) -> BandCalibration:
    """Lowest thresholds at which precision (matches among pairs above the threshold) reaches the
    targets. Precision is monotone enough in practice; the scan goes from high to low similarity."""
    if not 0 < uncertain_precision <= likely_precision <= 1:
        raise ValueError("0 < uncertain_precision <= likely_precision <= 1")
    order = np.argsort(-similarities)
    sims_sorted, match_sorted = similarities[order], is_match[order].astype(np.float64)
    cumulative_precision = np.cumsum(match_sorted) / np.arange(1, len(match_sorted) + 1)

    def lowest_threshold(target: float) -> tuple[float, float]:
        ok = np.where(cumulative_precision >= target)[0]
        if ok.size == 0:
            return 1.0, 0.0
        # The longest prefix whose precision stays at or above the target.
        last = ok[0]
        for index in ok:
            if index > last + 1:
                break
            last = index
        return float(sims_sorted[last]), float(cumulative_precision[last])

    likely, likely_p = lowest_threshold(likely_precision)
    uncertain, uncertain_p = lowest_threshold(uncertain_precision)
    uncertain = min(uncertain, likely)
    positives, negatives = similarities[is_match], similarities[~is_match]
    return BandCalibration(
        likely_threshold=likely,
        uncertain_threshold=uncertain,
        likely_precision=likely_p,
        uncertain_precision=uncertain_p,
        positive_pairs=int(is_match.sum()),
        negative_pairs=int((~is_match).sum()),
        positive_similarity_mean=float(positives.mean()) if positives.size else float("nan"),
        negative_similarity_mean=float(negatives.mean()) if negatives.size else float("nan"),
    )


# --- memory-bounded evaluation for large splits (MSMT17 test: 5,376 x 37,904) -------------------------------------------

CALIBRATION_BINS = 20001  # similarity histogram over [-1, 1]: bin width 2 / 20001 < 1e-4
RANK_CHUNK = 256  # queries ranked at a time: peak ~ RANK_CHUNK x gallery x 29 bytes


def _normalized(features: np.ndarray) -> np.ndarray:
    features = np.asarray(features, dtype=np.float32)
    return features / np.clip(np.linalg.norm(features, axis=1, keepdims=True), 1e-12, None)


def _lowest_threshold_sorted(sims_desc: np.ndarray, match_desc: np.ndarray, target: float) -> tuple[float, float] | None:
    """``calibrate_bands``' rule on pairs sorted by descending similarity: the longest run of prefixes, starting at
    the first one, whose precision reaches ``target``. ``None`` if no prefix reaches it."""
    precision = np.cumsum(match_desc, dtype=np.float64) / np.arange(1, len(match_desc) + 1)
    ok = np.where(precision >= target)[0]
    if ok.size == 0:
        return None
    breaks = np.where(np.diff(ok) > 1)[0]
    last = ok[breaks[0]] if breaks.size else ok[-1]
    return float(sims_desc[last]), float(precision[last])


def _band_cut(positive_counts: np.ndarray, negative_counts: np.ndarray, edges: np.ndarray, target: float) -> float | None:
    """A similarity ``c`` such that the run ``calibrate_bands`` finds for ``target`` lies among the pairs >= ``c``:
    the lower edge of the first bin (from the top) that ends below ``target`` after a bin in which some ordering of
    its pairs could reach it. ``None`` if no bin qualifies (then only the bin-level result is available)."""
    cp = ct = 0.0
    possible = False
    lowers = np.asarray(edges, dtype=np.float64)[:-1]
    for b in range(len(positive_counts) - 1, -1, -1):
        pk, tk = float(positive_counts[b]), float(positive_counts[b] + negative_counts[b])
        if tk == 0:
            continue
        if pk > 0 and (cp + pk) / (ct + pk) >= target:
            possible = True
        cp, ct = cp + pk, ct + tk
        if possible and cp / ct < target:
            return float(lowers[b])
    return None


def calibrate_bands_from_histogram(
    positive_counts: np.ndarray,
    negative_counts: np.ndarray,
    edges: np.ndarray,
    *,
    likely_precision: float = 0.95,
    uncertain_precision: float = 0.5,
    positive_sum: float = 0.0,
    negative_sum: float = 0.0,
) -> BandCalibration:
    """``calibrate_bands`` from per-bin counts of matching / non-matching cross-camera pairs (``edges`` ascending).
    The scan goes from the highest non-empty bin down, exactly as ``calibrate_bands`` scans sorted pairs; a threshold
    is the lower edge of its bin, so the reported precision is exactly that of ``similarity >= threshold``."""
    if not 0 < uncertain_precision <= likely_precision <= 1:
        raise ValueError("0 < uncertain_precision <= likely_precision <= 1")
    pos_desc = np.asarray(positive_counts, dtype=np.float64)[::-1]
    tot_desc = pos_desc + np.asarray(negative_counts, dtype=np.float64)[::-1]
    lower_desc = np.asarray(edges, dtype=np.float64)[:-1][::-1]
    nonempty = tot_desc > 0
    cum_pos, cum_tot = np.cumsum(pos_desc)[nonempty], np.cumsum(tot_desc)[nonempty]
    lowers = lower_desc[nonempty]
    precision = cum_pos / np.maximum(cum_tot, 1)

    def lowest_threshold(target: float) -> tuple[float, float]:
        ok = np.where(precision >= target)[0]
        if ok.size == 0:
            return 1.0, 0.0
        breaks = np.where(np.diff(ok) > 1)[0]  # the run of consecutive ok bins starting at the first one
        last = ok[breaks[0]] if breaks.size else ok[-1]
        return float(lowers[last]), float(precision[last])

    likely, likely_p = lowest_threshold(likely_precision)
    uncertain, uncertain_p = lowest_threshold(uncertain_precision)
    uncertain = min(uncertain, likely)
    positives, negatives = int(np.sum(positive_counts)), int(np.sum(negative_counts))
    return BandCalibration(
        likely_threshold=likely,
        uncertain_threshold=uncertain,
        likely_precision=likely_p,
        uncertain_precision=uncertain_p,
        positive_pairs=positives,
        negative_pairs=negatives,
        positive_similarity_mean=positive_sum / positives if positives else float("nan"),
        negative_similarity_mean=negative_sum / negatives if negatives else float("nan"),
    )


def evaluate_rank_and_bands(
    q_feats: np.ndarray,
    g_feats: np.ndarray,
    q_pids: Sequence[int],
    g_pids: Sequence[int],
    q_camids: Sequence[int],
    g_camids: Sequence[int],
    *,
    ranks: Sequence[int] = (1, 5, 10),
    cuhk03_protocol: bool = False,
    repeats: int = 10,
    seed: int = 0,
    chunk_size: int = RANK_CHUNK,
    bins: int = CALIBRATION_BINS,
    likely_precision: float = 0.95,
    uncertain_precision: float = 0.5,
    bands: dict[str, float] | None = None,
    max_refine_pairs: int = 20_000_000,
) -> tuple[ReidReport, BandCalibration, dict[str, object] | None]:
    """``evaluate_rank`` + ``pair_similarities`` + band calibration without the query x gallery matrices: queries are
    ranked ``chunk_size`` at a time (same per-query scoring and random stream as ``evaluate_rank``) and cross-camera
    pair similarities are accumulated into a ``bins``-bin histogram. ``bands`` (thresholds from validation) are also
    applied exactly. A second chunked pass collects only the pairs above the similarity the histogram proves to
    contain the calibration run (``_band_cut``) and applies ``calibrate_bands``' exact rule to them, so the bands
    equal the full-sort result; if that set would exceed ``max_refine_pairs``, the bin-level bands (within one bin,
    < 1e-4, of the exact run's end) are kept. Peak memory ~ chunk_size x gallery x 29 bytes instead of ~50 bytes
    per query/gallery pair."""
    if chunk_size < 1 or bins < 2:
        raise ValueError("chunk_size >= 1 and bins >= 2")
    q, g = _normalized(q_feats), _normalized(g_feats)
    q_pids_a, g_pids_a = np.asarray(q_pids), np.asarray(g_pids)
    q_cams, g_cams = np.asarray(q_camids), np.asarray(g_camids)
    num_q, num_g = len(q), len(g)
    max_rank = min(max(ranks), num_g)
    rng = np.random.default_rng(seed)
    edges = np.linspace(-1.0, 1.0, bins + 1)
    pos_counts, neg_counts = np.zeros(bins, np.int64), np.zeros(bins, np.int64)
    pos_sum = neg_sum = 0.0
    applied = {"likely": 0, "likely_match": 0, "between": 0, "between_match": 0} if bands else None
    all_cmc, all_ap, skipped = [], [], 0
    gallery_valid = g_pids_a[None, :] != -1
    for start in range(0, num_q, chunk_size):
        stop = min(num_q, start + chunk_size)
        sims = q[start:stop] @ g.T
        indices = np.argsort(1.0 - sims, axis=1)
        matches = (g_pids_a[indices] == q_pids_a[start:stop, None]).astype(np.int32)
        for local, qi in enumerate(range(start, stop)):
            scored = _score_query(indices[local], matches[local], q_pids_a[qi], q_cams[qi], g_pids_a, g_cams, max_rank=max_rank, cuhk03_protocol=cuhk03_protocol, repeats=repeats, rng=rng)
            if scored is None:
                skipped += 1
                continue
            all_cmc.append(scored[0])
            all_ap.append(scored[1])
        del indices, matches
        valid = (q_cams[start:stop, None] != g_cams[None, :]) & gallery_valid
        same = q_pids_a[start:stop, None] == g_pids_a[None, :]
        positive, negative = sims[valid & same], sims[valid & ~same]
        pos_counts += np.histogram(np.clip(positive, -1.0, 1.0), bins=edges)[0]
        neg_counts += np.histogram(np.clip(negative, -1.0, 1.0), bins=edges)[0]
        pos_sum += float(positive.sum(dtype=np.float64))
        neg_sum += float(negative.sum(dtype=np.float64))
        if applied is not None:
            likely, uncertain = float(bands["likely_match"]), float(bands["uncertain"])  # type: ignore[index]
            for values, is_match in ((positive, True), (negative, False)):
                above = int((values >= likely).sum())
                between = int(((values >= uncertain) & (values < likely)).sum())
                applied["likely"] += above
                applied["between"] += between
                if is_match:
                    applied["likely_match"] += above
                    applied["between_match"] += between
    if not all_cmc:
        raise ValueError("no query had a valid cross-camera match in the gallery")
    cmc_mean = np.mean(np.stack(all_cmc), axis=0)
    report = ReidReport({k: float(cmc_mean[k - 1]) for k in ranks if k <= max_rank}, float(np.mean(all_ap)), len(all_ap), skipped)
    calibration = calibrate_bands_from_histogram(pos_counts, neg_counts, edges, likely_precision=likely_precision, uncertain_precision=uncertain_precision, positive_sum=pos_sum, negative_sum=neg_sum)
    calibration = _refine_bands(calibration, q, g, q_pids_a, g_pids_a, q_cams, g_cams, pos_counts, neg_counts, edges, chunk_size=chunk_size, likely_precision=likely_precision, uncertain_precision=uncertain_precision, max_pairs=max_refine_pairs)
    bands_applied = None
    if applied is not None:
        positives = int(pos_counts.sum())
        bands_applied = {
            "likely_match": {"threshold": float(bands["likely_match"]), "pairs": applied["likely"], "precision": round(applied["likely_match"] / applied["likely"], 4) if applied["likely"] else None},  # type: ignore[index]
            "uncertain": {"threshold": float(bands["uncertain"]), "pairs": applied["between"], "precision": round(applied["between_match"] / applied["between"], 4) if applied["between"] else None},  # type: ignore[index]
            "recall_of_true_matches_as_likely": round(applied["likely_match"] / max(1, positives), 4),
        }
    return report, calibration, bands_applied


def _refine_bands(
    binned: BandCalibration,
    q: np.ndarray,
    g: np.ndarray,
    q_pids: np.ndarray,
    g_pids: np.ndarray,
    q_cams: np.ndarray,
    g_cams: np.ndarray,
    pos_counts: np.ndarray,
    neg_counts: np.ndarray,
    edges: np.ndarray,
    *,
    chunk_size: int,
    likely_precision: float,
    uncertain_precision: float,
    max_pairs: int,
) -> BandCalibration:
    """Exact ``calibrate_bands`` thresholds from the pairs above the histogram's cut (see ``evaluate_rank_and_bands``)."""
    cuts = [_band_cut(pos_counts, neg_counts, edges, t) for t in (likely_precision, uncertain_precision)]
    if any(c is None for c in cuts):
        return binned
    cut = min(c for c in cuts if c is not None)
    first_bin = int(np.searchsorted(edges[:-1], cut, side="left"))
    if int(pos_counts[first_bin:].sum() + neg_counts[first_bin:].sum()) > max_pairs:
        return binned
    kept_sims, kept_match = [], []
    gallery_valid = g_pids[None, :] != -1
    for start in range(0, len(q), chunk_size):
        stop = min(len(q), start + chunk_size)
        sims = np.clip(q[start:stop] @ g.T, -1.0, 1.0)
        valid = (q_cams[start:stop, None] != g_cams[None, :]) & gallery_valid & (sims >= cut)
        kept_sims.append(sims[valid])
        kept_match.append((q_pids[start:stop, None] == g_pids[None, :])[valid])
    sims_all, match_all = np.concatenate(kept_sims), np.concatenate(kept_match)
    order = np.argsort(-sims_all)
    sims_desc, match_desc = sims_all[order], match_all[order].astype(np.float64)
    likely = _lowest_threshold_sorted(sims_desc, match_desc, likely_precision)
    uncertain = _lowest_threshold_sorted(sims_desc, match_desc, uncertain_precision)
    likely_t, likely_p = likely if likely is not None else (binned.likely_threshold, binned.likely_precision)
    uncertain_t, uncertain_p = uncertain if uncertain is not None else (binned.uncertain_threshold, binned.uncertain_precision)
    return BandCalibration(
        likely_threshold=likely_t,
        uncertain_threshold=min(uncertain_t, likely_t),
        likely_precision=likely_p,
        uncertain_precision=uncertain_p,
        positive_pairs=binned.positive_pairs,
        negative_pairs=binned.negative_pairs,
        positive_similarity_mean=binned.positive_similarity_mean,
        negative_similarity_mean=binned.negative_similarity_mean,
    )
