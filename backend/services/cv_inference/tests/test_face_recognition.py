"""Known / Unknown recognition of campus members (decisions D-030, D-031), on CPU, without any trained model.

The face embedder runs ``tests/fixtures/face_dummy.onnx``, a generated graph that maps an image's mean colour
through a fixed matrix: two "faces" of the same colour match, different colours do not. The face detector runs
``tests/fixtures/yunet_dummy.onnx``, a generated graph with YuNet's twelve output heads that finds one frontal face
in any visible image (none in a black one). Matching itself is also checked on synthetic vectors. The Core API is
emulated with ``httpx.MockTransport``."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import cv2
import httpx
import numpy as np
import pytest

from src.detection_publisher import SinkResult
from src.detectors.base_detector import DetectorError
from src.face.face_detector import (
    ARCFACE_TEMPLATE,
    FaceAnalyzer,
    FaceBox,
    FaceQuality,
    YuNetFaceDetector,
    align_face,
    similarity_transform,
)
from src.face.face_verifier import (
    KNOWN,
    UNDETERMINED,
    UNKNOWN,
    FaceOnnxEmbedder,
    MemberGallery,
    MemberGallerySync,
    MemberRecognizer,
    face_search_region,
)
from src.model_loader import ModelLoadError
from src.pipeline import Pipeline
from src.rules import EventRules, RuleConfig
from src.runtime import (
    AiConfigWatcher,
    GatedDetector,
    OverlayWriter,
    module_of,
    modules_served,
)
from src.schemas import AlertType, BoundingBox, Detection, Frame, ModelInfo, Track

FIXTURES = Path(__file__).parent / "fixtures"
FACE = FIXTURES / "face_dummy.manifest.json"
YUNET = FIXTURES / "yunet_dummy.manifest.json"
TOKEN = "service-token"
RED, GREEN, BLUE = (0, 0, 255), (0, 255, 0), (255, 0, 0)  # BGR
START = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


def picture(colour: tuple[int, int, int], size: int = 40) -> np.ndarray:
    return np.full((size, size, 3), colour, np.uint8)


def analyzer() -> FaceAnalyzer:
    return FaceAnalyzer(YuNetFaceDetector(YUNET), FaceOnnxEmbedder(FACE), FaceQuality(min_face_pixels=40))


def jpeg(colour: tuple[int, int, int], size: int = 120) -> bytes:
    ok, data = cv2.imencode(".png", picture(colour, size))  # lossless, so the colour is exact
    assert ok
    return data.tobytes()


def unit(*values: float) -> np.ndarray:
    vector = np.asarray(values, np.float32)
    return vector / np.linalg.norm(vector)


# --- Embedder ------------------------------------------------------------------------------------------------------


def test_the_face_embedder_gives_unit_vectors_and_same_colours_match() -> None:
    embedder = FaceOnnxEmbedder(FACE)
    assert embedder.dimension == 128 and embedder.match_threshold == 0.9
    red, red_again, green = (embedder.embed(picture(c, s)) for c, s in ((RED, 40), (RED, 90), (GREEN, 40)))
    assert abs(float(np.linalg.norm(red)) - 1.0) < 1e-5
    assert float(red @ red_again) > 0.99 and float(red @ green) < 0.5
    with pytest.raises(DetectorError):
        embedder.embed(np.zeros((1, 1, 3), np.uint8))
    embedder.close()


def test_a_model_for_another_task_is_refused() -> None:
    with pytest.raises(ModelLoadError, match="not face_embedding"):
        FaceOnnxEmbedder(FIXTURES / "reid_dummy.manifest.json")


# --- Matching on synthetic vectors --------------------------------------------------------------------------------


def test_matching_needs_the_threshold_and_a_clear_margin() -> None:
    ayesha, yaseen = uuid4(), uuid4()
    gallery = MemberGallery(threshold=0.8, margin=0.05)
    assert gallery.match(unit(1, 0, 0)).identity == UNKNOWN  # nobody enrolled
    gallery.put(ayesha, unit(1, 0, 0), "v1")
    gallery.put(yaseen, unit(0, 1, 0), "v1")
    found = gallery.match(unit(0.95, 0.1, 0))
    assert found.identity == KNOWN and found.personnel_id == ayesha and found.score > 0.9
    assert gallery.match(unit(0.5, 0.5, 0.7)).identity == UNKNOWN  # below the threshold: never guessed
    gallery.put(uuid4(), unit(0.99, 0.02, 0), "v1")  # a look-alike of Ayesha
    assert gallery.match(unit(1, 0.01, 0)).identity == UNKNOWN  # two members too close to tell apart
    gallery.keep_only({yaseen})
    assert list(gallery.vectors) == [yaseen]


def test_the_face_is_searched_in_the_top_of_the_person_box() -> None:
    region = face_search_region(BoundingBox(100, 50, 200, 350), 640, 480)
    assert region == BoundingBox(90, 35, 210, 185)
    assert face_search_region(BoundingBox(0, 0, 1, 2), 640, 480) is None


# --- Face detection, quality and alignment -------------------------------------------------------------------------


def test_the_yunet_heads_are_decoded_like_opencvs_face_detector() -> None:
    detector = YuNetFaceDetector(YUNET)
    assert detector.score_threshold == 0.8 and detector.nms_iou == 0.3
    image = np.zeros((80, 72, 3), np.uint8)
    image[8:80, 6:66] = GREEN
    (face,) = detector.detect(image)  # 72 × 80 → scale 0.4 into the 32 × 32 input, top-left
    box = face.box
    assert face.score == 1.0 and [box.x1, box.y1, box.x2, box.y2] == pytest.approx([15.0, 10.0, 65.0, 70.0])
    assert face.landmarks.tolist() == [[30.0, 32.5], [50.0, 32.5], [40.0, 42.5], [32.5, 52.5], [47.5, 52.5]]
    assert detector.detect(np.zeros((80, 72, 3), np.uint8)) == []  # nothing visible: no face
    with pytest.raises(ModelLoadError, match="not face_detection"):
        YuNetFaceDetector(FACE)


def test_alignment_maps_the_landmarks_onto_the_arcface_template() -> None:
    template = ARCFACE_TEMPLATE
    angle, scale = np.deg2rad(20), 1.7
    rotation = np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
    observed = (template @ rotation.T) * scale + np.array([40.0, -10.0])
    matrix = similarity_transform(observed, template)
    mapped = observed @ matrix[:, :2].T + matrix[:, 2]
    assert np.allclose(mapped, template, atol=1e-6)  # a rotated, scaled, shifted face is undone exactly
    image = np.zeros((200, 200, 3), np.uint8)
    cv2.circle(image, tuple(int(v) for v in observed[2]), 3, (255, 255, 255), -1)  # the nose
    aligned = align_face(image, observed, (112, 112))
    y, x = np.unravel_index(int(aligned[:, :, 0].argmax()), aligned.shape[:2])
    assert abs(x - template[2, 0]) <= 2 and abs(y - template[2, 1]) <= 2  # the nose lands on the template's nose


def test_only_large_frontal_faces_are_usable() -> None:
    quality = FaceQuality(min_face_pixels=40)
    frontal = np.array([[30, 32], [50, 32], [40, 42], [32, 52], [48, 52]], np.float64)
    assert quality.usable(FaceBox(BoundingBox(15, 10, 65, 70), 0.95, frontal))
    assert not quality.usable(FaceBox(BoundingBox(15, 10, 45, 40), 0.95, frontal / 2))  # 30 px: too small
    profile = frontal.copy()
    profile[2, 0] = 56  # the nose outside the eyes: turned away
    assert not quality.usable(FaceBox(BoundingBox(15, 10, 65, 70), 0.95, profile))
    squeezed = frontal.copy()
    squeezed[1, 0] = 36  # eyes 6 px apart on a 50 px face
    assert not quality.usable(FaceBox(BoundingBox(15, 10, 65, 70), 0.95, squeezed))


def test_enrolment_and_live_frames_use_the_same_face_path() -> None:
    faces = analyzer()
    photo = picture(RED, 120)
    live = np.zeros((80, 72, 3), np.uint8)
    live[8:80, 6:66] = RED
    enrolled, seen = faces.embed(photo), faces.embed(live)
    assert enrolled is not None and seen is not None and float(enrolled @ seen) > 0.99
    assert faces.embed(picture(RED, 40)) is None  # the face is only 25 px there: no usable face
    assert faces.embed(np.zeros((120, 120, 3), np.uint8)) is None  # no face at all


# --- Gallery sync with the Core API --------------------------------------------------------------------------------


def core_api(
    members: dict[UUID, tuple[str, bytes]], seen: list[str], *, restricted: bool = False, status: int = 200
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Service-Token"] == TOKEN
        seen.append(request.url.path)
        if request.url.path.endswith("/ai-config"):
            return httpx.Response(
                200,
                json={"camera_id": str(uuid4()), "organization_id": str(uuid4()), "campus_id": str(uuid4()),
                      "modules": ["face_recognition"], "confidence_threshold": 0.5},
            )  # fmt: skip
        if request.url.path.endswith("/ai-status"):
            return httpx.Response(204)
        if request.url.path.endswith("/member-gallery"):
            if status != 200:
                return httpx.Response(status, json={"code": "FACE_RECOGNITION_DISABLED"})
            return httpx.Response(
                200,
                json={"organization_id": str(uuid4()), "campus_id": str(uuid4()), "restricted_area": restricted,
                      "members": [{"personnel_id": str(p), "photo_version": v} for p, (v, _) in members.items()]},
            )  # fmt: skip
        person = UUID(request.url.path.split("/")[-2])
        return httpx.Response(200, content=members[person][1], headers={"content-type": "image/png"})

    return handler


def sync_for(handler: Callable[[httpx.Request], httpx.Response], camera: UUID) -> MemberGallerySync:
    client = httpx.Client(base_url="http://core-api", transport=httpx.MockTransport(handler))
    return MemberGallerySync(camera, client, TOKEN, analyzer(), MemberGallery(threshold=0.9))


def test_the_gallery_follows_the_campus_members_and_their_photos() -> None:
    camera, ayesha, yaseen = uuid4(), uuid4(), uuid4()
    members = {ayesha: ("a1", jpeg(RED)), yaseen: ("y1", jpeg(GREEN))}
    seen: list[str] = []
    sync = sync_for(core_api(members, seen), camera)
    sync.refresh(force=True)
    assert sync.enabled and set(sync.gallery.vectors) == {ayesha, yaseen}
    assert seen[0] == f"/api/v1/internal/cameras/{camera}/member-gallery" and len(seen) == 3
    seen.clear()
    sync.refresh(force=True)
    assert len(seen) == 1  # unchanged photos are not fetched again
    members[yaseen] = ("y2", jpeg(BLUE))  # a new photo
    del members[ayesha]  # removed: no longer recognised
    sync.refresh(force=True)
    assert list(sync.gallery.vectors) == [yaseen] and sync.gallery.versions[yaseen] == "y2"


def test_face_recognition_off_for_the_camera_empties_the_gallery() -> None:
    camera = uuid4()
    sync = sync_for(core_api({uuid4(): ("v", jpeg(RED))}, []), camera)
    sync.refresh(force=True)
    assert sync.gallery.vectors
    sync._client = httpx.Client(  # type: ignore[attr-defined]
        base_url="http://core-api", transport=httpx.MockTransport(core_api({}, [], status=409))
    )
    sync.refresh(force=True)
    assert not sync.enabled and not sync.gallery.vectors


# --- Recognizer, overlay and restricted-area events ---------------------------------------------------------------


def scene(camera: UUID, index: int, colours: list[tuple[int, int, int]]) -> tuple[Frame, list[Track]]:
    """People side by side, each a coloured box (the 'face' is the top of it)."""
    image = np.zeros((200, 100 * len(colours), 3), np.uint8)
    tracks = []
    for n, colour in enumerate(colours):
        image[20:180, n * 100 + 20 : n * 100 + 80] = colour
        box = BoundingBox(n * 100 + 20, 20, n * 100 + 80, 180)
        tracks.append(Track(n + 1, Detection("person", 0.9, box), 3, 0, camera, True))
    frame = Frame(camera, "spool:test", index, START + timedelta(seconds=index / 5), image)
    return frame, tracks


def recognizer_for(camera: UUID, members: dict[UUID, tuple[str, bytes]], *, restricted: bool = False):  # type: ignore[no-untyped-def]
    handler = core_api(members, [], restricted=restricted)
    client = httpx.Client(base_url="http://core-api", transport=httpx.MockTransport(handler))
    watcher = AiConfigWatcher(camera, client, TOKEN)
    watcher.refresh(force=True)
    faces = analyzer()
    sync = MemberGallerySync(camera, client, TOKEN, faces, MemberGallery(threshold=0.9))
    return watcher, MemberRecognizer(faces, sync, allowed=lambda: watcher.allows("face_recognition"))


def test_known_members_get_their_id_and_others_are_unknown_on_the_overlay(tmp_path: Path) -> None:
    camera, yaseen = uuid4(), uuid4()
    watcher, recognizer = recognizer_for(camera, {yaseen: ("v1", jpeg(GREEN))})
    frame, tracks = scene(camera, 1, [GREEN, RED])
    annotated = recognizer.annotate(frame, tracks)
    assert annotated == tracks  # no restricted area: nothing is added
    assert recognizer.identity(camera, 1) == (KNOWN, yaseen) and recognizer.identity(camera, 2) == (UNKNOWN, None)
    writer = OverlayWriter(tmp_path, watcher, identities=recognizer)
    writer.observe(frame, annotated)
    config = watcher.config
    assert config is not None
    body = json.loads(
        (tmp_path / "live" / str(config.organization_id) / str(config.campus_id) / str(camera) / "overlay.json").read_text()
    )
    people = [(d["identity"], d.get("personnel_id")) for d in body["detections"]]
    # Person boxes are drawn for recognition even though human detection itself is off for this camera.
    assert people == [(KNOWN, str(yaseen)), (UNKNOWN, None)]
    assert all("full_name" not in d for d in body["detections"])  # the overlay never carries personal details


def test_an_unknown_person_in_a_restricted_area_raises_a_restricted_area_event() -> None:
    camera = uuid4()
    _, recognizer = recognizer_for(camera, {uuid4(): ("v1", jpeg(GREEN))}, restricted=True)
    rules = EventRules(
        RuleConfig(class_map={"restricted_area": AlertType.RESTRICTED_AREA}, min_consecutive_frames=3, cooldown_seconds=5),
        model_name="test",
    )
    events = []
    for index in range(4):
        frame, tracks = scene(camera, index, [GREEN, RED])  # the member and a stranger
        annotated = recognizer.annotate(frame, tracks)
        assert [t.detection.label for t in annotated] == ["person", "person", "restricted_area"]
        assert annotated[2].track_id == 2  # the stranger only, never the enrolled member
        events += rules.process(frame, annotated)
    assert [e.alert_type for e in events] == [AlertType.RESTRICTED_AREA]
    assert module_of("restricted_area") == "face_recognition"


def test_nothing_is_recognised_while_face_recognition_is_off() -> None:
    camera = uuid4()
    allowed = {"on": False}
    handler = core_api({uuid4(): ("v1", jpeg(GREEN))}, [], restricted=True)
    client = httpx.Client(base_url="http://core-api", transport=httpx.MockTransport(handler))
    faces = analyzer()
    sync = MemberGallerySync(camera, client, TOKEN, faces, MemberGallery(threshold=0.9))
    recognizer = MemberRecognizer(faces, sync, allowed=lambda: allowed["on"])
    frame, tracks = scene(camera, 0, [RED])
    assert recognizer.annotate(frame, tracks) == tracks and recognizer.embeddings == 0
    assert not recognizer.active()
    allowed["on"] = True
    assert len(recognizer.annotate(frame, tracks)) == 2 and recognizer.active()


class PersonOnly:
    info = ModelInfo("person", "1", ("person",))

    def detect(self, frame: Frame) -> list[Detection]:
        return [Detection("person", 0.9, BoundingBox(20, 20, 80, 180))]

    def close(self) -> None:
        pass


def test_persons_are_detected_for_recognition_even_with_human_detection_off() -> None:
    camera = uuid4()
    watcher, _ = recognizer_for(camera, {})
    assert "face_recognition" in modules_served(PersonOnly())  # type: ignore[arg-type]
    gated = GatedDetector(PersonOnly(), watcher)  # type: ignore[arg-type]
    frame, _ = scene(camera, 0, [RED])
    assert [d.label for d in gated.detect(frame)] == ["person"]


class Source:
    def __init__(self, frames: list[Frame]) -> None:
        self._frames = frames

    def frames(self):  # type: ignore[no-untyped-def]
        yield from self._frames

    def close(self) -> None:
        pass


class Tracker:
    def __init__(self, tracks: dict[int, list[Track]]) -> None:
        self._tracks = tracks

    def update(self, camera_id: UUID, index: int, detections: list[Detection]) -> list[Track]:
        return self._tracks[index]


class Sink:
    def __init__(self) -> None:
        self.events: list = []  # type: ignore[type-arg]

    def send(self, event):  # type: ignore[no-untyped-def]
        self.events.append(event)
        return SinkResult(event.detection_id, uuid4(), "CREATED", 1)


def test_the_pipeline_runs_the_recognizer_between_tracking_and_the_rules() -> None:
    camera = uuid4()
    _, recognizer = recognizer_for(camera, {}, restricted=True)  # nobody enrolled: everyone is UNKNOWN
    frames, tracks = [], {}
    for index in range(3):
        frame, found = scene(camera, index, [BLUE])
        frames.append(frame)
        tracks[index] = found
    sink = Sink()
    rules = EventRules(
        RuleConfig(class_map={"restricted_area": AlertType.RESTRICTED_AREA}, min_consecutive_frames=3), model_name="t"
    )
    report = Pipeline(Source(frames), PersonOnly(), Tracker(tracks), rules, sink, annotator=recognizer).run()  # type: ignore[arg-type]
    assert report.stopped_reason is None
    assert [e.alert_type for e in sink.events] == [AlertType.RESTRICTED_AREA] and sink.events[0].track_id == 1


def test_a_photo_without_a_usable_face_is_not_enrolled() -> None:
    camera, ayesha, yaseen = uuid4(), uuid4(), uuid4()
    members = {ayesha: ("a1", jpeg(RED)), yaseen: ("y1", jpeg(GREEN, size=40))}  # Yaseen's face is 25 px
    sync = sync_for(core_api(members, []), camera)
    sync.refresh(force=True)
    assert set(sync.gallery.vectors) == {ayesha} and sync.photos_without_face == 1 and sync.photos_skipped == 1


def dark_scene(camera: UUID, index: int) -> tuple[Frame, list[Track]]:
    """A person box with nothing visible in it (no face can be found)."""
    image = np.zeros((200, 100, 3), np.uint8)
    track = Track(1, Detection("person", 0.9, BoundingBox(20, 20, 80, 180)), 3, 0, camera, True)
    return Frame(camera, "spool:test", index, START + timedelta(seconds=index / 5), image), [track]


def test_no_usable_face_is_undetermined_and_never_raises_a_restricted_area_alert(tmp_path: Path) -> None:
    camera = uuid4()
    watcher, recognizer = recognizer_for(camera, {uuid4(): ("v1", jpeg(GREEN))}, restricted=True)
    rules = EventRules(
        RuleConfig(class_map={"restricted_area": AlertType.RESTRICTED_AREA}, min_consecutive_frames=3), model_name="t"
    )
    events = []
    for index in range(5):
        frame, tracks = dark_scene(camera, index)
        annotated = recognizer.annotate(frame, tracks)
        assert [t.detection.label for t in annotated] == ["person"]  # no restricted_area detection
        events += rules.process(frame, annotated)
    assert events == [] and recognizer.identity(camera, 1) == (UNDETERMINED, None) and recognizer.undetermined >= 1
    writer = OverlayWriter(tmp_path, watcher, identities=recognizer)
    writer.observe(frame, annotated)
    config = watcher.config
    assert config is not None
    path = tmp_path / "live" / str(config.organization_id) / str(config.campus_id) / str(camera) / "overlay.json"
    assert [d["identity"] for d in json.loads(path.read_text())["detections"]] == [UNDETERMINED]


def test_a_track_keeps_its_last_determined_identity_when_the_face_turns_away() -> None:
    camera, yaseen = uuid4(), uuid4()
    _, recognizer = recognizer_for(camera, {yaseen: ("v1", jpeg(GREEN))})
    frame, tracks = scene(camera, 0, [GREEN])
    recognizer.annotate(frame, tracks)
    assert recognizer.identity(camera, 1) == (KNOWN, yaseen)
    dark, dark_tracks = dark_scene(camera, 10)  # 10 frames later, no usable face
    recognizer.annotate(dark, dark_tracks)
    assert recognizer.identity(camera, 1) == (KNOWN, yaseen) and recognizer.undetermined == 1


def test_a_face_model_without_a_calibrated_match_threshold_is_refused(tmp_path: Path) -> None:
    manifest = json.loads(FACE.read_text())
    manifest["thresholds"] = {}
    (tmp_path / "face.manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "face_dummy.onnx").write_bytes((FIXTURES / "face_dummy.onnx").read_bytes())
    with pytest.raises(DetectorError, match="match threshold"):
        FaceOnnxEmbedder(tmp_path / "face.manifest.json")
