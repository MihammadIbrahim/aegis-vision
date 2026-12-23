"""Connections between a running vision worker and the Core API (decision D-024).

* ``AiConfigWatcher``: asks ``GET /internal/cameras/{id}/ai-config`` which modules this camera may run now
  (platform AND campus AND camera, set on the AI Configuration page) and its operating settings (confidence
  threshold, frames sampled per second, detection cooldown), every ``poll_seconds``, and reports what it runs with
  ``POST /internal/cameras/{id}/ai-status`` (modules, frames per second, last error). The modules reported are the
  allowed ones **whose models this worker actually loaded** (``available``), never a module it cannot run. When the
  Core API cannot be reached the last known answer stays; before any answer nothing is allowed. Listeners
  (``on_change``) get every new configuration: ``CameraSettingsApplier`` applies the camera's settings to the
  running rules and frame source.
* ``GatedDetector`` (decision D-028): asks the camera's configuration **before** each model runs and skips the
  models of modules the camera may not run, so a disabled module costs no inference: the weapon detector runs only
  with weapon detection, the fight classifier (and its clip buffer, cleared when switched off) only with
  fight/violence detection, the person detector only with human detection or Re-ID. With Re-ID on and human
  detection off, persons are still detected, internally, for the Re-ID crops only: they are kept for tracking but
  never drawn on the Live overlay. Detections of modules that are off are still dropped afterwards (a single model
  may serve several modules).
* ``OverlayWriter`` (``TrackObserver``): writes the newest detections of each frame to
  ``<storage root>/live/<organization>/<campus>/<camera>/overlay.json`` for the Live page (boxes as
  fractions of the frame, labels, confidences, track IDs, capture time). Written atomically.
* ``HttpObservationSink``: sends each Re-ID observation (512-number vector + person crop) to
  ``POST /internal/reid/observations``; refused cameras (Re-ID off) are counted, not retried.
* Known / Unknown recognition (decision D-030): with face recognition on, persons are detected even when human
  detection is off (their boxes carry the identity on the overlay); each person box on the overlay gets
  ``identity`` KNOWN (with the matched member's internal ID, which the Core API turns into the current Member ID),
  UNKNOWN (a clear face that matches no member) or UNDETERMINED (no usable face yet: shown without a label).
  ``restricted_area`` detections (an UNKNOWN person in a restricted area) belong to face recognition.
All calls use the service token (``CV_SERVICE_TOKEN``), never a user token.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

import httpx

from src.detectors.base_detector import Detector
from src.rules import EventRules, RuleConfig
from src.schemas import Detection, Frame, Track

logger = logging.getLogger(__name__)

# Which module a detection label belongs to.
PERSON_LABELS = frozenset({"person"})
FIGHT_LABELS = frozenset({"fight", "violence", "fight_violence"})
RESTRICTED_LABELS = frozenset({"restricted_area"})
# Modules that need persons detected even while human detection itself is off.
PERSON_CONSUMERS = ("person_reid", "face_recognition")


def module_of(label: str) -> str:
    name = label.lower()
    if name in PERSON_LABELS:
        return "human_detection"
    if name in FIGHT_LABELS:
        return "fight_detection"
    if name in RESTRICTED_LABELS:
        return "face_recognition"
    return "weapon_detection"


def modules_served(detector: Detector) -> frozenset[str]:
    """The modules a model's detections serve. Person detections feed human detection, Re-ID crops and Known /
    Unknown recognition."""
    served: set[str] = set()
    for label in detector.info.labels:
        module = module_of(label)
        served.add(module)
        if module == "human_detection":
            served.update(PERSON_CONSUMERS)
    return frozenset(served)


@dataclass(frozen=True)
class CameraConfig:
    organization_id: UUID
    campus_id: UUID
    modules: frozenset[str]
    confidence_threshold: float | None = None  # the default for labels without a calibrated threshold
    frame_sample_fps: float | None = None
    detection_cooldown_seconds: float | None = None


def _number(body: dict[str, Any], key: str) -> float | None:
    value = body.get(key)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


@dataclass
class AiConfigWatcher:
    camera_id: UUID
    client: httpx.Client
    token: str
    poll_seconds: float = 30.0
    worker: str = "cv_inference"
    clock: Callable[[], float] = time.monotonic
    config: CameraConfig | None = None
    last_error: str | None = None
    # The modules whose models this worker loaded; None = not known (report every allowed module).
    available: frozenset[str] | None = None
    listeners: list[Callable[[CameraConfig], None]] = field(default_factory=list)
    _checked_at: float | None = field(default=None, repr=False)
    _frames: int = field(default=0, repr=False)
    _window_started: float | None = field(default=None, repr=False)

    def _headers(self) -> dict[str, str]:
        return {"X-Service-Token": self.token}

    def refresh(self, *, force: bool = False) -> CameraConfig | None:
        now = self.clock()
        if not force and self._checked_at is not None and now - self._checked_at < self.poll_seconds:
            return self.config
        self._checked_at = now
        try:
            response = self.client.get(f"/api/v1/internal/cameras/{self.camera_id}/ai-config", headers=self._headers())
            if response.status_code == 200:
                body = response.json()
                previous = self.config
                self.config = CameraConfig(
                    UUID(body["organization_id"]),
                    UUID(body["campus_id"]),
                    frozenset(body["modules"]),
                    _number(body, "confidence_threshold"),
                    _number(body, "frame_sample_fps"),
                    _number(body, "detection_cooldown_seconds"),
                )
                self.last_error = None
                if self.config != previous:
                    for listener in self.listeners:
                        listener(self.config)
            else:
                self.last_error = f"AI configuration refused ({response.status_code})"
                logger.warning("%s for camera %s", self.last_error, self.camera_id)
        except httpx.HTTPError as error:
            self.last_error = f"Core API unreachable: {type(error).__name__}"
            logger.warning("%s; keeping the last configuration", self.last_error)
        self.report()
        return self.config

    def allows(self, module: str) -> bool:
        return self.config is not None and module in self.config.modules

    def on_change(self, listener: Callable[[CameraConfig], None]) -> None:
        """Calls ``listener`` now (with the current configuration, if any) and on every change."""
        self.listeners.append(listener)
        if self.config is not None:
            listener(self.config)

    def running(self) -> list[str]:
        """The modules running now: allowed for the camera and loaded by this worker."""
        allowed = self.config.modules if self.config else frozenset()
        return sorted(allowed if self.available is None else allowed & self.available)

    def count_frame(self) -> None:
        if self._window_started is None:
            self._window_started = self.clock()
        self._frames += 1

    def report(self, running: Sequence[str] | None = None) -> None:
        elapsed = (self.clock() - self._window_started) if self._window_started is not None else 0.0
        fps = round(self._frames / elapsed, 2) if elapsed > 0 else None
        modules = sorted(running) if running is not None else self.running()
        try:
            self.client.post(
                f"/api/v1/internal/cameras/{self.camera_id}/ai-status",
                json={"modules": modules, "frames_per_second": fps, "error": self.last_error, "worker": self.worker},
                headers=self._headers(),
            )
        except httpx.HTTPError as error:
            logger.warning("could not report the AI status: %s", type(error).__name__)
        self._frames, self._window_started = 0, self.clock()


class CameraSettingsApplier:
    """``AiConfigWatcher`` listener: applies the camera's settings to the running worker.

    * ``confidence_threshold`` → the rules' default threshold, for labels **without** a calibrated threshold. A
      model's calibrated thresholds (weapon ``score_<label>``, fight ``violence_probability``, from the manifests)
      and explicit ``CV_CLASS_THRESHOLDS`` stay in ``base.thresholds`` and win.
    * ``detection_cooldown_seconds`` → the rules' cooldown, kept below the Core API's alert de-duplication window
      (``CV_BACKEND_DEDUP_SECONDS``) so a continuing event never opens a second alert.
    * ``frame_sample_fps`` → the frame source's sampling rate (``set_sample_fps``). Below the fight model's
      training rate (``fight_target_fps``, the manifest's 5 fps) on a camera that runs fight detection, a structured
      warning is logged: clips then repeat frames and the model sees slower motion than it was trained on.
    """

    def __init__(
        self,
        rules: EventRules,
        base: RuleConfig,
        *,
        backend_dedup_seconds: float,
        source: object | None = None,
        fight_target_fps: float | None = None,
    ) -> None:
        self.rules = rules
        self.base = base
        self.dedup = backend_dedup_seconds
        self.source = source
        self.fight_target_fps = fight_target_fps
        self.fps_warnings = 0

    def __call__(self, config: CameraConfig) -> None:
        default = self.base.default_threshold
        if config.confidence_threshold is not None:
            default = config.confidence_threshold
        cooldown = (
            config.detection_cooldown_seconds
            if config.detection_cooldown_seconds is not None
            else self.base.cooldown_seconds
        )
        if self.dedup and cooldown >= self.dedup:
            logger.info(
                "camera cooldown %.0f s is not below the backend's %.0f s de-duplication window; using %.0f s",
                cooldown,
                self.dedup,
                self.dedup - 1,
            )
            cooldown = max(0.0, self.dedup - 1)
        self.rules.reconfigure(
            replace(self.base, default_threshold=min(1.0, max(0.0, default)), cooldown_seconds=max(0.0, cooldown))
        )
        setter = getattr(self.source, "set_sample_fps", None)
        if config.frame_sample_fps and callable(setter):
            setter(config.frame_sample_fps)
        self._check_fight_fps(config)

    def _check_fight_fps(self, config: CameraConfig) -> None:
        fps, target = config.frame_sample_fps, self.fight_target_fps
        if not fps or not target or fps >= target or "fight_detection" not in config.modules:
            return
        self.fps_warnings += 1
        logger.warning(
            "fight_sample_fps_below_model_rate: camera frame_sample_fps=%.2f is below the fight model's "
            "target_fps=%.2f; clips repeat frames and fight scores are unreliable; raise the camera's "
            "frame sample rate to at least %.0f fps",
            fps,
            target,
            target,
            extra={
                "cv_event": "fight_sample_fps_below_model_rate",
                "frame_sample_fps": fps,
                "fight_target_fps": target,
                "organization_id": str(config.organization_id),
                "campus_id": str(config.campus_id),
            },
        )


class GatedDetector:
    """Wraps a detector (or each model of a ``CompositeDetector``); runs only the models of modules the camera may
    run now and keeps only their allowed detections (see the module docstring)."""

    def __init__(self, inner: Detector, watcher: AiConfigWatcher) -> None:
        self._inner = inner
        self._watcher = watcher
        self.info = inner.info
        parts = getattr(inner, "detectors", None)
        self._parts: list[Detector] = list(parts) if parts else [inner]
        self._served = [modules_served(part) for part in self._parts]
        self._idle = [False] * len(self._parts)
        self.skipped = [0] * len(self._parts)  # frames each model did not run (tests, diagnostics)
        self._person_parts = [i for i, part in enumerate(self._parts) if "person" in part.info.labels]

    def persons_detected(self, camera_id: object = None) -> bool:
        """Did a person detector run on the last frame? (The rules' fight person gate cannot judge otherwise.)
        One watcher serves one camera, so ``camera_id`` is accepted for the rules' callback and not needed."""
        return any(not self._idle[i] for i in self._person_parts)

    def _keeps(self, label: str) -> bool:
        module = module_of(label)
        if self._watcher.allows(module):
            return True
        # Re-ID or recognition without human detection: persons are still needed (Re-ID crops, face matching).
        return module == "human_detection" and any(self._watcher.allows(m) for m in PERSON_CONSUMERS)

    def detect(self, frame: Frame) -> list[Detection]:
        self._watcher.refresh()
        self._watcher.count_frame()
        detections: list[Detection] = []
        for index, part in enumerate(self._parts):
            if not any(self._watcher.allows(module) for module in self._served[index]):
                self.skipped[index] += 1
                if not self._idle[index]:
                    self._idle[index] = True
                    reset = getattr(part, "reset", None)
                    if callable(reset):
                        reset()  # e.g. the fight classifier's clip buffer: no stale frames when switched back on
                continue
            self._idle[index] = False
            detections += [d for d in part.detect(frame) if self._keeps(d.label)]
        return detections

    def close(self) -> None:
        self._inner.close()


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=target.parent, prefix=".overlay-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class IdentitySource(Protocol):
    """Known / Unknown recognition (``face.face_verifier.MemberRecognizer``)."""

    def active(self) -> bool: ...

    def identity(self, camera_id: UUID, track_id: int) -> tuple[str, UUID | None] | None:
        """KNOWN / UNKNOWN / UNDETERMINED and the matched member's internal ID; None when not checked yet."""
        ...


class OverlayWriter:
    """``TrackObserver``: the newest detections for the Live page's overlay."""

    def __init__(self, storage_root: Path, watcher: AiConfigWatcher, identities: IdentitySource | None = None) -> None:
        self._root = storage_root
        self._watcher = watcher
        self._identities = identities
        self.written = 0

    def _shown(self, label: str) -> bool:
        module = module_of(label)
        if label.lower() in RESTRICTED_LABELS:
            return False  # the restricted-area event repeats a person box that is drawn already
        if module == "human_detection":
            # Persons are drawn with human detection, or with their Known / Unknown label while recognition runs.
            return self._watcher.allows(module) or self._recognising()
        return self._watcher.allows(module)

    def _recognising(self) -> bool:
        return self._identities is not None and self._identities.active() and self._watcher.allows("face_recognition")

    def _path(self, camera_id: UUID) -> Path | None:
        config = self._watcher.config
        if config is None:
            return None
        return self._root / "live" / str(config.organization_id) / str(config.campus_id) / str(camera_id) / "overlay.json"

    def observe(self, frame: Frame, tracks: Sequence[Track]) -> None:
        path = self._path(frame.camera_id)
        if path is None:
            return
        height, width = frame.image.shape[:2]
        detections: list[dict[str, Any]] = []
        recognising = self._recognising()
        for track in tracks:
            if not self._shown(track.detection.label):
                continue  # e.g. persons detected only for Re-ID crops while human detection is off
            box = track.detection.box
            item: dict[str, Any] = {
                "label": track.detection.label,
                "confidence": round(track.detection.confidence, 4),
                "box": [
                    round(max(0.0, box.x1 / width), 4),
                    round(max(0.0, box.y1 / height), 4),
                    round(min(1.0, box.x2 / width), 4),
                    round(min(1.0, box.y2 / height), 4),
                ],
                "track_id": track.track_id if track.confirmed else None,
                "module": module_of(track.detection.label),
            }
            person_track = module_of(track.detection.label) == "human_detection"
            if recognising and self._identities is not None and person_track and track.track_id is not None:
                found = self._identities.identity(frame.camera_id, track.track_id)
                status, person = found if found is not None else ("UNDETERMINED", None)
                item["identity"] = status
                if status == "KNOWN" and person is not None:
                    item["personnel_id"] = str(person)
            detections.append(item)
        body = {
            "camera_id": str(frame.camera_id),
            "captured_at": frame.timestamp.isoformat(),
            "frame_width": int(width),
            "frame_height": int(height),
            "modules": sorted(self._watcher.config.modules) if self._watcher.config else [],
            "detections": detections,
        }
        _atomic_write(path, json.dumps(body).encode("utf-8"))
        self.written += 1


class HttpObservationSink:
    """Re-ID observations to the Core API. Needs observations that carry their vector and crop."""

    wants_media = True

    def __init__(self, client: httpx.Client, token: str, model_version: str) -> None:
        self._client = client
        self._token = token
        self._model = model_version
        self.sent = 0
        self.refused = 0
        self.failed = 0

    def record(self, observation: Any) -> None:
        if observation.embedding is None:
            return
        body = {
            "camera_id": str(observation.camera_id),
            "track_id": observation.track_id,
            "observed_at": observation.observed_at.isoformat(),
            "embedding": [round(float(v), 7) for v in observation.embedding],
            "model_version": self._model,
            "quality": observation.quality,
            "crop_jpeg_base64": base64.b64encode(observation.crop_jpeg).decode() if observation.crop_jpeg else None,
        }
        try:
            response = self._client.post(
                "/api/v1/internal/reid/observations", json=body, headers={"X-Service-Token": self._token}
            )
        except httpx.HTTPError as error:
            self.failed += 1
            logger.warning("Re-ID observation not delivered: %s", type(error).__name__)
            return
        if response.status_code == 201:
            self.sent += 1
        elif response.status_code == 409:
            self.refused += 1  # Re-ID is switched off for this camera
        else:
            self.failed += 1
            logger.warning("Re-ID observation refused: %s", response.status_code)

    def close(self) -> None:
        return None
