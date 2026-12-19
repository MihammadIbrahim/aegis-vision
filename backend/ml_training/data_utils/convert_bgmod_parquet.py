"""Market1501-Background-Modified (Hugging Face parquet) → a small, leakage-guarded training sample in Market layout.

The parquet release stores each Market-1501 crop 11 times with the background replaced (solid colours, noise), as
rows ``image{bytes}, pid, camid``. Its ``pid`` is **renumbered** per split (0..750) and the file names are gone, so it
cannot be joined to Market-1501 by id. This script restores the link from the pixels: a background-edited image keeps
the person's pixels unchanged, so the original crop agrees with it on the person area (≈20–40 % of the pixels) while
every other crop agrees almost nowhere.

    python -m data_utils.convert_bgmod_parquet --parquet-dir <...>/Market1501-Background-Modified/data \\
        --market-train datasets/raw/Market-1501/bounding_box_train --out datasets/raw/Market1501-BgMod

Leakage guards (all enforced here or by the training config):

1. only ``bounding_box_train-*.parquet`` is converted; ``query`` / ``bounding_box_test`` (Market's test people) are
   only *probed* (guard 3);
2. output names carry the **Market-1501 pid and camera** (``0002_c1_bgmod_000123.png``), so with the same
   ``namespace`` in the config both sources share person ids: holding out a Market person for validation removes
   its edited copies from training too;
3. every mapped id must be a Market-1501 training id (asserted); a sample of the bg-mod query / gallery images (Market's
   test people) is matched against the Market training crops: a match means the Market copy holds test people
   (``--probe-policy fail``, the default, refuses; ``report`` records ``market_copy_contains_test_people`` for a run
   that never benchmarks on Market-1501 test);
4. and 5. the training config marks the source ``synthetic: true`` (never a validation or test image, never held
   out) and ``subset_of: market1501``.

Identities whose mapping is not confident (too few agreeing votes, a conflicting vote, or two bg-mod ids claiming
one Market id) are left out, never guessed. A fixed ``fraction`` of rows (hash of file and row) is written, so the
sample is the same on every run. ``conversion_report.json`` records every count and decision.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from PIL import Image

from data_utils.common import stable_split, utc_now

logger = logging.getLogger("convert_bgmod")
_MARKET = re.compile(r"^(\d+)_c(\d+)")
STRIDE = 2  # compare every 2nd pixel in each direction: 4x faster, still thousands of pixels per crop


class MappingError(RuntimeError):
    pass


def _pixels(data: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(data)) as image:
        array = np.asarray(image.convert("RGB"))
    return array[::STRIDE, ::STRIDE]


def load_market(folder: Path) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Camera (1-based) → (pids, pixel array [n, h, w, 3] uint8) of the Market-1501 training crops."""
    by_cam: dict[int, list[tuple[int, np.ndarray]]] = defaultdict(list)
    for path in sorted(folder.glob("*.jpg")):
        match = _MARKET.match(path.name)
        if match:
            by_cam[int(match.group(2))].append((int(match.group(1)), _pixels(path.read_bytes())))
    if not by_cam:
        raise MappingError(f"no Market-1501 crops in {folder}")
    shape = Counter(a.shape for items in by_cam.values() for _, a in items).most_common(1)[0][0]
    return {cam: (np.array([p for p, a in items if a.shape == shape]), np.stack([a for _, a in items if a.shape == shape])) for cam, items in by_cam.items()}


def person_mask(pixels: np.ndarray, min_share: float = 0.1) -> np.ndarray:
    """Pixels that are not the replaced background: a solid background is the most frequent exact colour. Without
    this, a black or white background "agrees" with every dark or bright area of an unrelated crop."""
    packed = (pixels[..., 0].astype(np.int32) << 16) | (pixels[..., 1].astype(np.int32) << 8) | pixels[..., 2].astype(np.int32)
    colours, counts = np.unique(packed, return_counts=True)
    if counts.max() < min_share * packed.size:  # noise background: no dominant colour, noise rarely agrees anyway
        return np.ones(packed.shape, bool)
    return packed != colours[counts.argmax()]


def best_match(pixels: np.ndarray, pids: np.ndarray, market: np.ndarray, tolerance: int = 3) -> tuple[int, float, float]:
    """(best pid, its agreement, best agreement of any *other* pid): agreement = share of all pixels that are person
    pixels (``person_mask``) and within ``tolerance`` of the Market crop in every channel."""
    if pixels.shape != market.shape[1:]:
        return -1, 0.0, 0.0
    scores = np.empty(len(market), np.float32)
    target = pixels.astype(np.int16)
    mask = person_mask(pixels)
    for start in range(0, len(market), 512):
        chunk = market[start : start + 512].astype(np.int16)
        scores[start : start + 512] = ((np.abs(chunk - target).max(axis=3) <= tolerance) & mask).mean(axis=(1, 2))
    order = np.argsort(-scores)
    pid = int(pids[order[0]])
    other = next((float(scores[i]) for i in order[1:] if int(pids[i]) != pid), 0.0)
    return pid, float(scores[order[0]]), other


def _row_groups(files: Sequence[Path]):
    """Yields (file index, file, row group index, first row of the group)."""
    for fi, path in enumerate(files):
        meta = pq.ParquetFile(path).metadata
        first = 0
        for gi in range(meta.num_row_groups):
            yield fi, path, gi, first
            first += meta.row_group(gi).num_rows


def convert(parquet_dir: Path, market_train: Path, out: Path, *, fraction: float = 0.1, seed: int = 42, votes: int = 5, min_score: float = 0.15, min_margin: float = 0.08, min_agreeing: int = 2, probe: int = 60, probe_policy: str = "fail") -> dict[str, object]:
    train_files = sorted(parquet_dir.glob("bounding_box_train-*.parquet"))
    test_files = sorted(parquet_dir.glob("query-*.parquet")) + sorted(parquet_dir.glob("bounding_box_test-*.parquet"))
    if not train_files:
        raise MappingError(f"no bounding_box_train-*.parquet in {parquet_dir}")
    params = {"scoring": "person-mask-v2", "fraction": fraction, "seed": seed, "votes": votes, "min_score": min_score, "min_margin": min_margin, "min_agreeing": min_agreeing, "probe_policy": probe_policy, "stride": STRIDE, "train_files": [f.name for f in train_files]}
    report_path = out / "conversion_report.json"
    if report_path.is_file():
        previous = json.loads(report_path.read_text(encoding="utf-8"))
        if previous.get("params") == params and previous.get("complete"):
            logger.info("already converted with the same parameters: %s", report_path)
            return previous

    # Pass 1: ids and cameras only → the sample and the vote rows.
    rows: dict[tuple[int, int], tuple[int, int]] = {}  # (file, row) -> (bg pid, camid)
    for fi, path in enumerate(train_files):
        table = pq.read_table(path, columns=["pid", "camid"])
        for row, (pid, cam) in enumerate(zip(table["pid"].to_pylist(), table["camid"].to_pylist(), strict=True)):
            rows[(fi, row)] = (int(pid), int(cam))
    sample = {key for key in rows if stable_split(f"bgmod:{train_files[key[0]].name}:{key[1]}", (1 - fraction, fraction), seed) == 1}
    by_pid: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for key in sorted(rows):
        by_pid[rows[key][0]].append(key)
    vote_rows: set[tuple[int, int]] = set()
    for keys in by_pid.values():
        ordered = sorted(keys, key=lambda k: (k not in sample, stable_split(f"vote:{k}", (0.5, 0.5), seed), k))
        chosen, cams = [], set()
        for key in ordered:  # one per camera first, then any
            if rows[key][1] not in cams:
                chosen.append(key)
                cams.add(rows[key][1])
            if len(chosen) == votes:
                break
        for key in ordered:
            if len(chosen) >= votes:
                break
            if key not in chosen:
                chosen.append(key)
        vote_rows.update(chosen)
    logger.info("rows %d, identities %d, sample %d (%.1f %%), vote images %d", len(rows), len(by_pid), len(sample), 100 * len(sample) / len(rows), len(vote_rows))

    # Pass 2: votes.
    market = load_market(market_train)
    market_pids = {int(p) for pids, _ in market.values() for p in pids}
    logger.info("Market-1501 training crops: %d identities, cameras %s", len(market_pids), sorted(market))
    pid_votes: dict[int, list[tuple[int, float, float]]] = defaultdict(list)
    for fi, path, gi, first in _row_groups(train_files):
        wanted = [k for k in range(first, first + pq.ParquetFile(path).metadata.row_group(gi).num_rows) if (fi, k) in vote_rows]
        if not wanted:
            continue
        images = pq.ParquetFile(path).read_row_group(gi, columns=["image"])["image"].to_pylist()
        for k in wanted:
            bg_pid, cam = rows[(fi, k)]
            pids, array = market.get(cam + 1, (np.array([]), np.empty((0,))))
            pid_votes[bg_pid].append(best_match(_pixels(images[k - first]["bytes"]), pids, array) if len(pids) else (-1, 0.0, 0.0))
    mapping: dict[int, int] = {}
    unmapped: dict[int, str] = {}
    for bg_pid in sorted(by_pid):
        confident = [pid for pid, score, other in pid_votes.get(bg_pid, []) if score >= min_score and score - other >= min_margin]
        counts = Counter(confident)
        if not counts:
            unmapped[bg_pid] = "no confident vote"
        elif len(counts) > 1:
            unmapped[bg_pid] = f"conflicting votes {dict(counts)}"
        elif counts.most_common(1)[0][1] < min_agreeing:
            unmapped[bg_pid] = f"only {counts.most_common(1)[0][1]} agreeing vote(s)"
        else:
            mapping[bg_pid] = counts.most_common(1)[0][0]
    claimed = Counter(mapping.values())
    for bg_pid, market_pid in list(mapping.items()):
        if claimed[market_pid] > 1:
            unmapped[bg_pid] = f"Market id {market_pid} claimed by {claimed[market_pid]} bg-mod ids"
            del mapping[bg_pid]
    outside = sorted(set(mapping.values()) - market_pids)
    if outside:
        raise MappingError(f"mapped ids outside the Market-1501 training ids: {outside[:10]}")
    logger.info("identities mapped %d, left out %d", len(mapping), len(unmapped))

    # Guard 3b: Market's test people (bg-mod query / gallery) must not appear among the Market training crops.
    probe_results = []
    test_rows = [(path, gi) for path in test_files for gi in range(pq.ParquetFile(path).metadata.num_row_groups)]
    picks = sorted(test_rows, key=lambda t: stable_split(f"probe:{t[0].name}:{t[1]}", (0.5, 0.5), seed))[:probe]
    for path, gi in picks:
        table = pq.ParquetFile(path).read_row_group(gi, columns=["image", "camid"]).slice(0, 1).to_pylist()[0]
        pids, array = market.get(int(table["camid"]) + 1, (np.array([]), np.empty((0,))))
        pid, score, other = best_match(_pixels(table["image"]["bytes"]), pids, array) if len(pids) else (-1, 0.0, 0.0)
        probe_results.append({"file": path.name, "row_group": gi, "score": round(score, 4), "margin": round(score - other, 4), "confident": score >= min_score and score - other >= min_margin})
    probe_hits = sum(r["confident"] for r in probe_results)
    logger.info("left-out reasons: %s", dict(Counter(" ".join(r.split(" ")[:2]) for r in unmapped.values())))
    if probe_hits and probe_policy == "fail":
        out.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps({"params": params, "complete": False, "mapped_identities": len(mapping), "unmapped": {str(k): v for k, v in sorted(unmapped.items())}, "test_probe": probe_results}, indent=2), encoding="utf-8")
        raise MappingError(f"{probe_hits} of {len(probe_results)} bg-mod query/gallery probes match a Market training crop: test people in the training copy")
    train_probe = [max((s for _, s, _ in v), default=0.0) for v in pid_votes.values()]

    # Pass 3: write the sample of mapped identities.
    folder = out / "bounding_box_train"
    folder.mkdir(parents=True, exist_ok=True)
    written, skipped_unmapped = 0, 0
    for fi, path, gi, first in _row_groups(train_files):
        wanted = [k for k in range(first, first + pq.ParquetFile(path).metadata.row_group(gi).num_rows) if (fi, k) in sample]
        if not wanted:
            continue
        images = pq.ParquetFile(path).read_row_group(gi, columns=["image"])["image"].to_pylist()
        for k in wanted:
            bg_pid, cam = rows[(fi, k)]
            if bg_pid not in mapping:
                skipped_unmapped += 1
                continue
            data = images[k - first]["bytes"]
            suffix = ".png" if data[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
            target = folder / f"{mapping[bg_pid]:04d}_c{cam + 1}_bgmod_{fi}{k:06d}{suffix}"
            if not target.is_file():
                tmp = target.with_suffix(target.suffix + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(target)
            written += 1
    report = {
        "params": params,
        "complete": True,
        "finished_at": utc_now(),
        "rows": len(rows),
        "identities": len(by_pid),
        "sampled_rows": len(sample),
        "written_images": written,
        "skipped_unmapped_rows": skipped_unmapped,
        "mapped_identities": len(mapping),
        "unmapped_identities": len(unmapped),
        "unmapped_reasons": dict(Counter(r.split(" ")[0] + " " + r.split(" ")[1] for r in unmapped.values())),
        "vote_score_median_best": round(float(np.median(train_probe)), 4) if train_probe else None,
        "test_probe": {"probed": len(probe_results), "confident_matches": probe_hits, "max_score": max((r["score"] for r in probe_results), default=0.0)},
        "market_copy_contains_test_people": bool(probe_hits),  # then never benchmark on Market-1501 test with this copy
        "guards": [
            "train split only (query / bounding_box_test only probed)",
            "file names carry Market-1501 pid and camera (shared namespace)",
            "mapped ids subset of Market-1501 training ids; Market test probes have no match",
            "config: synthetic: true (never validation / test), holdout: false, subset_of: market1501",
        ],
        "mapping": {str(k): v for k, v in sorted(mapping.items())},
        "unmapped": {str(k): v for k, v in sorted(unmapped.items())},
    }
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--parquet-dir", type=Path, required=True)
    parser.add_argument("--market-train", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fraction", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--votes", type=int, default=5)
    parser.add_argument("--probe-policy", choices=("fail", "report"), default="fail", help="report: record (do not refuse) Market test people found in the Market training copy; only valid when Market-1501 test is never a benchmark")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    report = convert(args.parquet_dir, args.market_train, args.out, fraction=args.fraction, seed=args.seed, votes=args.votes, probe_policy=args.probe_policy)
    print(json.dumps({k: v for k, v in report.items() if k not in ("mapping", "unmapped")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
