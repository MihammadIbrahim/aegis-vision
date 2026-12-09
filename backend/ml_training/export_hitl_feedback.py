"""Offline export of human-in-the-loop feedback for manual retraining (decision D-032).

    python export_hitl_feedback.py cv      --storage-root /mnt/cctv_storage --output exports/cv_2026-12 \\
                                           [--alert-type WEAPON] [--classes labels.txt] [--since 2026-11-01]
    python export_hitl_feedback.py reid    --storage-root /mnt/cctv_storage --output exports/reid_2026-12 [--since …]
    python export_hitl_feedback.py chatbot --output exports/chat_2026-12.jsonl [--names names.txt] [--only-rated]

The database URL is read from ``HITL_DATABASE_URL``, or from ``--database-url``. The URL is never printed. The
export opens the database read-only and changes nothing.

* **cv**: alerts closed with a verdict whose snapshot is still on disk. These are snapshots kept 30 days for model
  review, or within their 24 hours.

  - ``CONFIRMED_THREAT`` → a true positive. The image comes with a YOLO ``.txt`` label built from the stored box and
    the detector's raw label.
  - ``FALSE_ALARM`` → a hard negative. The image comes with an empty ``.txt``.

  Missing or expired images are skipped and counted. The output is ``images/``, ``labels/``, ``data.yaml``,
  ``manifest.jsonl`` (one line per image, with ``model_version`` and the image's SHA-256) and
  ``export_manifest.json`` (the totals, every skip reason and the model versions seen).

* **reid**: reviewed Person Search results. ``VERIFIED_MATCH`` gives label 1 and ``NOT_A_MATCH`` gives label 0.
  The output is ``pairs.jsonl``, with the reference and candidate crops copied into ``crops/``, the similarity,
  band and ``model_version``.

* **chatbot**: assistant answers with the question before them, the user's thumbs (``user_feedback``), the tool
  calls, ``insufficient_evidence``, the provider and the model. Every text is scrubbed with ``chatbot/pii.py``, using
  the names of the campus users and personnel plus ``--names``. Internal IDs are dropped. The records keep the
  ``{"question", "answer", ...}`` shape of ``chatbot/dataset_builder.py export-logs``.

Policy (D-032): retraining is manual and offline only. An Admin runs this export, reviews the output, trains on the
GPU box and evaluates against the frozen test splits. An ONNX file reaches the runtime only through its SHA-256
manifest. Nothing here trains, uploads or updates a model, and no background job ever does.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # run from anywhere: `chatbot` is a sibling package

from chatbot.pii import scrub, scrub_record  # noqa: E402

POLICY = (
    "D-032: offline, admin-run export for manual retraining only; no online learning or automatic retraining. "
    "Models reach the runtime only through an evaluated ONNX export with a SHA-256 manifest."
)
_DROP_KEYS = {"id", "session_id", "user_id", "organization_id", "campus_id", "message_id", "alert_id"}


# --- Shared helpers --------------------------------------------------------------------------------------------------


@dataclass
class Report:
    exported: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    model_versions: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {
            "exported": dict(self.exported),
            "skipped": dict(self.skipped),
            "model_versions": dict(self.model_versions),
        }


def _tier_file(
    storage_root: Path, tier: str, organization_id: Any, campus_id: Any, relative: str | None
) -> Path | None:
    """The file inside the campus's folder of a storage tier, or None when the path would leave it."""
    if not relative:
        return None
    base = (storage_root / tier / str(organization_id) / str(campus_id)).resolve()
    path = (base / relative).resolve()
    if path != base and base not in path.parents:
        return None
    return path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _write_summary(output: Path, kind: str, report: Report, extra: Mapping[str, Any]) -> None:
    summary = {
        "kind": kind,
        "decision": "D-032",
        "created_at": datetime.now(UTC).isoformat(),
        "policy": POLICY,
        **report.as_dict(),
        **extra,
    }
    (output / "export_manifest.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")


# --- CV: true positives and hard negatives ---------------------------------------------------------------------------


def yolo_line(class_id: int, bbox: Mapping[str, Any]) -> str | None:
    """``class cx cy w h`` normalised to the frame, or None for a box that is missing, empty or malformed."""
    try:
        width, height = float(bbox["frame_width"]), float(bbox["frame_height"])
        x1, y1, x2, y2 = (float(bbox[k]) for k in ("x1", "y1", "x2", "y2"))
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    x1, x2 = sorted((min(max(x1, 0.0), width), min(max(x2, 0.0), width)))
    y1, y2 = sorted((min(max(y1, 0.0), height), min(max(y2, 0.0), height)))
    if x2 - x1 < 1 or y2 - y1 < 1:
        return None
    cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
    w, h = (x2 - x1) / width, (y2 - y1) / height
    return f"{class_id} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}"


def export_cv(
    rows: Iterable[Mapping[str, Any]], storage_root: Path, output: Path, classes: list[str] | None = None
) -> Report:
    """``rows``: alerts with ``id, organization_id, campus_id, alert_type, verdict, model_version, detection_bbox,
    detection_raw_label, snapshot_ref, snapshot_expired, detected_at``. With ``classes`` (the model's label order)
    a positive whose raw label is not listed is skipped; without it the classes are the sorted labels seen."""
    rows = list(rows)
    if classes is None:
        classes = sorted({str(r["detection_raw_label"]) for r in rows
                          if r.get("verdict") == "CONFIRMED_THREAT" and r.get("detection_raw_label")})  # fmt: skip
    images, labels = output / "images", output / "labels"
    images.mkdir(parents=True, exist_ok=True)
    labels.mkdir(parents=True, exist_ok=True)
    report = Report()
    with (output / "manifest.jsonl").open("w", encoding="utf-8") as manifest:
        for row in rows:
            verdict = row.get("verdict")
            if verdict not in ("CONFIRMED_THREAT", "FALSE_ALARM"):
                report.skipped["no_training_verdict"] += 1
                continue
            if row.get("snapshot_expired"):
                report.skipped["snapshot_expired"] += 1
                continue
            source = _tier_file(storage_root, "live", row["organization_id"], row["campus_id"], row.get("snapshot_ref"))
            if source is None:
                report.skipped["no_snapshot"] += 1
                continue
            if not source.is_file():
                report.skipped["snapshot_missing"] += 1
                continue
            line = ""
            if verdict == "CONFIRMED_THREAT":
                bbox = _json(row.get("detection_bbox"))
                label = row.get("detection_raw_label")
                if not bbox or not label:
                    report.skipped["no_box_or_label"] += 1
                    continue
                if label not in classes:
                    report.skipped["label_not_in_classes"] += 1
                    continue
                built = yolo_line(classes.index(label), bbox)
                if built is None:
                    report.skipped["invalid_box"] += 1
                    continue
                line = built + "\n"
            stem = str(row["id"])
            target = images / f"{stem}{source.suffix.lower() or '.jpg'}"
            shutil.copyfile(source, target)
            (labels / f"{stem}.txt").write_text(line, encoding="utf-8")
            kind = "true_positive" if verdict == "CONFIRMED_THREAT" else "hard_negative"
            version = row.get("model_version") or "unknown"
            report.exported[kind] += 1
            report.model_versions[version] += 1
            manifest.write(json.dumps({
                "image": f"images/{target.name}", "label": f"labels/{stem}.txt", "kind": kind, "verdict": verdict,
                "alert_type": row.get("alert_type"), "raw_label": row.get("detection_raw_label"),
                "model_version": row.get("model_version"), "detected_at": _iso(row.get("detected_at")),
                "sha256": _sha256(target),
            }, sort_keys=True) + "\n")  # fmt: skip
    (output / "data.yaml").write_text(
        "# D-032 HITL export: review before merging into a training set (images/ + labels/, YOLO format)\n"
        f"path: {output.resolve()}\ntrain: images\nval: images\nnc: {len(classes)}\n"
        f"names: {json.dumps(classes)}\n",
        encoding="utf-8",
    )
    _write_summary(output, "cv", report, {"classes": classes})
    return report


# --- Re-ID: verified pairs --------------------------------------------------------------------------------------------


def export_reid(rows: Iterable[Mapping[str, Any]], storage_root: Path, output: Path) -> Report:
    """``rows``: reviewed Person Search results with ``id, search_id, organization_id, campus_id, review, similarity,
    band, crop_path, reference_path, camera_id, observed_at, model_version``. Crops live in the evidence tier."""
    crops = output / "crops"
    crops.mkdir(parents=True, exist_ok=True)
    report = Report()

    def copy(relative: str | None, org: Any, campus: Any) -> str | None:
        source = _tier_file(storage_root, "evidence", org, campus, relative)
        if source is None or not source.is_file():
            return None
        digest = _sha256(source)
        target = crops / f"{digest}{source.suffix.lower() or '.jpg'}"
        if not target.exists():
            shutil.copyfile(source, target)
        return f"crops/{target.name}"

    with (output / "pairs.jsonl").open("w", encoding="utf-8") as pairs:
        for row in rows:
            review = row.get("review")
            if review not in ("VERIFIED_MATCH", "NOT_A_MATCH"):
                report.skipped["not_reviewed"] += 1
                continue
            candidate = copy(row.get("crop_path"), row["organization_id"], row["campus_id"])
            if candidate is None:
                report.skipped["candidate_crop_missing"] += 1
                continue
            reference = copy(row.get("reference_path"), row["organization_id"], row["campus_id"])
            version = row.get("model_version") or "unknown"
            similarity = row.get("similarity")
            pairs.write(json.dumps({
                "search": hashlib.sha256(str(row["search_id"]).encode()).hexdigest()[:16],
                "label": 1 if review == "VERIFIED_MATCH" else 0, "review": review,
                "reference_crop": reference, "candidate_crop": candidate,
                "similarity": None if similarity is None else float(similarity), "band": row.get("band"),
                "model_version": row.get("model_version"), "observed_at": _iso(row.get("observed_at")),
            }, sort_keys=True) + "\n")  # fmt: skip
            report.exported["match" if review == "VERIFIED_MATCH" else "non_match"] += 1
            report.model_versions[version] += 1
    _write_summary(output, "reid", report, {})
    return report


# --- Chatbot: rated answers -------------------------------------------------------------------------------------------


def _scrub_value(value: Any, names: list[str]) -> Any:
    if isinstance(value, str):
        return scrub(value, names)
    if isinstance(value, list):
        return [_scrub_value(v, names) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v, names) for k, v in value.items() if k not in _DROP_KEYS and not k.endswith("_id")}
    return value


def chatbot_records(
    rows: Iterable[Mapping[str, Any]], names: Iterable[str] = (), *, only_rated: bool = False
) -> list[dict[str, Any]]:
    """Scrubbed ``{"question", "answer", "user_feedback", ...}`` records (the ``export-logs`` shape).

    ``rows``: assistant messages with ``question`` (the user's message before it), ``content``, ``user_feedback``,
    ``tool_calls``, ``insufficient_evidence``, ``provider``, ``model_name``, ``created_at``."""
    names = list(names)
    records: list[dict[str, Any]] = []
    for row in rows:
        if only_rated and row.get("user_feedback") is None:
            continue
        if not row.get("question"):
            continue
        tool_calls = _json(row.get("tool_calls")) or []
        record = {
            "question": row["question"],
            "answer": row.get("content") or "",
            "user_feedback": row.get("user_feedback"),
            "tool_calls": _scrub_value(tool_calls, names),
            "insufficient_evidence": bool(row.get("insufficient_evidence")),
            "provider": row.get("provider"),
            "model_name": row.get("model_name"),
            "created_at": _iso(row.get("created_at")),
        }
        records.append(scrub_record(record, names))
    return records


def export_chatbot(rows: Iterable[Mapping[str, Any]], output: Path, names: Iterable[str] = (), *,
                   only_rated: bool = False) -> Report:  # fmt: skip
    records = chatbot_records(rows, names, only_rated=only_rated)
    output.parent.mkdir(parents=True, exist_ok=True)
    report = Report()
    with output.open("w", encoding="utf-8") as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            report.exported[f"feedback_{(record['user_feedback'] or 'none').lower()}"] += 1
            report.model_versions[f"{record['provider']}:{record['model_name']}"] += 1
    summary = output.with_name(output.stem + ".export_manifest.json")
    summary.write_text(
        json.dumps({"kind": "chatbot", "decision": "D-032", "created_at": datetime.now(UTC).isoformat(),
                    "policy": POLICY, **report.as_dict()}, indent=2, sort_keys=True),
        encoding="utf-8",
    )  # fmt: skip
    return report


# --- Database (read-only) ---------------------------------------------------------------------------------------------

_CV_SQL = """SELECT a.id, a.organization_id, a.campus_id, a.alert_type, a.verdict, a.model_version, a.detection_bbox,
       a.detection_raw_label, a.snapshot_ref, a.snapshot_expired, a.detected_at
  FROM alerts a
 WHERE a.verdict IN ('CONFIRMED_THREAT', 'FALSE_ALARM')
   AND (%(since)s::timestamptz IS NULL OR a.detected_at >= %(since)s::timestamptz)
   AND (%(type)s::text IS NULL OR a.alert_type = %(type)s::text)
 ORDER BY a.detected_at, a.id"""
_REID_SQL = """SELECT c.id, c.search_id, c.organization_id, c.campus_id, c.review, c.similarity, c.band, c.crop_path,
       c.camera_id, c.observed_at, s.reference_path, s.model_version
  FROM person_search_candidates c JOIN person_searches s ON s.id = c.search_id
 WHERE c.review IN ('VERIFIED_MATCH', 'NOT_A_MATCH')
   AND (%(since)s::timestamptz IS NULL OR c.reviewed_at >= %(since)s::timestamptz)
 ORDER BY c.reviewed_at, c.id"""
_CHAT_SQL = """SELECT m.id, m.content, m.user_feedback, m.tool_calls, m.insufficient_evidence, m.provider, m.model_name,
       m.created_at,
       (SELECT u.content FROM ai_chat_messages u
         WHERE u.session_id = m.session_id AND u.role = 'USER' AND (u.created_at, u.id) < (m.created_at, m.id)
         ORDER BY u.created_at DESC, u.id DESC LIMIT 1) AS question
  FROM ai_chat_messages m
 WHERE m.role = 'ASSISTANT'
   AND (%(since)s::timestamptz IS NULL OR m.created_at >= %(since)s::timestamptz)
 ORDER BY m.created_at, m.id"""
_NAMES_SQL = """SELECT full_name FROM users WHERE full_name IS NOT NULL
 UNION SELECT full_name FROM personnel WHERE full_name IS NOT NULL"""


def _query(database_url: str, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    import psycopg  # only the database path needs it
    from psycopg.rows import dict_row

    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        conn.read_only = True
        return list(conn.execute(sql, dict(params)).fetchall())  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline export of D-032 feedback for manual retraining")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("cv", "reid", "chatbot"):
        p = sub.add_parser(name)
        p.add_argument("--database-url", help="default: $HITL_DATABASE_URL (never printed)")
        p.add_argument("--output", required=True, type=Path)
        p.add_argument("--since", type=datetime.fromisoformat, help="only feedback from this date (ISO 8601)")
        if name in ("cv", "reid"):
            p.add_argument("--storage-root", required=True, type=Path, help="CCTV_STORAGE_ROOT")
        if name == "cv":
            p.add_argument("--alert-type", choices=["WEAPON", "FIGHT_VIOLENCE", "RESTRICTED_AREA"])
            p.add_argument("--classes", type=Path, help="text file: the model's labels in class-ID order")
        if name == "chatbot":
            p.add_argument("--names", type=Path, help="extra names to scrub, one per line")
            p.add_argument("--only-rated", action="store_true", help="only answers with thumbs up / down")
            p.add_argument(
                "--no-db-names", action="store_true", help="do not scrub the campus users' and personnel names"
            )
    args = parser.parse_args(argv)
    url = args.database_url or os.environ.get("HITL_DATABASE_URL", "")
    if not url:
        print("Set HITL_DATABASE_URL (or --database-url).", file=sys.stderr)
        return 2
    params = {"since": args.since, "type": getattr(args, "alert_type", None)}
    if args.command == "cv":
        classes = None
        if args.classes:
            classes = [c.strip() for c in args.classes.read_text(encoding="utf-8").splitlines() if c.strip()]
        report = export_cv(_query(url, _CV_SQL, params), args.storage_root, args.output, classes)
    elif args.command == "reid":
        report = export_reid(_query(url, _REID_SQL, params), args.storage_root, args.output)
    else:
        names = args.names.read_text(encoding="utf-8").splitlines() if args.names else []
        if not args.no_db_names:
            names += [r["full_name"] for r in _query(url, _NAMES_SQL, {})]
        report = export_chatbot(_query(url, _CHAT_SQL, params), args.output, names, only_rated=args.only_rated)
    print(json.dumps(report.as_dict(), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
