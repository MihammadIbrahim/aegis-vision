"""Fight detection Bucket-A hardening (CPU only, no ONNX model is loaded: a scripted classifier stands in).

A3: the rules' person gate (people count, proximity, flicker memory, graceful bypass without a person detector).
A4: the adapter's K-of-N confirmation with hysteresis, the clip quality guard, and the runtime frame-rate warning.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import numpy as np
import pytest

from src.config import PipelineSettings
from src.detectors.composite import CompositeDetector
from src.detectors.fight_detector import (
    VIOLENCE_LABEL,
    ClipQualityGuard,
    TemporalDetectorAdapter,
    luma_thumbnail,
)
from src.main import fight_person_gate, rule_min_consecutive, rule_thresholds
from src.rules import EventRules, PersonGate, RuleConfig
from src.runtime import CameraConfig, CameraSettingsApplier, GatedDetector
from src.schemas import AlertType, BoundingBox, Detection, Frame, ModelInfo, Track

START = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
FPS = 5.0


# --- helpers ---------------------------------------------------------------------------------------------------------


class ScriptedClassifier:
    """Stands in for ``ViolenceOnnxClassifier``: returns the scripted probabilities one clip at a time."""

    def __init__(self, probabilities: list[float], *, threshold: float = 0.5, clip_length: int = 4) -> None:
        self.info = ModelInfo("fight-scripted", "0", (VIOLENCE_LABEL,))
        self.clip_length = clip_length
        self.target_fps = FPS
        self.threshold = threshold
        self._probabilities = list(probabilities)
        self.calls = 0

    def prepare(self, image: np.ndarray) -> np.ndarray:
        return image[:1, :1].copy()

    def tensor(self, prepared: list[np.ndarray]) -> np.ndarray:
        assert len(prepared) == self.clip_length
        return np.zeros(1, np.float32)

    def probability(self, tensor: np.ndarray) -> float:
        value = self._probabilities[min(self.calls, len(self._probabilities) - 1)]
        self.calls += 1
        return value

    def close(self) -> None:
        return None


def textured(index: int, size: tuple[int, int] = (48, 64)) -> np.ndarray:
    """A lit, textured, changing frame: passes the quality guard."""
    return np.random.default_rng(index).integers(40, 220, (*size, 3), dtype=np.uint8)


def frame_at(camera: UUID, index: int, image: np.ndarray | None = None) -> Frame:
    return Frame(
        camera_id=camera,
        source_id="test",
        index=index,
        timestamp=START + timedelta(seconds=index / FPS),
        image=textured(index) if image is None else image,
    )


def hardened(probabilities: list[float], **kwargs: object) -> TemporalDetectorAdapter:
    options: dict[str, object] = {"confirm_k": 3, "confirm_n": 4, "exit_threshold_ratio": 0.8, "infer_every": 1}
    options.update(kwargs)
    return TemporalDetectorAdapter(ScriptedClassifier(probabilities), **options)  # type: ignore[arg-type]


def run(adapter: TemporalDetectorAdapter, frames: int, camera: UUID, image=None) -> list[list[Detection]]:  # type: ignore[no-untyped-def]
    return [adapter.detect(frame_at(camera, i, None if image is None else image(i))) for i in range(frames)]


def person(box: tuple[float, float, float, float], camera: UUID, index: int) -> Track:
    return Track(1, Detection("person", 0.9, BoundingBox(*box)), 1, index, camera, True)


def fight(camera: UUID, index: int, observation: int | None = None) -> Track:
    detection = Detection(VIOLENCE_LABEL, 0.9, BoundingBox(0, 0, 100, 100), observation=index if observation is None else observation)
    return Track(None, detection, 1, index, camera, True)


def gated_rules(gate: PersonGate | None = None, **kwargs: object) -> EventRules:
    config = RuleConfig(
        class_map={VIOLENCE_LABEL: AlertType.FIGHT_VIOLENCE},
        min_consecutive_by_label={VIOLENCE_LABEL: 1},
        cooldown_seconds=0.0,
        person_gate=PersonGate() if gate is None else gate,
    )
    return EventRules(config, model_name="m", **kwargs)  # type: ignore[arg-type]


def square(camera: UUID, index: int) -> Frame:
    return Frame(camera, "test", index, START + timedelta(seconds=index / FPS), np.zeros((100, 100, 3), np.uint8))


CLOSE = [(30, 30, 40, 50), (45, 30, 55, 50)]  # centres 15 px apart in a 100 x 100 frame (0.11 of the diagonal)
FAR = [(0, 0, 10, 10), (85, 85, 95, 95)]  # 0.85 of the diagonal


def fired(rules: EventRules, camera: UUID, persons_per_frame: list[list[tuple[float, float, float, float]]]) -> list[bool]:
    out = []
    for index, boxes in enumerate(persons_per_frame):
        tracks = [person(b, camera, index) for b in boxes] + [fight(camera, index)]
        out.append(bool(rules.process(square(camera, index), tracks)))
    return out


# --- A3: person count and proximity gate -----------------------------------------------------------------------------


@pytest.mark.parametrize("persons", [[], [CLOSE[0]]])
def test_a_fight_with_fewer_than_two_persons_is_blocked(persons) -> None:  # type: ignore[no-untyped-def]
    camera = uuid4()
    rules = gated_rules()
    assert fired(rules, camera, [persons] * 8) == [False] * 8
    assert rules.stats.suppressed_by_person_gate == 8 and rules.stats.events == 0


def test_two_distant_persons_are_blocked() -> None:
    camera = uuid4()
    rules = gated_rules()
    assert not any(fired(rules, camera, [FAR] * 8))
    assert rules.stats.suppressed_by_person_gate == 8


def test_two_close_persons_allow_the_fight() -> None:
    camera = uuid4()
    rules = gated_rules()
    assert all(fired(rules, camera, [CLOSE] * 5))
    assert rules.stats.suppressed_by_person_gate == 0


def test_overlapping_persons_count_as_close_whatever_the_distance_ratio() -> None:
    camera = uuid4()
    rules = gated_rules(PersonGate(max_pair_distance_ratio=0.05))
    overlapping = [(10, 10, 60, 90), (55, 10, 95, 90)]  # centres 0.28 of the diagonal apart, but the boxes overlap
    assert all(fired(rules, camera, [overlapping] * 3))
    assert not any(fired(gated_rules(PersonGate(max_pair_distance_ratio=0.05)), uuid4(), [CLOSE] * 3))


def test_proximity_can_be_switched_off_leaving_the_person_count() -> None:
    camera = uuid4()
    rules = gated_rules(PersonGate(require_proximity=False))
    assert all(fired(rules, camera, [FAR] * 3))
    assert not any(fired(gated_rules(PersonGate(require_proximity=False)), uuid4(), [[FAR[0]]] * 3))


def test_a_person_box_flickering_out_for_a_frame_is_tolerated_but_people_leaving_end_it() -> None:
    camera = uuid4()
    rules = gated_rules()
    frames = [CLOSE, CLOSE, [], CLOSE, [CLOSE[0]], CLOSE] + [[]] * 15  # 3 s without two persons at the end
    result = fired(rules, camera, frames)
    assert result[:6] == [True] * 6  # frames 2 and 4 are covered by the 2 s memory
    assert result[6:16] == [True] * 10  # still within 2.0 s of frame 5 (frames 6..15 = 0.2 .. 2.0 s)
    assert result[16:] == [False] * 5 and rules.stats.suppressed_by_person_gate == 5


def test_without_a_running_person_detector_the_fight_is_let_through_with_one_warning(caplog) -> None:  # type: ignore[no-untyped-def]
    camera = uuid4()
    rules = gated_rules(persons_available=lambda _camera: False)
    with caplog.at_level(logging.WARNING, logger="src.rules"):
        assert all(fired(rules, camera, [[]] * 4))
    warnings = [r for r in caplog.records if getattr(r, "cv_event", "") == "fight_person_gate_bypassed"]
    assert len(warnings) == 1 and str(camera) in warnings[0].getMessage()
    assert rules.stats.person_gate_bypassed == 4 and rules.stats.suppressed_by_person_gate == 0


def test_rules_without_a_gate_behave_as_before() -> None:
    camera = uuid4()
    config = RuleConfig(class_map={VIOLENCE_LABEL: AlertType.FIGHT_VIOLENCE}, min_consecutive_frames=3, cooldown_seconds=0.0)
    rules = EventRules(config, model_name="m")
    assert fired(rules, camera, [[]] * 4) == [False, False, True, True]  # 3 distinct observations, no people needed


def test_the_gate_only_applies_to_fights() -> None:
    camera = uuid4()
    config = RuleConfig(class_map={"knife": AlertType.WEAPON}, min_consecutive_frames=1, person_gate=PersonGate())
    rules = EventRules(config, model_name="m")
    knife = Track(None, Detection("knife", 0.9, BoundingBox(1, 1, 5, 5)), 1, 0, camera, True)
    assert rules.process(square(camera, 0), [knife])


def test_main_leaves_the_gate_out_loudly_without_a_person_detector(caplog) -> None:  # type: ignore[no-untyped-def]
    settings = PipelineSettings(_env_file=None, enable_human_tracking=False)
    adapter = hardened([0.9])

    class People:
        info = ModelInfo("people", "0", ("person",))

        def detect(self, frame: Frame) -> list[Detection]:
            return []

        def close(self) -> None:
            return None

    with caplog.at_level(logging.WARNING, logger="cv_inference"):
        assert fight_person_gate(settings, adapter) is None  # type: ignore[arg-type]
    assert any(getattr(r, "cv_event", "") == "fight_person_gate_unavailable" for r in caplog.records)
    gate = fight_person_gate(settings, CompositeDetector([People(), adapter]))  # type: ignore[list-item]
    assert gate == PersonGate(min_persons=2, require_proximity=True, max_pair_distance_ratio=0.35, memory_seconds=4.0)
    assert fight_person_gate(settings, People()) is None  # type: ignore[arg-type]  # no fight model, no gate


def test_the_gated_detector_reports_whether_the_person_detector_ran() -> None:
    class Watcher:
        modules: frozenset[str] = frozenset({"fight_detection"})

        def refresh(self) -> None:
            return None

        def count_frame(self) -> None:
            return None

        def allows(self, module: str) -> bool:
            return module in self.modules

    class People:
        info = ModelInfo("people", "0", ("person",))

        def detect(self, frame: Frame) -> list[Detection]:
            return []

        def close(self) -> None:
            return None

    watcher = Watcher()
    gated = GatedDetector(CompositeDetector([People(), hardened([0.1])]), watcher)  # type: ignore[arg-type, list-item]
    camera = uuid4()
    gated.detect(frame_at(camera, 0))
    assert gated.persons_detected(camera) is False  # human detection off for this camera: the gate must not judge
    watcher.modules = frozenset({"fight_detection", "human_detection"})
    gated.detect(frame_at(camera, 1))
    assert gated.persons_detected(camera) is True


# --- A4: K-of-N confirmation and hysteresis --------------------------------------------------------------------------


def test_an_episode_starts_on_three_of_four_positive_clips() -> None:
    camera = uuid4()
    # clip_length 4 at 5 fps: the first clip is complete at frame 3, then one inference per frame
    adapter = hardened([0.9, 0.1, 0.9, 0.9, 0.9])
    outputs = run(adapter, 8, camera)
    assert [bool(o) for o in outputs] == [False] * 6 + [True, True]  # votes T F T T → active at the 4th inference
    assert outputs[6][0].confidence == 0.9 and adapter.episodes_started == 1


def test_two_of_four_positive_clips_never_start_an_episode() -> None:
    camera = uuid4()
    adapter = hardened([0.9, 0.9, 0.1, 0.1, 0.9, 0.1, 0.1, 0.9, 0.1])
    assert not any(run(adapter, 12, camera)) and adapter.episodes_started == 0


def test_hysteresis_holds_the_episode_above_the_exit_threshold_and_ends_it_below() -> None:
    camera = uuid4()
    # threshold 0.5, exit 0.8 x 0.5 = 0.40
    adapter = hardened([0.9, 0.9, 0.9, 0.45, 0.42, 0.35, 0.9, 0.9])
    outputs = run(adapter, 11, camera)
    reported = [o[0].confidence if o else None for o in outputs]
    assert reported[3:] == [None, None, 0.9, 0.45, 0.42, None, None, None]
    assert adapter.episodes_started == 1  # two positives after the exit are not yet three of four


def test_the_hardened_adapter_asks_the_rules_for_its_exit_threshold_and_no_second_confirmation() -> None:
    adapter = hardened([0.9])
    assert rule_thresholds(adapter) == {VIOLENCE_LABEL: pytest.approx(0.4)}  # type: ignore[arg-type]
    assert rule_min_consecutive(adapter) == {VIOLENCE_LABEL: 1}  # type: ignore[arg-type]
    plain = TemporalDetectorAdapter(ScriptedClassifier([0.9]))  # type: ignore[arg-type]
    assert plain.rule_thresholds == {VIOLENCE_LABEL: 0.5} and plain.rule_min_consecutive == {} and not plain.confirming


def test_the_default_adapter_still_reports_every_clip_result() -> None:
    camera = uuid4()
    adapter = TemporalDetectorAdapter(ScriptedClassifier([0.3, 0.02, 0.9]), infer_every=1)  # type: ignore[arg-type]
    outputs = run(adapter, 6, camera)
    assert [o[0].confidence if o else None for o in outputs] == [None, None, None, 0.3, None, 0.9]


def test_hardened_adapter_and_rules_alert_once_confirmed_and_stop_after_the_exit() -> None:
    camera = uuid4()
    adapter = hardened([0.9, 0.9, 0.9, 0.9, 0.2, 0.2, 0.2, 0.2])
    config = RuleConfig(
        class_map={VIOLENCE_LABEL: AlertType.FIGHT_VIOLENCE},
        thresholds=rule_thresholds(adapter),  # type: ignore[arg-type]
        min_consecutive_frames=3,
        min_consecutive_by_label=rule_min_consecutive(adapter),  # type: ignore[arg-type]
        cooldown_seconds=0.0,
    )
    rules = EventRules(config, model_name="m")
    events = []
    for index in range(11):
        frame = frame_at(camera, index)
        events.append(bool(rules.process(frame, [Track(None, d, 1, index, camera, True) for d in adapter.detect(frame)])))
    assert events == [False] * 5 + [True, True] + [False] * 4  # no stacked 3-frame confirmation after the vote


# --- A4: clip quality guard ------------------------------------------------------------------------------------------


def test_quality_guard_measures_dark_blank_and_frozen_clips() -> None:
    guard = ClipQualityGuard()
    lit = [luma_thumbnail(textured(i)) for i in range(4)]
    assert guard.verdict(lit) is None
    assert guard.verdict([luma_thumbnail(np.full((48, 64, 3), 5, np.uint8) + (textured(i) % 4)) for i in range(4)]) == "dark"
    assert guard.verdict([luma_thumbnail(np.full((48, 64, 3), 128, np.uint8)) for _ in range(4)]) == "blank"
    assert guard.verdict([lit[0]] * 4) == "frozen"
    assert luma_thumbnail(np.zeros((480, 640, 3), np.uint8)).shape == (48, 64)  # strided, small


@pytest.mark.parametrize(
    ("name", "image"),
    [
        ("dark", lambda i: (textured(i) % 6).astype(np.uint8)),
        ("blank", lambda i: np.full((48, 64, 3), 128, np.uint8)),
        ("frozen", lambda i: textured(0)),
    ],
)
def test_dark_blank_and_frozen_clips_are_not_classified_and_never_alert(name, image) -> None:  # type: ignore[no-untyped-def]
    camera = uuid4()
    adapter = hardened([0.99], quality_guard=ClipQualityGuard())
    outputs = run(adapter, 10, camera, image=image)
    assert not any(outputs) and adapter.classifier.calls == 0  # type: ignore[attr-defined]
    assert adapter.clips_rejected[name] == 7 and adapter.clips_classified == 0


def test_a_clip_that_turns_dark_ends_an_active_episode() -> None:
    camera = uuid4()
    adapter = hardened([0.9], quality_guard=ClipQualityGuard())
    dark = np.zeros((48, 64, 3), np.uint8)
    outputs = [adapter.detect(frame_at(camera, i, textured(i) if i < 8 else dark)) for i in range(14)]
    assert [bool(o) for o in outputs[:8]] == [False] * 5 + [True] * 3
    # frame 8: the newest clip still holds three lit frames (passes); later clips are mostly dark
    assert not any(outputs[11:]) and adapter.clips_rejected["dark"] >= 1


def test_repeated_frames_from_a_slow_camera_are_not_mistaken_for_a_frozen_stream() -> None:
    camera = uuid4()
    adapter = hardened([0.9], quality_guard=ClipQualityGuard(), infer_every=1)
    slow = 2.5  # half the model's rate: every clip frame appears twice
    outputs = [
        adapter.detect(Frame(camera, "t", i, START + timedelta(seconds=i / slow), textured(i))) for i in range(8)
    ]
    assert adapter.clips_rejected["frozen"] == 0 and any(outputs)


# --- A4: runtime frame-rate warning ----------------------------------------------------------------------------------


def _camera_config(fps: float | None, modules: set[str]) -> CameraConfig:
    return CameraConfig(uuid4(), uuid4(), frozenset(modules), None, fps, None)


def test_a_camera_sampling_below_the_fight_models_rate_gets_a_structured_warning(caplog) -> None:  # type: ignore[no-untyped-def]
    base = RuleConfig(class_map={VIOLENCE_LABEL: AlertType.FIGHT_VIOLENCE})
    rules = EventRules(base, model_name="m")

    class Source:
        fps: float | None = None

        def set_sample_fps(self, fps: float) -> None:
            self.fps = fps

    source = Source()
    applier = CameraSettingsApplier(rules, base, backend_dedup_seconds=60, source=source, fight_target_fps=5.0)
    with caplog.at_level(logging.WARNING, logger="src.runtime"):
        applier(_camera_config(3.0, {"fight_detection"}))
    records = [r for r in caplog.records if getattr(r, "cv_event", "") == "fight_sample_fps_below_model_rate"]
    assert len(records) == 1 and records[0].frame_sample_fps == 3.0 and records[0].fight_target_fps == 5.0
    assert source.fps == 3.0  # the camera's setting is still applied
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.runtime"):
        applier(_camera_config(5.0, {"fight_detection"}))  # at the model's rate
        applier(_camera_config(2.0, {"weapon_detection"}))  # fight detection is off for this camera
        CameraSettingsApplier(rules, base, backend_dedup_seconds=60)(_camera_config(2.0, {"fight_detection"}))  # no fight model
    assert not [r for r in caplog.records if getattr(r, "cv_event", "") == "fight_sample_fps_below_model_rate"]
    assert applier.fps_warnings == 1


# --- settings --------------------------------------------------------------------------------------------------------


def test_fight_hardening_settings_have_the_runbook_defaults_and_reach_the_adapter() -> None:
    settings = PipelineSettings(_env_file=None)
    assert settings.enable_fight_detection is False  # fight detection itself stays off by default
    assert (settings.fight_min_persons, settings.fight_require_proximity) == (2, True)
    assert (settings.fight_max_pair_distance_ratio, settings.fight_person_memory_seconds) == (0.35, 4.0)
    assert (settings.fight_confirm_k, settings.fight_confirm_n, settings.fight_exit_threshold_ratio) == (3, 4, 0.80)
    kwargs = settings.fight_adapter_kwargs()
    assert kwargs["quality_guard"] == ClipQualityGuard(12.0, 4.0, 0.5)
    adapter = TemporalDetectorAdapter(ScriptedClassifier([0.9]), **kwargs)  # type: ignore[arg-type]
    assert adapter.confirming and (adapter.confirm_k, adapter.confirm_n) == (3, 4)
    off = PipelineSettings(_env_file=None, fight_quality_guard_enabled=False, fight_min_persons=0, fight_require_proximity=False)
    assert off.fight_adapter_kwargs()["quality_guard"] is None and off.fight_person_gate() is None
    with pytest.raises(ValueError, match="CONFIRM_K"):
        PipelineSettings(_env_file=None, fight_confirm_k=5, fight_confirm_n=4)
    with pytest.raises(ValueError):
        TemporalDetectorAdapter(ScriptedClassifier([0.9]), confirm_k=3, confirm_n=2)  # type: ignore[arg-type]


def test_rule_config_carries_the_gate_and_per_label_confirmation_through_camera_settings() -> None:
    settings = PipelineSettings(_env_file=None)
    base = settings.rule_config({VIOLENCE_LABEL: 0.4}, min_consecutive_by_label={VIOLENCE_LABEL: 1}, person_gate=settings.fight_person_gate())
    assert settings.rule_config().person_gate is None and settings.rule_config().min_consecutive_by_label == {}
    rules = EventRules(base, model_name="m")
    CameraSettingsApplier(rules, base, backend_dedup_seconds=60)(CameraConfig(uuid4(), uuid4(), frozenset(), 0.7, None, 5.0))
    assert rules.config.person_gate == base.person_gate and rules.config.min_consecutive(VIOLENCE_LABEL) == 1
    assert rules.config.threshold(VIOLENCE_LABEL) == 0.4 and rules.config.default_threshold == 0.7
