"""Pipeline settings, from environment variables with the ``CV_`` prefix (or a ``.env`` file).
Nothing operational is hard-coded in the pipeline itself.

    CV_API_BASE_URL                  Core API, e.g. http://127.0.0.1:8000
    CV_DETECTION_INGEST_TOKEN        the same secret as Core API's DETECTION_INGEST_TOKEN
    CV_SAMPLE_FPS                    frames analysed per second of video (default 5, CPU-friendly)
    CV_CLASS_MAP                     JSON {"model label": "WEAPON" | "FIGHT_VIOLENCE" | "RESTRICTED_AREA"}
    CV_CLASS_THRESHOLDS              JSON {"model label": 0.0–1.0}, over the models' calibrated thresholds (weapon
                                     score_<label>, fight violence_probability); CV_DEFAULT_THRESHOLD (or the
                                     camera's confidence threshold from the Core API) for uncalibrated labels
    CV_MIN_CONSECUTIVE_FRAMES        sampled frames in a row before an event (default 3)
    CV_COOLDOWN_SECONDS              at most one event per this many seconds per camera and type (10)
    CV_BACKEND_DEDUP_SECONDS         Core API's ALERT_DEDUP_SECONDS (60); the cooldown must be shorter
    CV_HUMAN_MODEL_SPEC              metadata file of the YOLOX-Tiny person model (weights/yolox_tiny.model.json): the
                                     default, and the fallback when CV_HUMAN_MANIFEST cannot be loaded
    CV_HUMAN_MANIFEST                optional: a fine-tuned YOLO11 person model (ONNX + manifest from ml_training,
                                     e.g. weights/human-yolo11n.manifest.json); its calibrated threshold is used
    CV_HUMAN_SCORE_THRESHOLD         override of the person threshold (default: YOLOX 0.35, YOLO11 the manifest's);
                                     CV_HUMAN_NMS_IOU (default: YOLOX 0.45, YOLO11 the manifest's nms_iou)
    CV_DEVICE                        cpu (default) | cuda | tensorrt | auto (TensorRT → CUDA → CPU); a missing provider is an error
    CV_TRACKER                       auto (ByteTrack for real models, IoU for the synthetic one) | iou | bytetrack

Module switches (``--detector auto`` builds the pipeline from them):
    CV_ENABLE_HUMAN_TRACKING         person detection + tracking (default true; required by Re-ID)
    CV_ENABLE_WEAPON_DETECTION       weapon detector (CV_WEAPON_MANIFEST, CV_WEAPON_DEFAULT_THRESHOLD, CV_WEAPON_NMS_IOU)
    CV_ENABLE_FIGHT_DETECTION        clip classifier (CV_FIGHT_MANIFEST, CV_FIGHT_INFER_EVERY, CV_FIGHT_MIN_REPORT_PROBABILITY)
                                     false-alarm hardening, on by default when fight detection runs:
      CV_FIGHT_MIN_PERSONS           persons needed in the scene for a fight alert (2; 0 = no count check)
      CV_FIGHT_REQUIRE_PROXIMITY     two of them close together or overlapping (true)
      CV_FIGHT_MAX_PAIR_DISTANCE_RATIO   "close": centre distance / frame diagonal (0.35)
      CV_FIGHT_PERSON_MEMORY_SECONDS person evidence kept this long, so a flickering box is tolerated (4.0)
                                     (the person gate needs CV_ENABLE_HUMAN_TRACKING; without it, or on a camera
                                     where human detection is off, fight alerts are let through with a warning)
      CV_FIGHT_CONFIRM_K / _N        an episode needs K of the last N clip inferences over the threshold (3 / 4)
      CV_FIGHT_EXIT_THRESHOLD_RATIO  an active episode continues while the score stays >= threshold x ratio (0.80)
      CV_FIGHT_QUALITY_GUARD_ENABLED skip dark / blank / frozen clips (true): CV_FIGHT_QUALITY_MIN_LUMA (12),
                                     CV_FIGHT_QUALITY_MIN_STD (4.0), CV_FIGHT_QUALITY_MIN_MOTION (0.5)
    CV_ENABLE_REID                   cross-camera Re-ID observer (CV_REID_MANIFEST, CV_REID_WINDOW_SECONDS, CV_REID_EVERY_N_FRAMES,
                                     CV_REID_LIKELY_THRESHOLD / CV_REID_UNCERTAIN_THRESHOLD override the manifest's calibrated bands,
                                     CV_REID_OBSERVATIONS_PATH: JSONL file for the observations when CV_REID_SINK=file)
    CV_REID_SINK                     file (default) | core_api: send Re-ID observations to POST /internal/reid/observations
    CV_REID_MATCH_MARGIN             LIKELY_MATCH needs no different-looking rival within this similarity (default 0.05)
    CV_REID_MIN_TRACK_CROPS          crops a track needs before LIKELY_MATCH (default 3; fewer = at most UNCERTAIN)
    CV_REID_ID_SWITCH_MIN_COSINE     a crop less similar than this to its track's mean is rejected (default 0.40)
    CV_REID_EMIT_INTERVAL_SECONDS    an observation per track at most this often, plus band rises and better crops (10)
    CV_REID_MIN_CROP_WIDTH / _HEIGHT smallest person crop that is re-identified (default 48 x 96 pixels)
    CV_REID_MIN_SHARPNESS, CV_REID_MIN_LUMA / CV_REID_MAX_LUMA (18 / 245), CV_REID_MAX_COVERED (occlusion, 0.45)
    CV_ENABLE_FACE_RECOGNITION       Known / Unknown recognition of campus members (D-030; needs human tracking and
                                     CV_SERVICE_TOKEN): CV_FACE_MANIFEST (embedding model), CV_FACE_DETECTOR_MANIFEST
                                     (YuNet face detector), CV_FACE_MATCH_THRESHOLD (overrides the manifest's "match"),
                                     CV_FACE_MATCH_MARGIN, CV_FACE_EVERY_N_FRAMES, CV_FACE_MIN_PIXELS (smallest usable
                                     face, default 40), CV_FACE_DETECTOR_SCORE (overrides the detector's "score")
    CV_SERVICE_TOKEN                 the Core API's INTERNAL_SERVICE_TOKEN: AI configuration, worker status, Re-ID intake,
                                     camera scope for --storage-root (decision D-024)
    CV_AI_CONFIG_POLL_SECONDS        how often the camera's effective AI modules are re-read (default 30)
    CV_CONFIG_FILE                   optional YAML with the same keys (without the CV_ prefix); environment variables win
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.rules import PersonGate, RuleConfig
from src.schemas import AlertType


class PipelineSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CV_", env_file=".env", extra="ignore")

    api_base_url: str = "http://127.0.0.1:8000"
    detection_ingest_token: SecretStr = SecretStr("")
    request_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_backoff_seconds: float = Field(default=0.5, ge=0, le=30)

    sample_fps: float = Field(default=5.0, gt=0, le=60)
    max_decode_failures: int = Field(default=5, ge=0)
    # Decision D-032: the alert's detector snapshot (one JPEG per emitted event, written only with --storage-root).
    snapshot_jpeg_quality: int = Field(default=80, ge=30, le=95)
    snapshot_max_side: int = Field(default=1280, ge=160, le=4096)

    class_map: dict[str, AlertType] = Field(
        default_factory=lambda: {
            "weapon": AlertType.WEAPON,
            "handgun": AlertType.WEAPON,
            "pistol": AlertType.WEAPON,
            "rifle": AlertType.WEAPON,
            "knife": AlertType.WEAPON,
            "fight_violence": AlertType.FIGHT_VIOLENCE,
            # Emitted only by Known / Unknown recognition: an UNKNOWN person in a restricted area (D-030).
            "restricted_area": AlertType.RESTRICTED_AREA,
        }
    )
    class_thresholds: dict[str, float] = Field(default_factory=dict)
    default_threshold: float = Field(default=0.5, ge=0, le=1)
    min_consecutive_frames: int = Field(default=3, ge=1, le=100)
    cooldown_seconds: float = Field(default=10.0, ge=0)
    reset_after_missing_frames: int = Field(default=2, ge=0, le=100)
    backend_dedup_seconds: float = Field(default=60.0, ge=0)

    tracker: Literal["auto", "iou", "bytetrack"] = "auto"
    tracker_iou_threshold: float = Field(default=0.3, gt=0, le=1)
    tracker_max_missed_frames: int = Field(default=10, ge=0)
    bytetrack_high_threshold: float = Field(default=0.5, ge=0, le=1)
    bytetrack_low_threshold: float = Field(default=0.1, ge=0, le=1)
    bytetrack_new_track_threshold: float = Field(default=0.6, ge=0, le=1)
    bytetrack_max_lost_frames: int = Field(default=30, ge=0)  # sampled frames (6 s at 5 fps)

    human_model_spec: Path = Path("weights/yolox_tiny.model.json")
    human_manifest: Path | None = None
    human_score_threshold: float | None = Field(default=None, gt=0, lt=1)
    human_nms_iou: float | None = Field(default=None, gt=0, le=1)
    device: Literal["cpu", "cuda", "tensorrt", "auto"] = "cpu"

    # Module switches and the trained models (ONNX + manifest, from ml_training/export)
    enable_human_tracking: bool = True
    enable_weapon_detection: bool = False
    weapon_manifest: Path = Path("weights/weapon-yolo11m.manifest.json")
    weapon_default_threshold: float = Field(default=0.4, gt=0, lt=1)
    weapon_class_thresholds: dict[str, float] = Field(default_factory=dict)  # overrides the manifest's calibrated values
    weapon_nms_iou: float | None = Field(default=None, gt=0, le=1)
    enable_fight_detection: bool = False
    fight_manifest: Path = Path("weights/fight-swin3d-t.manifest.json")
    fight_infer_every: int = Field(default=4, ge=1, le=64)
    fight_min_report_probability: float = Field(default=0.05, ge=0, le=1)
    fight_min_persons: int = Field(default=2, ge=0, le=50)
    fight_require_proximity: bool = True
    fight_max_pair_distance_ratio: float = Field(default=0.35, gt=0, le=1.5)
    fight_person_memory_seconds: float = Field(default=4.0, ge=0, le=60)
    fight_confirm_k: int = Field(default=3, ge=1, le=32)
    fight_confirm_n: int = Field(default=4, ge=1, le=32)
    fight_exit_threshold_ratio: float = Field(default=0.80, gt=0, le=1)
    fight_quality_guard_enabled: bool = True
    fight_quality_min_luma: float = Field(default=12.0, ge=0, le=255)
    fight_quality_min_std: float = Field(default=4.0, ge=0, le=128)
    fight_quality_min_motion: float = Field(default=0.5, ge=0, le=255)
    enable_reid: bool = False
    reid_manifest: Path = Path("weights/reid-r50ibn.manifest.json")
    reid_window_seconds: float = Field(default=600.0, gt=0)
    reid_every_n_frames: int = Field(default=5, ge=1, le=100)
    reid_top_k: int = Field(default=5, ge=1, le=50)
    reid_likely_threshold: float | None = Field(default=None, ge=-1, le=1)
    reid_uncertain_threshold: float | None = Field(default=None, ge=-1, le=1)
    reid_observations_path: Path | None = None
    reid_use_faiss: bool = True
    # Decision D-031 hardening: false-match guards and CCTV crop quality (see src/reid/reid_extractor.py)
    reid_match_margin: float = Field(default=0.05, ge=0, le=1)  # LIKELY needs no different-looking rival this close
    reid_min_track_crops: int = Field(default=3, ge=1, le=100)  # crops a track needs before a LIKELY_MATCH
    reid_id_switch_min_cosine: float = Field(default=0.40, ge=-1, le=1)  # crops less similar to the track are rejected
    reid_emit_interval_seconds: float = Field(default=10.0, ge=0, le=3600)  # 0 = record every embedding
    reid_min_crop_width: int = Field(default=48, ge=8, le=1024)
    reid_min_crop_height: int = Field(default=96, ge=16, le=2048)
    reid_min_sharpness: float = Field(default=20.0, ge=0)
    reid_min_luma: float = Field(default=18.0, ge=0, le=255)
    reid_max_luma: float = Field(default=245.0, ge=0, le=255)
    reid_max_covered: float = Field(default=0.45, ge=0, le=1)
    # Decision D-024: the camera's AI configuration and Person Search intake in the Core API.
    service_token: SecretStr = SecretStr("")  # CV_SERVICE_TOKEN = the Core API's INTERNAL_SERVICE_TOKEN
    ai_config_poll_seconds: float = Field(default=30.0, ge=1, le=3600)
    reid_sink: Literal["file", "core_api"] = "file"
    # Decision D-030: Known / Unknown recognition of the campus's enrolled members.
    enable_face_recognition: bool = False
    face_manifest: Path = Path("weights/face-embedding.manifest.json")
    face_match_threshold: float | None = Field(default=None, ge=-1, le=1)
    face_match_margin: float = Field(default=0.05, ge=0, le=1)
    face_every_n_frames: int = Field(default=5, ge=1, le=100)
    face_detector_manifest: Path = Path("weights/face-detection-yunet.manifest.json")
    face_detector_score: float | None = Field(default=None, gt=0, lt=1)
    face_min_pixels: int = Field(default=40, ge=16, le=512)

    @model_validator(mode="after")
    def _cooldown_fits_backend_window(self) -> PipelineSettings:
        if self.backend_dedup_seconds and self.cooldown_seconds >= self.backend_dedup_seconds:
            raise ValueError(
                "CV_COOLDOWN_SECONDS must be shorter than the backend's ALERT_DEDUP_SECONDS "
                "(CV_BACKEND_DEDUP_SECONDS), or a continuing event would open a second alert."
            )
        return self

    @model_validator(mode="after")
    def _reid_needs_tracking_and_bands_in_order(self) -> PipelineSettings:
        if self.enable_reid and not self.enable_human_tracking:
            raise ValueError("CV_ENABLE_REID needs CV_ENABLE_HUMAN_TRACKING: Re-ID embeds tracked persons.")
        if self.reid_likely_threshold is not None and self.reid_uncertain_threshold is not None and self.reid_uncertain_threshold > self.reid_likely_threshold:
            raise ValueError("CV_REID_UNCERTAIN_THRESHOLD must not exceed CV_REID_LIKELY_THRESHOLD.")
        if self.reid_min_luma >= self.reid_max_luma:
            raise ValueError("CV_REID_MIN_LUMA must be below CV_REID_MAX_LUMA.")
        return self

    def reid_quality_filter_kwargs(self) -> dict[str, Any]:
        """``CropQualityFilter`` arguments from the CV_REID_* crop settings."""
        return {
            "min_width": self.reid_min_crop_width,
            "min_height": self.reid_min_crop_height,
            "min_sharpness": self.reid_min_sharpness,
            "min_luma": self.reid_min_luma,
            "max_luma": self.reid_max_luma,
            "max_covered": self.reid_max_covered,
        }

    @model_validator(mode="after")
    def _fight_vote_in_order(self) -> PipelineSettings:
        if self.fight_confirm_k > self.fight_confirm_n:
            raise ValueError("CV_FIGHT_CONFIRM_K must not exceed CV_FIGHT_CONFIRM_N.")
        return self

    def fight_adapter_kwargs(self) -> dict[str, Any]:
        """``TemporalDetectorAdapter`` hardening arguments from the CV_FIGHT_* settings."""
        from src.detectors.fight_detector import ClipQualityGuard

        guard = (
            ClipQualityGuard(
                min_mean_luma=self.fight_quality_min_luma,
                min_std=self.fight_quality_min_std,
                min_motion=self.fight_quality_min_motion,
            )
            if self.fight_quality_guard_enabled
            else None
        )
        return {
            "confirm_k": self.fight_confirm_k,
            "confirm_n": self.fight_confirm_n,
            "exit_threshold_ratio": self.fight_exit_threshold_ratio,
            "quality_guard": guard,
        }

    def fight_person_gate(self) -> PersonGate | None:
        """The rules' fight person gate, or None when CV_FIGHT_MIN_PERSONS=0 and CV_FIGHT_REQUIRE_PROXIMITY=false."""
        if self.fight_min_persons <= 0 and not self.fight_require_proximity:
            return None
        return PersonGate(
            min_persons=self.fight_min_persons,
            require_proximity=self.fight_require_proximity,
            max_pair_distance_ratio=self.fight_max_pair_distance_ratio,
            memory_seconds=self.fight_person_memory_seconds,
        )

    @model_validator(mode="after")
    def _recognition_needs_tracking(self) -> PipelineSettings:
        if self.enable_face_recognition and not self.enable_human_tracking:
            raise ValueError("CV_ENABLE_FACE_RECOGNITION needs CV_ENABLE_HUMAN_TRACKING: faces come from person boxes.")
        return self

    @classmethod
    def from_sources(cls, config_file: Path | str | None = None, **overrides: Any) -> PipelineSettings:
        """YAML file values (keys without the ``CV_`` prefix) under environment variables under
        explicit overrides. ``config_file`` defaults to ``CV_CONFIG_FILE``."""
        path = Path(config_file) if config_file else (Path(os.environ["CV_CONFIG_FILE"]) if os.environ.get("CV_CONFIG_FILE") else None)
        values: dict[str, Any] = {}
        if path is not None:
            with path.open(encoding="utf-8") as handle:
                loaded = yaml.safe_load(handle) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"{path} must contain a mapping of settings")
            values = {str(k).lower().removeprefix("cv_"): v for k, v in loaded.items()}
        env = {k[3:].lower(): v for k, v in os.environ.items() if k.startswith("CV_") and k != "CV_CONFIG_FILE"}
        for key in env:
            values.pop(key, None)  # the environment wins over the file; pydantic reads it itself
        return cls(**{**values, **overrides})

    def enabled_modules(self) -> list[str]:
        names = []
        if self.enable_human_tracking:
            names.append("human_tracking")
        if self.enable_weapon_detection:
            names.append("weapon_detection")
        if self.enable_fight_detection:
            names.append("fight_detection")
        if self.enable_reid:
            names.append("reid")
        if self.enable_face_recognition:
            names.append("face_recognition")
        return names

    def rule_config(
        self,
        calibrated: dict[str, float] | None = None,
        *,
        min_consecutive_by_label: dict[str, int] | None = None,
        person_gate: PersonGate | None = None,
    ) -> RuleConfig:
        """``calibrated``: the loaded models' thresholds (manifests); explicit ``CV_CLASS_THRESHOLDS`` win over them,
        ``CV_DEFAULT_THRESHOLD`` (or the camera's confidence threshold) applies to the other labels.
        ``min_consecutive_by_label`` (models that confirm by themselves) and ``person_gate`` (fights) are set by
        ``main.py``; left out, the rules behave as before."""
        return RuleConfig(
            class_map=dict(self.class_map),
            thresholds={**(calibrated or {}), **self.class_thresholds},
            default_threshold=self.default_threshold,
            min_consecutive_frames=self.min_consecutive_frames,
            cooldown_seconds=self.cooldown_seconds,
            reset_after_missing_frames=self.reset_after_missing_frames,
            min_consecutive_by_label=dict(min_consecutive_by_label or {}),
            person_gate=person_gate,
        )
