"""Turning per-frame detections into confirmed events.

**What the pipeline decides** (here):
* which model labels matter, and as which alert type (``class_map``; other labels, such as ``person``,
  are tracked but never sent: human detection does not create alerts, decision D-013);
* per-label confidence thresholds;
* confirmation: a label must pass its threshold on ``min_consecutive_frames`` sampled frames in a
  row before an event fires (one noisy frame is not an alert). A detection that repeats an earlier model
  inference (same ``observation``, e.g. the fight classifier's cached clip result) keeps the episode alive but
  does not count again: fights need ``min_consecutive_frames`` distinct clip inferences;
* throttling: while the same situation continues, at most one event per ``cooldown_seconds`` of
  video time, so the backend keeps the alert's "last detected" time current without a request per
  frame;
* a stable ``detection_id`` per event.

**What the backend decides** (Core API, migration 0015): alert identity. It ignores a
``detection_id`` it has seen (DUPLICATE) and merges a repeat into an open alert of the same camera and
type within ``ALERT_DEDUP_SECONDS`` (REPEATED). ``cooldown_seconds`` must therefore stay below that
window (checked in ``config.py``), otherwise a continuing threat could open a second alert.

An "episode" is a run of positive frames for one camera and alert type. It ends after
``reset_after_missing_frames`` sampled frames without a qualifying detection.

**Fight person gate** (``RuleConfig.person_gate``, off unless configured; ``main.py`` turns it on from the
``CV_FIGHT_*`` settings): a fight needs people. A gated alert type (FIGHT_VIOLENCE) counts in a frame only if, within
the last ``memory_seconds`` of video, one frame showed at least ``min_persons`` persons and, with
``require_proximity``, two of them close together (centre distance / frame diagonal <= ``max_pair_distance_ratio``)
or overlapping. The memory tolerates a person box that flickers out for a frame or two. A suppressed frame counts as
missing for the episode. When the person detector does not run for the camera (``persons_available`` says so, e.g.
human detection is switched off for it), the gate cannot judge: the alert is let through and a warning is logged
once per camera, never silently.

**Per-label confirmation** (``RuleConfig.min_consecutive_by_label``): a model that confirms its own results (the
fight adapter's K-of-N vote) sets 1 here, so the rules do not stack a second confirmation on top.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from src.schemas import AlertType, BoundingBox, DetectionEvent, Frame, Track

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PersonGate:
    """Fight alerts need people (see the module docstring)."""

    alert_types: frozenset[AlertType] = frozenset({AlertType.FIGHT_VIOLENCE})
    person_labels: frozenset[str] = frozenset({"person"})
    min_persons: int = 2
    require_proximity: bool = True
    max_pair_distance_ratio: float = 0.35  # centre-to-centre distance / frame diagonal
    memory_seconds: float = 2.0

    def __post_init__(self) -> None:
        if self.min_persons < 0 or not 0.0 < self.max_pair_distance_ratio <= 1.5 or self.memory_seconds < 0:
            raise ValueError("min_persons >= 0, 0 < max_pair_distance_ratio <= 1.5, memory_seconds >= 0")

    def qualifies(self, boxes: Sequence[BoundingBox], width: float, height: float) -> bool:
        """Does ONE frame with these person boxes satisfy the gate?"""
        if len(boxes) < self.min_persons:
            return False
        if not self.require_proximity:
            return True
        return close_pair(boxes, width, height, self.max_pair_distance_ratio)


def close_pair(boxes: Sequence[BoundingBox], width: float, height: float, max_ratio: float) -> bool:
    """True when two of the boxes overlap or their centres are within ``max_ratio`` of the frame diagonal."""
    diagonal = math.hypot(width, height)
    if diagonal <= 0:
        return False
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            if min(a.x2, b.x2) > max(a.x1, b.x1) and min(a.y2, b.y2) > max(a.y1, b.y1):
                return True  # overlapping boxes: grappling people
            distance = math.hypot((a.x1 + a.x2 - b.x1 - b.x2) / 2, (a.y1 + a.y2 - b.y1 - b.y2) / 2)
            if distance / diagonal <= max_ratio:
                return True
    return False


@dataclass(frozen=True, slots=True)
class RuleConfig:
    class_map: dict[str, AlertType]
    thresholds: dict[str, float] = field(default_factory=dict)
    default_threshold: float = 0.5
    min_consecutive_frames: int = 3
    cooldown_seconds: float = 10.0
    reset_after_missing_frames: int = 2
    min_consecutive_by_label: dict[str, int] = field(default_factory=dict)  # overrides min_consecutive_frames
    person_gate: PersonGate | None = None

    def __post_init__(self) -> None:
        for label, value in {**self.thresholds, "<default>": self.default_threshold}.items():
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"threshold for {label} must be between 0 and 1")
        if self.min_consecutive_frames < 1 or self.reset_after_missing_frames < 0 or self.cooldown_seconds < 0:
            raise ValueError("min_consecutive_frames >= 1, reset_after_missing_frames >= 0, cooldown_seconds >= 0")
        if any(value < 1 for value in self.min_consecutive_by_label.values()):
            raise ValueError("min_consecutive_by_label values must be >= 1")

    def threshold(self, label: str) -> float:
        return self.thresholds.get(label, self.default_threshold)

    def min_consecutive(self, label: str) -> int:
        return self.min_consecutive_by_label.get(label, self.min_consecutive_frames)


@dataclass
class RuleStats:
    frames: int = 0
    detections: int = 0
    unmapped: int = 0  # labels without an alert type (e.g. person): tracked, never sent
    below_threshold: int = 0
    unconfirmed_episodes: int = 0  # ended before reaching min_consecutive_frames
    suppressed_by_cooldown: int = 0
    repeated_observations: int = 0  # frames repeating an inference already counted (fight clip results)
    suppressed_by_person_gate: int = 0  # fight frames without enough people close together
    person_gate_bypassed: int = 0  # fight frames let through because no person detector ran for the camera
    events: int = 0


@dataclass
class _Episode:
    start_index: int
    streak: int = 0
    missing: int = 0
    emitted: int = 0
    last_emitted_at: datetime | None = None
    best_confidence: float = 0.0
    best_label: str = ""
    best_track: int | None = None
    last_observation: int | None = None


class EventRules:
    def __init__(
        self,
        config: RuleConfig,
        *,
        model_name: str,
        model_versions: Mapping[str, str] | None = None,
        persons_available: Callable[[UUID], bool] | None = None,
    ) -> None:
        self._config = config
        self._model = model_name
        # Decision D-032: label → "<name>-<version>" of the model that produces it (sent with each event).
        self._versions = dict(model_versions or {})
        self._episodes: dict[tuple[UUID, AlertType], _Episode] = {}
        self.stats = RuleStats()
        # Person gate: did a person detector run for the camera in this frame? None = assume it did.
        self._persons_available = persons_available
        self._person_frames: dict[UUID, deque[tuple[datetime, bool]]] = {}  # camera → (time, frame qualified)
        self._bypass_warned: set[UUID] = set()

    @property
    def config(self) -> RuleConfig:
        return self._config

    def reconfigure(self, config: RuleConfig) -> None:
        """New thresholds / cooldown (the camera's settings changed); running episodes continue."""
        self._config = config

    def process(self, frame: Frame, tracks: list[Track]) -> list[DetectionEvent]:
        """Feed one sampled frame's tracked detections; returns the events to send now."""
        self.stats.frames += 1
        best: dict[AlertType, Track] = {}
        for track in tracks:
            self.stats.detections += 1
            detection = track.detection
            alert_type = self._config.class_map.get(detection.label)
            if alert_type is None:
                self.stats.unmapped += 1
                continue
            if detection.confidence < self._config.threshold(detection.label):
                self.stats.below_threshold += 1
                continue
            current = best.get(alert_type)
            if current is None or detection.confidence > current.detection.confidence:
                best[alert_type] = track
        gate = self._config.person_gate
        if gate is not None:
            self._apply_person_gate(gate, frame, tracks, best)

        events: list[DetectionEvent] = []
        for alert_type, track in best.items():
            key = (frame.camera_id, alert_type)
            episode = self._episodes.get(key) or _Episode(start_index=frame.index)
            self._episodes[key] = episode
            observation = track.detection.observation
            if observation is None or observation != episode.last_observation:
                episode.streak += 1
            else:
                self.stats.repeated_observations += 1
            episode.last_observation = observation
            episode.missing = 0
            if track.detection.confidence >= episode.best_confidence:
                episode.best_confidence = track.detection.confidence
                episode.best_label = track.detection.label
                episode.best_track = track.track_id
            if episode.streak < self._config.min_consecutive(track.detection.label):
                continue
            due = (
                episode.last_emitted_at is None
                or (frame.timestamp - episode.last_emitted_at).total_seconds() >= self._config.cooldown_seconds
            )
            if not due:
                self.stats.suppressed_by_cooldown += 1
                continue
            events.append(self._event(frame, alert_type, episode, track))
            episode.emitted += 1
            episode.last_emitted_at = frame.timestamp
            episode.best_confidence = 0.0  # the next event reports the best confidence since this one

        # Episodes of this camera without a qualifying detection in this frame.
        for (camera_id, alert_type), episode in list(self._episodes.items()):
            if camera_id != frame.camera_id or alert_type in best:
                continue
            episode.missing += 1
            if episode.missing > self._config.reset_after_missing_frames:
                if episode.emitted == 0:
                    self.stats.unconfirmed_episodes += 1
                del self._episodes[(camera_id, alert_type)]
        self.stats.events += len(events)
        return events

    def _apply_person_gate(
        self, gate: PersonGate, frame: Frame, tracks: list[Track], best: dict[AlertType, Track]
    ) -> None:
        """Records this frame's person evidence, then drops gated alert types that lack it (see the docstring)."""
        camera = frame.camera_id
        shape = getattr(frame.image, "shape", None)
        height, width = (float(shape[0]), float(shape[1])) if shape is not None and len(shape) >= 2 else (0.0, 0.0)
        boxes = [t.detection.box for t in tracks if t.detection.label in gate.person_labels]
        history = self._person_frames.setdefault(camera, deque())
        if history and frame.timestamp < history[-1][0]:
            history.clear()  # time went backwards: another video on this camera
        history.append((frame.timestamp, gate.qualifies(boxes, width, height)))
        while history and (frame.timestamp - history[0][0]).total_seconds() > gate.memory_seconds:
            history.popleft()
        gated = [alert_type for alert_type in best if alert_type in gate.alert_types]
        if not gated:
            return
        if self._persons_available is not None and not self._persons_available(camera):
            self.stats.person_gate_bypassed += len(gated)
            if camera not in self._bypass_warned:
                self._bypass_warned.add(camera)
                logger.warning(
                    "fight person gate bypassed for camera %s: no person detector runs for it (human detection off), "
                    "so fight alerts there are NOT checked for people close together",
                    camera,
                    extra={"cv_event": "fight_person_gate_bypassed", "camera_id": str(camera)},
                )
            return
        if any(qualified for _, qualified in history):
            return
        for alert_type in gated:
            del best[alert_type]
            self.stats.suppressed_by_person_gate += 1

    def _event(self, frame: Frame, alert_type: AlertType, episode: _Episode, track: Track) -> DetectionEvent:
        # Same video, camera, type, episode and event number → same ID, on every run and every retry.
        material = f"{frame.source_id}|{frame.camera_id}|{alert_type.value}|{episode.start_index}|{episode.emitted}"
        digest = hashlib.sha256(material.encode()).hexdigest()[:32]
        shape = getattr(frame.image, "shape", None)
        height, width = (int(shape[0]), int(shape[1])) if shape is not None and len(shape) >= 2 else (None, None)
        return DetectionEvent(
            detection_id=f"{self._model}-{digest}"[:128],
            camera_id=frame.camera_id,
            alert_type=alert_type,
            confidence=round(episode.best_confidence, 4),
            detected_at=frame.timestamp,
            label=episode.best_label,
            frame_index=frame.index,
            track_id=episode.best_track,
            box=track.detection.box,
            raw_label=track.detection.label,
            frame_width=width,
            frame_height=height,
            model_version=self._versions.get(track.detection.label),
        )
