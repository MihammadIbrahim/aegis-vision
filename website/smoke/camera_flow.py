"""Cameras since decision D-029, exactly as the Cameras page sends them: a camera enters the campus inventory
UNASSIGNED by MAC address (POST /cameras), then gets its place and location-based Camera ID with Generate ID →
Assign (POST /cameras/generate-id, POST /cameras/{id}/assign). Checks that only need "a camera at a place" use
``place``; ``site_smoke.py`` checks the workflow itself."""

import uuid
from typing import Any


def new_mac() -> str:
    """A random locally administered MAC address (02:…), so runs never collide."""
    digits = uuid.uuid4().hex[:10].upper()
    return "02:" + ":".join(digits[i : i + 2] for i in range(0, 10, 2))


def register(api: Any, token: str, name: str, kind: str = "RTSP", url: str | None = None, mac: str | None = None):  # type: ignore[no-untyped-def]
    """POST /cameras (Add to Inventory). A unique stream URL unless one is given."""
    tag = uuid.uuid4().hex[:8]
    stream = url or (f"rtsp://10.0.0.5:554/{tag}" if kind == "RTSP" else f"http://10.0.0.6/onvif/{tag}")
    body = {"mac_address": mac or new_mac(), "connection_type": kind, "stream_url": stream, "display_name": name}
    return api.call("POST", "/cameras", body, token)


def assign(api: Any, token: str, camera_id: str, where: dict[str, Any], action: str = "assign"):  # type: ignore[no-untyped-def]
    """Generate ID for the place, then Assign (or Reassign) with it."""
    selection = {"building_id": where["building_id"], "floor_id": where.get("floor_id"), "area_id": where.get("area_id")}
    status, generated = api.call("POST", "/cameras/generate-id", selection, token)
    if status != 200:
        return status, generated
    return api.call("POST", f"/cameras/{camera_id}/{action}", {"location": selection, "camera_code": generated["camera_code"]}, token)


def place(api: Any, token: str, name: str, where: dict[str, Any], kind: str = "RTSP", url: str | None = None) -> dict[str, Any]:
    """A registered camera assigned to ``where``; raises when a step is refused."""
    status, camera = register(api, token, name, kind, url)
    assert status == 201, (status, camera)
    status, camera = assign(api, token, camera["id"], where)
    assert status == 200, (status, camera)
    return camera
