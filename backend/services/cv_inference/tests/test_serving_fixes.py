"""Decision D-031: the serving fixes of the AI audit.

* the fine-tuned YOLO11 person model (640 × 640 ONNX + manifest) loads with its checks, pre-processes exactly like
  training, and its persons are tracked by ByteTrack; a model that cannot be loaded falls back to YOLOX-Tiny;
* ByteTrack follows persons only: a knife at 0.55 (calibrated threshold 0.5) reaches the rules and raises an alert,
  where ByteTrack's 0.6 new-track gate used to drop it;
* the rules apply the models' calibrated thresholds, never a hard-coded 0.5;
* a fight is confirmed by distinct clip inferences, not by frames repeating one cached result;
* the camera's settings (confidence, cooldown, frames per second) reach the running rules and source;
* the worker reports only the modules whose models it loaded.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import numpy as np
import pytest

from src.config import PipelineSettings
from src.detectors.base_detector import DetectorError
from src.detectors.fight_detector import VIOLENCE_LABEL, TemporalDetectorAdapter, ViolenceOnnxClassifier
from src.detectors.human_detector import UltralyticsHumanDetector, YoloxHumanDetector
from src.detectors.weapon_detector import WeaponOnnxDetector
from src.main import build_human_detector, build_tracker, modules_loaded, rule_thresholds
from src.model_loader import ModelLoadError
from src.rules import EventRules, RuleConfig
from src.runtime import AiConfigWatcher, CameraSettingsApplier
from src.schemas import AlertType, BoundingBox, Detection, Frame, ModelInfo
from src.tracking.single_tracker import ByteTracker
from tests.conftest import requires_real_model

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HUMAN = FIXTURES / "human_dummy.manifest.json"
WEAPON = FIXTURES / "weapon_dummy.manifest.json"
FIGHT = FIXTURES / "fight_dummy.manifest.json"
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def settings(**values: object) -> PipelineSettings:
    return PipelineSettings(_env_file=None, detection_ingest_token="x", **values)  # type: ignore[arg-type]


def tinted(red: int, green: int, size: tuple[int, int] = (640, 640)) -> np.ndarray:
    image = np.zeros((size[0], size[1], 3), np.uint8)
    image[:, :, 2], image[:, :, 1] = red, green  # BGR
    return image


def frame_of(camera: UUID, index: int, image: np.ndarray, fps: float = 5.0) -> Frame:
    return Frame(camera, "test", index, START + timedelta(seconds=index / fps), image)


# --- YOLO11 person model -------------------------------------------------------------------------------------------


def test_the_yolo11_person_model_loads_with_its_manifest_checks_and_calibrated_threshold() -> None:
    detector = UltralyticsHumanDetector(HUMAN)  # real ONNX Runtime session; task, parity, sha256, shape checked
    assert detector.info.labels == ("person",) and not detector.info.synthetic
    assert detector.score_threshold == 0.45 and detector.rule_thresholds == {"person": 0.45}
    assert detector.manifest.input.shape[-2:] == [640, 640]
    assert UltralyticsHumanDetector(HUMAN, score_threshold=0.3).score_threshold == 0.3  # explicit override wins
    with pytest.raises(ModelLoadError, match="describes a human_detection model"):
        WeaponOnnxDetector(HUMAN)  # a person model is never run as a weapon model (and vice versa)
    with pytest.raises(ModelLoadError, match="describes a weapon_detection model"):
        UltralyticsHumanDetector(WEAPON)


def test_the_yolo11_person_model_preprocesses_like_training() -> None:
    detector = UltralyticsHumanDetector(HUMAN)
    image = tinted(255, 0, size=(360, 640))  # 16:9 → letterbox top/bottom
    tensor, scale, (left, top) = detector.preprocess(image)
    assert tensor.shape == (1, 3, 640, 640) and tensor.dtype == np.float32 and scale == 1.0 and (left, top) == (0, 140)
    assert tensor[0, :, 0, 0].tolist() == pytest.approx([114 / 255] * 3)  # grey 114 padding, both sides
    assert tensor[0, :, 639, 0].tolist() == pytest.approx([114 / 255] * 3)
    assert tensor[0, :, 320, 320].tolist() == pytest.approx([1.0, 0.0, 0.0])  # BGR → RGB, × 1/255


def test_yolo11_persons_are_decoded_with_nms_and_tracked_by_bytetrack() -> None:
    detector = UltralyticsHumanDetector(HUMAN)
    camera = uuid4()
    assert detector.detect(frame_of(camera, 0, tinted(128, 100))) == []  # score 0.39 < calibrated 0.45
    tracker = build_tracker(settings(tracker="bytetrack"), detector)
    ids = []
    for index in range(6):
        image = tinted(100 + 2 * index, 230)  # score 0.9, the person moves 5 px right per frame
        detections = detector.detect(frame_of(camera, index, image))
        assert [d.label for d in detections] == ["person"]  # the shifted duplicate is removed by NMS
        assert detections[0].confidence == pytest.approx(230 / 255, abs=1e-3)  # float32 mean over 640²
        centre = (detections[0].box.x1 + detections[0].box.x2) / 2
        assert centre == pytest.approx(640 * (100 + 2 * index) / 255, abs=0.5)
        tracks = tracker.update(camera, index, detections)
        assert len(tracks) == 1
        ids.append((tracks[0].track_id, tracks[0].confirmed))
    assert ids[0] == (ids[0][0], False) and all(t == (ids[0][0], True) for t in ids[1:])  # one track, confirmed


def test_a_yolo11_model_that_cannot_be_loaded_falls_back_to_yolox(tmp_path: Path) -> None:
    broken = json.loads(HUMAN.read_text())
    broken["sha256"] = "0" * 64
    (tmp_path / "human.manifest.json").write_text(json.dumps(broken))
    (tmp_path / "human_dummy.onnx").write_bytes((FIXTURES / "human_dummy.onnx").read_bytes())
    # The checksum fails, so YOLOX-Tiny is loaded instead: here its metadata is missing, which proves the fallback.
    with pytest.raises(ModelLoadError, match="Model metadata not found"):
        build_human_detector(settings(human_manifest=tmp_path / "human.manifest.json", human_model_spec=Path("x")))


def test_a_yolo11_export_with_symbolic_height_and_width_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ultralytics exporter (``dynamic=True``) names height and width as well as batch: the deployed
    human-yolo11n.onnx reports ['batch', 3, 'height', 'width']. It accepts the manifest's 640 × 640, so it loads;
    a model with a different fixed size is still refused."""
    from src import model_loader

    real = model_loader.OnnxRuntimeAdapter.input_details

    def symbolic(self: object) -> list[tuple[str, list[object]]]:
        return [(name, [shape[0], shape[1], "height", "width"]) for name, shape in real(self)]  # type: ignore[arg-type]

    monkeypatch.setattr(model_loader.OnnxRuntimeAdapter, "input_details", symbolic)
    detector = UltralyticsHumanDetector(HUMAN)
    detections = detector.detect(frame_of(uuid4(), 0, tinted(100, 230)))  # score 0.9
    assert [d.label for d in detections] == ["person"]

    def other_fixed_size(self: object) -> list[tuple[str, list[object]]]:
        return [(name, [shape[0], shape[1], 320, 320]) for name, shape in real(self)]  # type: ignore[arg-type]

    monkeypatch.setattr(model_loader.OnnxRuntimeAdapter, "input_details", other_fixed_size)
    with pytest.raises(ModelLoadError, match="does not match the manifest"):
        UltralyticsHumanDetector(HUMAN)


@requires_real_model
def test_the_yolox_fallback_is_used_when_the_yolo11_manifest_is_broken(tmp_path: Path) -> None:
    broken = json.loads(HUMAN.read_text())
    broken["sha256"] = "0" * 64
    (tmp_path / "human.manifest.json").write_text(json.dumps(broken))
    (tmp_path / "human_dummy.onnx").write_bytes((FIXTURES / "human_dummy.onnx").read_bytes())
    from tests.conftest import WEIGHTS_SPEC

    broken_settings = settings(human_manifest=tmp_path / "human.manifest.json", human_model_spec=WEIGHTS_SPEC)
    chosen = build_human_detector(broken_settings)
    assert isinstance(chosen, YoloxHumanDetector) and chosen.score_threshold == 0.35
    assert isinstance(build_human_detector(settings(human_manifest=HUMAN)), UltralyticsHumanDetector)


# --- Persons only through ByteTrack; calibrated thresholds in the rules --------------------------------------------


class _Scripted:
    """Knife detections at 0.55 and a person, on every frame."""

    info = ModelInfo("scripted-weapon", "1", ("person", "knife"))

    def detect(self, frame: Frame) -> list[Detection]:
        x = 10.0 + frame.index
        return [
            Detection("person", 0.9, BoundingBox(x, 10, x + 40, 110)),
            Detection("knife", 0.55, BoundingBox(x + 30, 50, x + 40, 60)),
        ]

    @property
    def rule_thresholds(self) -> dict[str, float]:
        return {"knife": 0.5, "person": 0.35}  # as calibrated in the weapon manifest (score_knife)

    def close(self) -> None:
        return None


def test_a_knife_at_0_55_raises_an_alert_and_is_not_dropped_by_bytetrack() -> None:
    camera = uuid4()
    detector = _Scripted()
    tracker = build_tracker(settings(tracker="bytetrack"), detector)  # type: ignore[arg-type]
    config = settings(min_consecutive_frames=3).rule_config(rule_thresholds(detector))  # type: ignore[arg-type]
    rules = EventRules(config, model_name="m")
    assert rules.config.threshold("knife") == 0.5  # the calibrated value, not the 0.5 default by accident
    events = []
    for index in range(4):
        frame = frame_of(camera, index, np.zeros((120, 160, 3), np.uint8))
        tracks = tracker.update(camera, index, detector.detect(frame))
        knife = [t for t in tracks if t.detection.label == "knife"]
        assert len(knife) == 1 and knife[0].track_id is None and knife[0].confirmed  # untracked, never dropped
        events += rules.process(frame, tracks)
    assert [(e.alert_type, e.label, e.confidence, e.frame_index) for e in events] == [
        (AlertType.WEAPON, "knife", 0.55, 2)
    ]
    # The same frames through ByteTrack alone: 0.55 is below its 0.6 new-track gate, so the knife never reached the
    # rules (the defect this fixes).
    plain = ByteTracker()
    assert all(
        not [t for t in plain.update(camera, i, detector.detect(frame_of(camera, i, np.zeros((120, 160, 3), np.uint8))))
             if t.detection.label == "knife"]
        for i in range(4)
    )  # fmt: skip


def test_rules_apply_the_manifests_calibrated_thresholds() -> None:
    weapon = WeaponOnnxDetector(WEAPON)
    assert rule_thresholds(weapon) == {"handgun": 0.5, "knife": 0.8}
    fight = TemporalDetectorAdapter(ViolenceOnnxClassifier(FIGHT))
    found = rule_thresholds(fight)
    assert found == {VIOLENCE_LABEL: 0.5}
    config = settings(class_thresholds={"knife": 0.7}).rule_config({**rule_thresholds(weapon), **found})
    assert config.threshold("handgun") == 0.5 and config.threshold("knife") == 0.7  # explicit CV_CLASS_THRESHOLDS win
    assert config.threshold(VIOLENCE_LABEL) == 0.5


def test_a_fight_manifest_without_a_calibrated_threshold_is_refused(tmp_path: Path) -> None:
    manifest = json.loads(FIGHT.read_text())
    manifest["thresholds"] = {}
    (tmp_path / "fight.manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "fight_dummy.onnx").write_bytes((FIXTURES / "fight_dummy.onnx").read_bytes())
    with pytest.raises(DetectorError, match="violence_probability"):
        ViolenceOnnxClassifier(tmp_path / "fight.manifest.json")


# --- Fight confirmation by distinct clip inferences ---------------------------------------------------------------


def test_fight_confirmation_counts_distinct_clip_inferences_not_repeated_frames() -> None:
    camera = uuid4()
    config = RuleConfig(class_map={VIOLENCE_LABEL: AlertType.FIGHT_VIOLENCE}, min_consecutive_frames=3)
    rules = EventRules(config, model_name="m")
    whole = BoundingBox(0, 0, 10, 10)
    fired = []
    # observation number per sampled frame: one clip result reported on several frames
    for index, observation in enumerate([1, 1, 1, 1, 2, 2, 2, 2, 3]):
        track = _track(Detection(VIOLENCE_LABEL, 0.9, whole, observation=observation), camera, index)
        fired.append(bool(rules.process(frame_of(camera, index, np.zeros((10, 10, 3), np.uint8)), [track])))
    assert fired == [False] * 8 + [True]  # only the third distinct inference confirms
    assert rules.stats.repeated_observations == 6


def test_the_fight_adapter_needs_three_distinct_inferences_before_an_alert() -> None:
    camera = uuid4()
    adapter = TemporalDetectorAdapter(ViolenceOnnxClassifier(FIGHT), infer_every=4, min_report_probability=0.05)
    rules = EventRules(settings(min_consecutive_frames=3).rule_config(rule_thresholds(adapter)), model_name="m")
    first_event = None
    for index in range(40):
        frame = frame_of(camera, index, tinted(255, 0, size=(48, 72)))
        detections = adapter.detect(frame)
        events = rules.process(frame, [_track(d, camera, index) for d in detections])
        if events and first_event is None:
            first_event = (index, adapter.clips_classified)
    # The buffer covers a clip at frame 7; inferences at frames 7, 11, 15: the alert comes with the third one.
    assert first_event == (15, 3)


def _track(detection: Detection, camera: UUID, index: int):  # type: ignore[no-untyped-def]
    from src.schemas import Track

    return Track(None, detection, 1, index, camera, True)


# --- Camera settings and worker status ----------------------------------------------------------------------------


def _watcher(body: dict[str, object], seen: list[httpx.Request]) -> AiConfigWatcher:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/ai-config"):
            return httpx.Response(200, json=body)
        return httpx.Response(204)

    client = httpx.Client(base_url="http://core-api", transport=httpx.MockTransport(handler))
    return AiConfigWatcher(uuid4(), client, "token", clock=lambda: 0.0, available=frozenset())


def _body(modules: list[str], **settings_: object) -> dict[str, object]:
    return {"camera_id": str(uuid4()), "organization_id": str(uuid4()), "campus_id": str(uuid4()), "modules": modules,
            **settings_}  # fmt: skip


def test_the_worker_reports_only_the_modules_it_loaded() -> None:
    seen: list[httpx.Request] = []
    watcher = _watcher(_body(["human_detection", "weapon_detection", "person_reid"]), seen)
    watcher.refresh(force=True)
    assert json.loads(seen[-1].content)["modules"] == []  # nothing loaded yet
    loaded = modules_loaded(UltralyticsHumanDetector(HUMAN), reid=False, recognition=False)
    assert loaded == {"human_detection"}
    watcher.available = loaded
    watcher.report()
    assert json.loads(seen[-1].content)["modules"] == ["human_detection"]  # weapon / Re-ID allowed but not loaded


class _Source:
    fps: float | None = None

    def set_sample_fps(self, fps: float | None) -> None:
        self.fps = fps


def test_the_cameras_settings_reach_the_rules_and_the_frame_source() -> None:
    seen: list[httpx.Request] = []
    body = _body(["weapon_detection"], confidence_threshold=0.3, frame_sample_fps=2, detection_cooldown_seconds=60)
    watcher = _watcher(body, seen)
    watcher.refresh(force=True)
    base = settings().rule_config({"knife": 0.8})
    rules = EventRules(base, model_name="m")
    source = _Source()
    watcher.on_change(CameraSettingsApplier(rules, base, backend_dedup_seconds=60, source=source))
    assert rules.config.default_threshold == 0.3  # labels without calibration
    assert rules.config.threshold("knife") == 0.8  # a calibrated label keeps its value
    assert rules.config.cooldown_seconds == 59  # kept below the backend's de-duplication window
    assert source.fps == 2
    body.update(confidence_threshold=0.6, detection_cooldown_seconds=5)
    watcher.refresh(force=True)
    assert (rules.config.default_threshold, rules.config.cooldown_seconds) == (0.6, 5)
