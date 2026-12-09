"""Placing cameras the way the Cameras page does since decision D-029: Generate ID for the place, then Assign (or
Reassign when the camera already has a location); Unassign to take the location away. Shared by tests that only need
a camera at a place (alerts, locations, audit logs, AI features)."""

from typing import Any

from httpx import AsyncClient

from tests.integration.test_ownership_and_deletion import headers

CAMERAS = "/api/v1/cameras"


async def place_camera(client: AsyncClient, user: dict[str, Any], camera_id: Any, selection: dict[str, Any]) -> Any:
    """Assigns (or reassigns) the camera to the building / floor / area selection with a newly generated ID."""
    auth = headers(user)
    camera = await client.get(f"{CAMERAS}/{camera_id}", headers=auth)
    assert camera.status_code == 200, camera.text
    action = "reassign" if camera.json()["assignment_status"] == "ASSIGNED" else "assign"
    generated = await client.post(f"{CAMERAS}/generate-id", json=selection, headers=auth)
    assert generated.status_code == 200, generated.text
    response = await client.post(
        f"{CAMERAS}/{camera_id}/{action}",
        json={"location": selection, "camera_code": generated.json()["camera_code"]},
        headers=auth,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def unplace_camera(client: AsyncClient, user: dict[str, Any], camera_id: Any) -> Any:
    response = await client.post(f"{CAMERAS}/{camera_id}/unassign", headers=headers(user))
    assert response.status_code == 200, response.text
    return response.json()
