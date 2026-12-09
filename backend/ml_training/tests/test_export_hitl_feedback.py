"""Decision D-032: the offline HITL export (CV true positives / hard negatives, Re-ID pairs, scrubbed chatbot logs)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import export_hitl_feedback as hitl
from chatbot import dataset_builder

ORG, CAMPUS = uuid4(), uuid4()
BOX = {"x1": 100, "y1": 50, "x2": 300, "y2": 250, "frame_width": 640, "frame_height": 480}


def snapshot(root: Path, name: str, data: bytes = b"\xff\xd8jpeg\xff\xd9") -> str:
    ref = f"cam/snapshots/{name}.jpg"
    path = root / "live" / str(ORG) / str(CAMPUS) / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data + name.encode())
    return ref


def alert(verdict: str | None, ref: str | None, **extra: object) -> dict[str, object]:
    return {
        "id": uuid4(), "organization_id": ORG, "campus_id": CAMPUS, "alert_type": "WEAPON", "verdict": verdict,
        "model_version": "weapon_yolo11-1.2.0", "detection_bbox": BOX, "detection_raw_label": "knife",
        "snapshot_ref": ref, "snapshot_expired": False, "detected_at": datetime(2026, 12, 1, 10, tzinfo=UTC), **extra,
    }  # fmt: skip


def test_yolo_lines_are_normalised_and_clamped() -> None:
    assert hitl.yolo_line(2, BOX) == "2 0.312500 0.312500 0.312500 0.416667"
    clamped = hitl.yolo_line(0, {**BOX, "x1": -20, "x2": 700})
    assert clamped == "0 0.500000 0.312500 1.000000 0.416667"
    assert hitl.yolo_line(0, {**BOX, "x2": 100}) is None  # empty
    assert hitl.yolo_line(0, {"x1": 1}) is None  # malformed
    assert hitl.yolo_line(0, {**BOX, "frame_width": 0}) is None


def test_cv_export_writes_true_positives_hard_negatives_and_skips_what_is_unusable(tmp_path: Path) -> None:
    storage, out = tmp_path / "storage", tmp_path / "out"
    positive = alert("CONFIRMED_THREAT", snapshot(storage, "p"))
    negative = alert("FALSE_ALARM", snapshot(storage, "n"), model_version=None)
    rows = [
        positive,
        negative,
        alert("CONFIRMED_THREAT", snapshot(storage, "gun"), detection_raw_label="gun"),
        alert("CONFIRMED_THREAT", snapshot(storage, "e"), snapshot_expired=True),
        alert("FALSE_ALARM", "cam/snapshots/gone.jpg"),
        alert("FALSE_ALARM", None),
        alert("CONFIRMED_THREAT", snapshot(storage, "nobox"), detection_bbox=None),
        alert("CONFIRMED_THREAT", snapshot(storage, "badbox"), detection_bbox=json.dumps({**BOX, "y2": 50})),
        alert("DUPLICATE", snapshot(storage, "d")),
        alert("FALSE_ALARM", "../../../../etc/passwd"),
    ]
    report = hitl.export_cv(rows, storage, out, classes=["gun", "knife"])
    assert report.exported == {"true_positive": 2, "hard_negative": 1}
    assert report.skipped == {
        "snapshot_expired": 1, "snapshot_missing": 1, "no_snapshot": 2, "no_box_or_label": 1, "invalid_box": 1,
        "no_training_verdict": 1,
    }  # fmt: skip
    assert report.model_versions == {"weapon_yolo11-1.2.0": 2, "unknown": 1}
    assert (out / "labels" / f"{positive['id']}.txt").read_text() == "1 0.312500 0.312500 0.312500 0.416667\n"
    assert (out / "labels" / f"{negative['id']}.txt").read_text() == ""  # hard negative: no object
    image = out / "images" / f"{positive['id']}.jpg"
    source = storage / "live" / str(ORG) / str(CAMPUS) / str(positive["snapshot_ref"])
    assert image.read_bytes() == source.read_bytes()
    lines = [json.loads(line) for line in (out / "manifest.jsonl").read_text().splitlines()]
    assert {line["kind"] for line in lines} == {"true_positive", "hard_negative"} and len(lines) == 3
    first = next(line for line in lines if line["image"] == f"images/{positive['id']}.jpg")
    assert first["model_version"] == "weapon_yolo11-1.2.0" and len(first["sha256"]) == 64
    assert first["detected_at"] == "2026-12-01T10:00:00+00:00" and first["raw_label"] == "knife"
    summary = json.loads((out / "export_manifest.json").read_text())
    assert summary["decision"] == "D-032" and summary["classes"] == ["gun", "knife"]
    assert "no online" in summary["policy"]
    assert "names: [\"gun\", \"knife\"]" in (out / "data.yaml").read_text()
    # The source snapshots are copied, never moved.
    assert (storage / "live" / str(ORG) / str(CAMPUS) / str(positive["snapshot_ref"])).is_file()


def test_cv_classes_default_to_the_labels_seen_and_unknown_labels_are_skipped(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    rows = [alert("CONFIRMED_THREAT", snapshot(storage, "a")),
            alert("CONFIRMED_THREAT", snapshot(storage, "b"), detection_raw_label="pistol")]  # fmt: skip
    seen = hitl.export_cv(rows, storage, tmp_path / "seen")
    assert seen.exported == {"true_positive": 2}
    assert json.loads((tmp_path / "seen" / "export_manifest.json").read_text())["classes"] == ["knife", "pistol"]
    strict = hitl.export_cv(rows, storage, tmp_path / "strict", classes=["knife"])
    assert strict.exported == {"true_positive": 1} and strict.skipped == {"label_not_in_classes": 1}


def test_reid_pairs_keep_verified_reviews_with_their_crops(tmp_path: Path) -> None:
    storage, out = tmp_path / "storage", tmp_path / "reid"
    evidence = storage / "evidence" / str(ORG) / str(CAMPUS)
    for name in ("ref.jpg", "c1.jpg", "c2.jpg"):
        (evidence / "person_search").mkdir(parents=True, exist_ok=True)
        (evidence / "person_search" / name).write_bytes(name.encode())
    search = uuid4()

    def row(review: str, crop: str | None, similarity: float = 0.81) -> dict[str, object]:
        return {
            "id": uuid4(), "search_id": search, "organization_id": ORG, "campus_id": CAMPUS, "review": review,
            "similarity": similarity, "band": "HIGH", "crop_path": crop, "reference_path": "person_search/ref.jpg",
            "camera_id": uuid4(), "observed_at": datetime(2026, 12, 2, tzinfo=UTC),
            "model_version": "resnet50_ibn-1.0.0",
        }  # fmt: skip

    report = hitl.export_reid(
        [row("VERIFIED_MATCH", "person_search/c1.jpg"), row("NOT_A_MATCH", "person_search/c2.jpg", 0.42),
         row("PENDING", "person_search/c1.jpg"), row("VERIFIED_MATCH", "person_search/missing.jpg"),
         row("NOT_A_MATCH", "../../x.jpg")],
        storage, out,
    )  # fmt: skip
    assert report.exported == {"match": 1, "non_match": 1}
    assert report.skipped == {"not_reviewed": 1, "candidate_crop_missing": 2}
    pairs = [json.loads(line) for line in (out / "pairs.jsonl").read_text().splitlines()]
    assert [p["label"] for p in pairs] == [1, 0] and pairs[1]["similarity"] == pytest.approx(0.42)
    assert all(p["model_version"] == "resnet50_ibn-1.0.0" and p["reference_crop"] for p in pairs)
    assert pairs[0]["search"] == pairs[1]["search"] and str(search) not in json.dumps(pairs)  # no internal IDs
    assert len(list((out / "crops").iterdir())) == 3  # ref, c1, c2 (deduplicated by content)


def test_chatbot_records_are_scrubbed_and_compatible_with_export_logs(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = [
        {
            "id": uuid4(), "question": "Did Ali Raza respond to INC-000012? Mail ali.raza@example.com",
            "content": "Ali Raza acknowledged INC-000012 at 22:10. Call 0300-1234567.", "user_feedback": "UP",
            "tool_calls": [{"tool": "case_timeline", "arguments": {"incident_id": str(uuid4()), "person": "Ali Raza"},
                            "rows": 3, "outcome": "OK"}],
            "insufficient_evidence": False, "provider": "ollama", "model_name": "qwen2.5:7b-instruct",
            "created_at": datetime(2026, 12, 3, tzinfo=UTC),
        },
        {"id": uuid4(), "question": "How many alerts?", "content": "4.", "user_feedback": None, "tool_calls": "[]",
         "insufficient_evidence": True, "provider": "rule_based", "model_name": None, "created_at": None},
        {"id": uuid4(), "question": None, "content": "orphan", "user_feedback": "DOWN", "tool_calls": []},
    ]  # fmt: skip
    records = hitl.chatbot_records(rows, ["Ali Raza"])
    assert len(records) == 2
    first = records[0]
    assert "Ali Raza" not in json.dumps(first) and "[person]" in first["question"]
    assert "ali.raza@example.com" not in first["question"] and "0300-1234567" not in first["answer"]
    assert "INC-000012" in first["answer"]  # case references stay
    assert first["user_feedback"] == "UP" and first["provider"] == "ollama" and first["insufficient_evidence"] is False
    assert first["tool_calls"][0]["tool"] == "case_timeline"
    assert "incident_id" not in first["tool_calls"][0]["arguments"]
    assert "id" not in first and records[1]["tool_calls"] == []
    assert hitl.chatbot_records(rows, ["Ali Raza"], only_rated=True) == [first]

    out = tmp_path / "chat.jsonl"
    report = hitl.export_chatbot(rows, out, ["Ali Raza"])
    assert report.exported == {"feedback_up": 1, "feedback_none": 1}
    assert json.loads(out.with_name("chat.export_manifest.json").read_text())["decision"] == "D-032"
    again = tmp_path / "again.jsonl"
    assert dataset_builder.export_logs(out, again, ["Ali Raza"]) == 2  # the export-logs reader takes the same file
    assert [json.loads(line)["question"] for line in again.read_text().splitlines()] == [
        r["question"] for r in records
    ]


def test_the_cli_needs_a_database_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys) -> None:
    monkeypatch.delenv("HITL_DATABASE_URL", raising=False)
    assert hitl.main(["chatbot", "--output", str(tmp_path / "x.jsonl")]) == 2
    assert "HITL_DATABASE_URL" in capsys.readouterr().err
