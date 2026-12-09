"""Decision D-032: the alert's detector snapshot and the detection metadata sent with it."""

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import cv2
import numpy as np

from src.config import PipelineSettings
from src.detection_publisher import DetectionPayload, SinkResult, SinkUnavailableError
from src.detectors.synthetic_detector import ScriptEntry, SyntheticScriptedDetector
from src.evidence_snapshots import SnapshotCapturer
from src.main import model_versions
from src.pipeline import Pipeline
from src.rules import EventRules
from src.schemas import AlertType, BoundingBox, DetectionEvent, Frame, ModelInfo
from src.tracking.single_tracker import IouTracker
from src.video_source import VideoFileSource
from tests.conftest import START, box

ORG, CAMPUS = uuid4(), uuid4()


def textured(height: int, width: int) -> np.ndarray:
    rng = np.random.default_rng(7)
    base = cv2.GaussianBlur(rng.integers(0, 255, (height, width, 3), dtype=np.uint8), (9, 9), 0)
    return np.ascontiguousarray(base)


def a_frame(camera: UUID, image: np.ndarray, index: int = 3) -> Frame:
    return Frame(camera, "file:test", index, START + timedelta(seconds=index), image)


def an_event(camera: UUID, detection_id: str = "weapon-1.0-abc", b: BoundingBox | None = None) -> DetectionEvent:
    return DetectionEvent(
        detection_id=detection_id, camera_id=camera, alert_type=AlertType.WEAPON, confidence=0.9,
        detected_at=START, label="knife", frame_index=3, box=b or BoundingBox(100, 50, 300, 400),
        raw_label="knife", frame_width=1920, frame_height=1080, model_version="weapon_yolo11-1.2.0",
    )  # fmt: skip


def capturer(root: Path, **kwargs: object) -> SnapshotCapturer:
    return SnapshotCapturer(root, lambda: (ORG, CAMPUS), **kwargs)  # type: ignore[arg-type]


def test_a_compact_jpeg_is_written_where_core_api_reads_it(tmp_path: Path, camera_id: UUID) -> None:
    snaps = capturer(tmp_path)
    event = snaps.capture(a_frame(camera_id, textured(1080, 1920)), an_event(camera_id))
    assert event.snapshot_ref == f"{camera_id}/snapshots/weapon-1.0-abc.jpg"
    path = tmp_path / "live" / str(ORG) / str(CAMPUS) / event.snapshot_ref
    data = path.read_bytes()
    assert data[:2] == b"\xff\xd8" and 10_000 < len(data) < 400_000
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    # Scaled to 1280 on the longest side; the box and frame size follow, so they match the stored image.
    assert image.shape[:2] == (720, 1280) and (event.frame_width, event.frame_height) == (1280, 720)
    assert event.box is not None and round(event.box.x2, 2) == 200.0 and round(event.box.y2, 2) == round(400 * 2 / 3, 2)
    assert not list(path.parent.glob("*.part")) and snaps.saved == 1


def test_only_an_alert_keeps_its_snapshot_and_a_resend_never_touches_the_original(
    tmp_path: Path, camera_id: UUID
) -> None:
    snaps = capturer(tmp_path)
    image = textured(120, 160)
    created = snaps.capture(a_frame(camera_id, image), an_event(camera_id, "a"))
    snaps.keep(created)
    path = tmp_path / "live" / str(ORG) / str(CAMPUS) / str(created.snapshot_ref)
    original = path.read_bytes()
    # The same detection again (DUPLICATE): the file is not rewritten, and discarding it is refused.
    again = snaps.capture(a_frame(camera_id, textured(120, 160) // 2), an_event(camera_id, "a"))
    snaps.discard(again)
    assert path.read_bytes() == original and again.snapshot_ref == created.snapshot_ref
    # A merged / refused event: its new file goes.
    merged = snaps.capture(a_frame(camera_id, image), an_event(camera_id, "b/../x"))
    assert merged.snapshot_ref == f"{camera_id}/snapshots/b_.._x.jpg"
    merged_path = tmp_path / "live" / str(ORG) / str(CAMPUS) / str(merged.snapshot_ref)
    assert merged_path.is_file()
    snaps.discard(merged)
    assert not merged_path.exists() and snaps.discarded == 1


def test_no_location_or_a_write_failure_never_blocks_the_alert(tmp_path: Path, camera_id: UUID) -> None:
    unknown = SnapshotCapturer(tmp_path, lambda: None)
    event = an_event(camera_id)
    assert unknown.capture(a_frame(camera_id, textured(48, 64)), event) == event
    blocked = tmp_path / "blocked"
    blocked.write_text("not a folder")
    failing = SnapshotCapturer(blocked, lambda: (ORG, CAMPUS))
    assert failing.capture(a_frame(camera_id, textured(48, 64)), event).snapshot_ref is None
    assert failing.failed == 1


def test_the_payload_carries_the_metadata_and_clamps_the_box(camera_id: UUID) -> None:
    event = replace(an_event(camera_id, b=BoundingBox(-5, 10, 2000, 1200)), snapshot_ref="c/snapshots/x.jpg")
    body = DetectionPayload.of(event).model_dump(mode="json", exclude_none=True)
    assert body["snapshot_ref"] == "c/snapshots/x.jpg" and body["model_version"] == "weapon_yolo11-1.2.0"
    assert body["raw_label"] == "knife"
    assert body["bbox"] == {
        "x1": 0.0, "y1": 10.0, "x2": 1920.0, "y2": 1080.0, "frame_width": 1920, "frame_height": 1080
    }  # fmt: skip
    plain = DetectionEvent("d", camera_id, AlertType.WEAPON, 0.5, START, "weapon", 1)
    assert set(DetectionPayload.of(plain).model_dump(exclude_none=True)) == {
        "camera_id", "detection_type", "confidence", "detected_at", "detection_id"
    }  # fmt: skip


def test_model_versions_come_from_the_loaded_models() -> None:
    class Part:
        def __init__(self, name: str, version: str, labels: tuple[str, ...]) -> None:
            self.info = ModelInfo(name, version, labels)

    class Composite:
        detectors = [Part("yolo11-person", "1.0.0", ("person",)), Part("weapon_yolo11", "1.2.0", ("knife", "gun"))]

    found = model_versions(Composite())  # type: ignore[arg-type]
    assert found == {
        "person": "yolo11-person-1.0.0", "restricted_area": "yolo11-person-1.0.0",
        "knife": "weapon_yolo11-1.2.0", "gun": "weapon_yolo11-1.2.0",
    }  # fmt: skip


class OutcomeSink:
    def __init__(self, outcomes: list[str | Exception]) -> None:
        self.outcomes = outcomes
        self.bodies: list[dict[str, object]] = []

    def send(self, event: DetectionEvent) -> SinkResult:
        self.bodies.append(json.loads(DetectionPayload.of(event).model_dump_json(exclude_none=True)))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SinkResult(event.detection_id, uuid4(), outcome, 1)  # type: ignore[arg-type]

    def close(self) -> None:
        return None


def test_the_pipeline_keeps_a_snapshot_only_for_a_created_alert(video, camera_id: UUID, tmp_path: Path) -> None:
    path = video(frames=125, fps=25.0, size=(320, 240))
    config = PipelineSettings(_env_file=None, detection_ingest_token="x", cooldown_seconds=1.0)
    detector = SyntheticScriptedDetector([ScriptEntry(0, 124, "weapon", 0.9, box(40, 30, 60, 80))])
    snaps = capturer(tmp_path / "storage")
    sink = OutcomeSink(["CREATED", "REPEATED", SinkUnavailableError("down"), "DUPLICATE", "CREATED"])
    report = Pipeline(
        VideoFileSource(path, camera_id, sample_fps=config.sample_fps, start_time=START),
        detector,
        IouTracker(),
        EventRules(config.rule_config(), model_name=detector.info.name, model_versions=model_versions(detector)),
        sink,
        snapshots=snaps,
    ).run()
    assert report.stopped_reason is None and len(sink.bodies) == 5
    first = sink.bodies[0]
    assert first["raw_label"] == "weapon" and first["model_version"] == f"{detector.info.name}-{detector.info.version}"
    assert first["bbox"] == {"x1": 40.0, "y1": 30.0, "x2": 100.0, "y2": 110.0, "frame_width": 320, "frame_height": 240}
    folder = tmp_path / "storage" / "live" / str(ORG) / str(CAMPUS) / str(camera_id) / "snapshots"
    kept = sorted(p.name for p in folder.iterdir())
    expected = sorted(Path(str(sink.bodies[i]["snapshot_ref"])).name for i in (0, 4))
    assert kept == expected and snaps.saved == 5 and snaps.discarded == 3
