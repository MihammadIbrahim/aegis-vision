"""CAMERA citations carry the location-based Camera ID when there is one (decision D-029)."""

from assistant_engine import Citation


def test_camera_citations_carry_the_camera_id_and_others_stay_unchanged() -> None:
    camera = Citation.of("CAMERA", "c-1", "Gate Camera", "SEN-F02-BP-001")
    assert camera.to_dict() == {
        "entity_type": "CAMERA", "id": "c-1", "label": "Gate Camera", "route": "/cameras?camera=c-1",
        "camera_code": "SEN-F02-BP-001",
    }  # fmt: skip
    unassigned = Citation.of("CAMERA", "c-2", "Spare")
    assert "camera_code" not in unassigned.to_dict()
    assert Citation.of("ALERT", "a-1", "Weapon alert").to_dict()["entity_type"] == "ALERT"
