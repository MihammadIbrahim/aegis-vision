"""Live smoke check of the Buildings & Locations and Cameras web contract (Phase 7).

It calls the Core API **through the Vite dev server's /api proxy**, with the URLs, methods and bodies
the web pages send (features/locations/api.ts, features/cameras/api.ts). Sign-in is real (codes from
the development email outbox).

ONLY run it against a server that uses an isolated scratch database and EMAIL_DELIVERY_MODE=dev_outbox
(see smoke/README.md). Each run creates two new organizations; nothing existing is changed or removed.

    python3 smoke/site_smoke.py --web http://127.0.0.1:5179 --outbox /path/to/outbox --token <ingest token>

Standard library only. Exit code 0 when every check passes. The data is left in place, so the pages
can be looked at afterwards; the sign-in details are printed at the end.
"""

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from operations_smoke import Org, detect
from camera_flow import assign, register
from personnel_smoke import PASSWORD, Api, check, results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--web", required=True)
    parser.add_argument("--outbox", required=True, type=Path)
    parser.add_argument("--token", required=True, help="the API's DETECTION_INGEST_TOKEN (scratch value)")
    args = parser.parse_args()
    if urlparse(args.web).hostname not in ("127.0.0.1", "localhost"):
        print("Refusing: the smoke check only runs against a local development server.")
        return 2
    if not args.outbox.is_dir():
        print("Refusing: the development outbox directory does not exist (EMAIL_DELIVERY_MODE=dev_outbox).")
        return 2
    api = Api(args.web)

    a = Org(api, args.outbox, "Site Smoke")
    sup_email = f"sup.{a.run}@smoke.example.com"
    a.create("/organization-admin/supervisors", a.admin, a.admin_email, "Sana Supervisor", sup_email)
    sup = a.sign_in(sup_email)
    g_email = f"g1.{a.run}@smoke.example.com"
    guard = a.create("/guards", a.admin, a.admin_email, "Bilal Guard", g_email)

    # --- Buildings and perimeters: Admins only ---------------------------------------------------------
    s, block = api.call("POST", "/locations/buildings", {"name": "Admin Block", "kind": "INDOOR"}, a.admin)
    check(s == 201 and block["kind"] == "INDOOR", "Admin adds a building (POST /locations/buildings {name, kind})")
    s, fence = api.call("POST", "/locations/buildings", {"name": "North Fence", "kind": "OUTDOOR_PERIMETER"}, a.admin)
    check(s == 201, "Admin adds an outdoor perimeter")
    s, _ = api.call("POST", "/locations/buildings", {"name": "Sup Block", "kind": "INDOOR"}, sup)
    check(s == 403, "Supervisor cannot add a building (403)")
    s, _ = api.call("PUT", f"/locations/buildings/{block['id']}", {"name": "Renamed", "kind": "INDOOR"}, sup)
    check(s == 403, "Supervisor cannot edit a building (403)")
    s, _ = api.call("DELETE", f"/locations/buildings/{fence['id']}", token=sup)
    check(s == 403, "Supervisor cannot remove a perimeter (403)")
    s, renamed = api.call("PUT", f"/locations/buildings/{block['id']}", {"name": "Admin Block A", "kind": "INDOOR"}, a.admin)
    check(s == 200 and renamed["name"] == "Admin Block A", "Admin renames a building (PUT /locations/buildings/{id})")
    s, dup = api.call("POST", "/locations/buildings", {"name": "North Fence", "kind": "INDOOR"}, a.admin)
    check(s == 409 and isinstance(dup.get("detail"), str), "duplicate building name is refused with a message (409)")

    # --- Floors and areas: Admins and Supervisors -------------------------------------------------------
    s, ground = api.call("POST", f"/locations/buildings/{block['id']}/floors", {"name": "Ground", "level": 0}, sup)
    check(s == 201 and ground["level"] == 0, "Supervisor adds a floor (POST …/floors {name, level})")
    s, _ = api.call("POST", f"/locations/buildings/{fence['id']}/floors", {"name": "F1", "level": None}, sup)
    check(s == 422, "a perimeter takes no floors (422)")
    s, floor = api.call("PUT", f"/locations/floors/{ground['id']}", {"name": "Ground Floor", "level": None}, sup)
    check(s == 200 and floor["level"] is None, "Supervisor edits a floor; empty level is null (PUT /locations/floors/{id})")
    body = {"name": "Server Room", "floor_id": ground["id"], "boundary_direction": "NORTH", "boundary_name": None, "boundary_side": "INSIDE"}
    s, room = api.call("POST", f"/locations/buildings/{block['id']}/areas", body, sup)
    check(s == 201 and room["boundary_direction"] == "NORTH" and room["boundary_side"] == "INSIDE",
          "Supervisor adds an area with a boundary (POST …/areas {name, floor_id, boundary_*})")
    body = {"name": "Gate", "floor_id": None, "boundary_direction": "CUSTOM", "boundary_name": "Main gate", "boundary_side": "OUTSIDE"}
    s, gate = api.call("POST", f"/locations/buildings/{fence['id']}/areas", body, a.admin)
    check(s == 201 and gate["boundary_name"] == "Main gate", "custom boundary name on a perimeter area")
    s, _ = api.call("POST", f"/locations/buildings/{fence['id']}/areas",
                    {"name": "X", "floor_id": None, "boundary_direction": "CUSTOM", "boundary_name": None, "boundary_side": None}, a.admin)
    check(s == 422, "a custom boundary without a name is refused (422)")
    s, lobby = api.call("PUT", f"/locations/areas/{room['id']}",
                        {"name": "Server Room", "floor_id": ground["id"], "boundary_direction": "WEST", "boundary_name": None, "boundary_side": None}, sup)
    check(s == 200 and lobby["boundary_direction"] == "WEST" and lobby["boundary_side"] is None, "Supervisor edits an area (PUT /locations/areas/{id})")
    s, spare = api.call("POST", f"/locations/buildings/{block['id']}/areas",
                        {"name": "Spare", "floor_id": None, "boundary_direction": None, "boundary_name": None, "boundary_side": None}, sup)

    # --- Cameras: inventory, Generate ID → Assign, search, Reassign, Unassign, history (D-012, D-029) -------------
    where = {"building_id": block["id"], "floor_id": ground["id"], "area_id": room["id"]}
    cam_body = {"mac_address": "a4-14-37-2b-9c-01", "connection_type": "RTSP", "stream_url": "rtsp://admin:secret@10.0.0.5:554/s1",
                "display_name": "Gate Camera"}
    s, refused = api.call("POST", "/cameras", cam_body, sup)
    check(s == 422 and refused.get("code") == "STREAM_CREDENTIALS_NOT_ALLOWED", "stream URL with credentials is refused")
    cam_body["stream_url"] = "rtsp://10.0.0.5:554/s1"
    s, cam = api.call("POST", "/cameras", cam_body, sup)
    check(s == 201 and cam["mac_address"] == "A4:14:37:2B:9C:01" and cam["assignment_status"] == "UNASSIGNED"
          and cam["camera_code"] is None and cam["location"] is None and cam["ai_modules"] == [],
          "Supervisor adds a camera to the inventory: MAC normalized, UNASSIGNED, no Camera ID, no AI (POST /cameras)")
    s, dup = api.call("POST", "/cameras", {**cam_body, "mac_address": "A4:14:37:2B:9C:01", "display_name": "Other", "stream_url": "rtsp://10.0.0.9/x"}, sup)
    check(s == 409 and dup.get("code") == "CAMERA_MAC_TAKEN", "the same MAC address twice in a campus is refused (409)")
    s, bad = api.call("POST", "/cameras", {**cam_body, "mac_address": "A4:14:37-2B:9C:01", "stream_url": "rtsp://10.0.0.9/y"}, sup)
    check(s == 422 and bad.get("code") == "INVALID_MAC_ADDRESS", "an invalid MAC address is refused (422)")
    s, missing = api.call("POST", "/cameras", {"mac_address": "02:00:00:00:00:01", "connection_type": "RTSP", "location": where}, sup)
    check(s == 422, "registration takes no location and needs a stream URL (422)")

    s, generated = api.call("POST", "/cameras/generate-id", where, sup)
    code = generated.get("camera_code") if s == 200 else None
    # "Admin Block A" → ABA; the floor was renamed "Ground Floor" without a level above → FGRO; "Server Room" → SR.
    check(code == "ABA-FGRO-SR-001", f"Generate ID for Admin Block A › Ground Floor › Server Room ({code})")
    s, wrong = api.call("POST", f"/cameras/{cam['id']}/assign", {"location": where, "camera_code": "ABA-FGRO-SR-099"}, sup)
    check(s == 409 and wrong.get("code") == "CAMERA_CODE_NOT_GENERATED", "an ID that was not generated is refused (409)")
    s, cam = api.call("POST", f"/cameras/{cam['id']}/assign", {"location": where, "camera_code": code}, sup)
    check(s == 200 and cam["assignment_status"] == "ASSIGNED" and cam["camera_code"] == code and cam["environment"] == "INDOOR"
          and cam["location"]["area_name"] == "Server Room" and cam["ai_modules"] == [],
          "Supervisor assigns it with the generated ID (POST /cameras/{id}/assign); no AI feature on")
    fence_place = {"building_id": fence["id"], "floor_id": None, "area_id": gate["id"]}
    s, onvif = register(api, a.admin, "Fence Camera", "ONVIF", "http://10.0.0.6/onvif")
    s, onvif = assign(api, a.admin, onvif["id"], fence_place)
    check(s == 200 and onvif["environment"] == "OUTDOOR" and onvif["camera_code"] == "NF-OUT-GAT-001",
          f"Admin assigns an ONVIF camera on the perimeter: OUTDOOR, {onvif.get('camera_code')}")
    s, bare = register(api, sup, "Spare Camera", url="rtsp://10.0.0.7/spare")
    check(s == 201 and bare["location"] is None and bare["environment"] is None, "an unassigned camera has no location")
    s, dup = api.call("POST", "/cameras", {"mac_address": "02:00:00:00:00:02", "connection_type": "RTSP", "stream_url": "rtsp://10.0.0.8/z",
                                           "display_name": "Gate Camera"}, sup)
    check(s == 409 and dup.get("code") == "CAMERA_NAME_TAKEN", "duplicate camera name refused (409)")

    s, found = api.call("GET", "/cameras?q=gate", token=sup)
    check(s == 200 and {c["id"] for c in found} == {cam["id"]}, "search by name (GET /cameras?q=)")
    s, found = api.call("GET", "/cameras?q=a4-14-37-2b-9c-01", token=sup)
    check(s == 200 and [c["id"] for c in found] == [cam["id"]], "search by MAC address with dashes, lower case")
    s, found = api.call("GET", f"/cameras?q={code.lower()}", token=sup)
    check(s == 200 and [c["id"] for c in found] == [cam["id"]], "search by Camera ID")
    s, found = api.call("GET", "/cameras?q=10.0.0.6", token=sup)
    check(s == 200 and [c["id"] for c in found] == [onvif["id"]], "search by stream address")
    s, found = api.call("GET", "/cameras?assignment_status=UNASSIGNED", token=sup)
    check(s == 200 and [c["id"] for c in found] == [bare["id"]], "filter by status: UNASSIGNED")
    s, found = api.call("GET", f"/cameras?building_id={block['id']}&floor_id={ground['id']}", token=a.admin)
    check(s == 200 and [c["id"] for c in found] == [cam["id"]], "filter by building and floor (page URL)")

    s, tree = api.call("GET", "/locations", token=sup)
    b = next(x for x in tree if x["id"] == block["id"])
    check(s == 200 and b["camera_count"] == 1 and b["floors"][0]["areas"][0]["camera_count"] == 1
          and b["floors"][0]["areas"][0]["boundary_direction"] == "WEST", "tree has counts and boundaries (GET /locations)")

    s, _ = api.call("PUT", f"/locations/guard-assignments/{guard['guard_id']}", where, sup)
    s, linked = api.call("GET", f"/locations/areas/{room['id']}/linked", token=sup)
    check(s == 200 and [c["camera_id"] for c in linked["cameras"]] == [cam["id"]]
          and [g["guard_id"] for g in linked["guards"]] == [guard["guard_id"]], "linked cameras and Guards (GET /locations/areas/{id}/linked)")
    s, linked = api.call("GET", f"/locations/buildings/{block['id']}/linked", token=a.admin)
    check(s == 200 and len(linked["cameras"]) == 1, "linked at or below a building")
    s, links = api.call("GET", "/locations/camera-links", token=sup)
    check(s == 200 and {c["camera_code"] for c in links} == {code, "NF-OUT-GAT-001"}, "the Locations page lists Camera IDs")
    s, body = api.call("PUT", f"/locations/camera-links/{bare['id']}", {"building_id": block["id"]}, sup)
    check(s == 409 and body.get("code") == "CAMERA_ASSIGNMENT_WORKFLOW_REQUIRED", "camera locations change only with Assign (409)")

    s, moved = assign(api, a.admin, bare["id"], {"building_id": block["id"]})
    check(s == 200 and moved["location"]["level"] == "BUILDING" and moved["camera_code"] == "ABA-ALL-GEN-001",
          "assign at building level: no-floor / no-area fallback ABA-ALL-GEN-001")
    s, moved = assign(api, sup, bare["id"], {"building_id": block["id"], "floor_id": ground["id"]}, "reassign")
    check(s == 200 and moved["camera_code"] == "ABA-FGRO-GEN-001", "Supervisor reassigns to the floor: a new Camera ID")
    s, edited = api.call("PUT", f"/cameras/{bare['id']}", {"display_name": "Spare Camera 2", "connection_type": "ONVIF",
                                                           "stream_url": "https://cam.example.org/onvif"}, a.admin)
    check(s == 200 and edited["camera_code"] == "ABA-FGRO-GEN-001", "edit the details keeps the location and Camera ID (PUT /cameras/{id})")
    s, moved = api.call("POST", f"/cameras/{bare['id']}/unassign", token=sup)
    check(s == 200 and moved["location"] is None and moved["camera_code"] is None and moved["assignment_status"] == "UNASSIGNED",
          "Supervisor unassigns it (POST /cameras/{id}/unassign)")
    s, history = api.call("GET", f"/cameras/{bare['id']}/history", token=a.admin)
    check(s == 200 and [(h["action"], h["camera_code"]) for h in history]
          == [("UNASSIGNED", "ABA-FGRO-GEN-001"), ("REASSIGNED", "ABA-FGRO-GEN-001"), ("ASSIGNED", "ABA-ALL-GEN-001")]
          and history[1]["previous_camera_code"] == "ABA-ALL-GEN-001", "the Camera ID history keeps every ID (GET /cameras/{id}/history)")

    # --- Removal ------------------------------------------------------------------------------------------
    s, busy = api.call("DELETE", f"/locations/areas/{room['id']}", token=sup)
    check(s == 409 and busy.get("code") == "LOCATION_NOT_EMPTY", "an area with a camera and a Guard cannot be removed (409)")
    s, _ = api.call("DELETE", f"/locations/areas/{spare['id']}", token=sup)
    check(s == 204, "Supervisor removes an empty area (DELETE /locations/areas/{id})")
    detect(args.web, args.token, onvif["id"], "WEAPON")
    s, has_alerts = api.call("DELETE", f"/cameras/{onvif['id']}", token=a.admin)
    check(s == 409 and has_alerts.get("code") == "CAMERA_HAS_ALERTS", "a camera with alerts cannot be removed (409)")
    s, _ = api.call("DELETE", f"/cameras/{bare['id']}", token=sup)
    check(s == 204, "Supervisor removes a camera (DELETE /cameras/{id})")
    s, f2 = api.call("POST", f"/locations/buildings/{block['id']}/floors", {"name": "Roof", "level": 5}, a.admin)
    s, _ = api.call("DELETE", f"/locations/floors/{f2['id']}", token=sup)
    check(s == 204, "Supervisor removes an empty floor (DELETE /locations/floors/{id})")
    s, extra = api.call("POST", "/locations/buildings", {"name": "Temp Store", "kind": "INDOOR"}, a.admin)
    s, _ = api.call("DELETE", f"/locations/buildings/{extra['id']}", token=a.admin)
    check(s == 204, "Admin removes an empty building (DELETE /locations/buildings/{id})")

    # --- Guards and other organizations see nothing ---------------------------------------------------------
    g_token = a.guard_sign_in(guard["guard_id"], g_email, "STATIONED")  # the Guard has a post (D-018)
    check(api.call("GET", "/locations", token=g_token)[0] == 403, "a Guard cannot open the location tree")
    check(api.call("GET", "/cameras", token=g_token)[0] == 403, "a Guard cannot list cameras")
    check(api.call("GET", f"/cameras/{cam['id']}/history", token=g_token)[0] == 403, "… nor read a camera's history (403)")
    check(api.call("POST", "/cameras/generate-id", where, g_token)[0] == 403, "… nor generate a Camera ID (403)")
    o = Org(api, args.outbox, "Site Other")
    check(api.call("GET", "/cameras", token=o.admin)[1] == [], "another organization sees no cameras")
    check(api.call("GET", "/locations", token=o.admin)[1] == [], "… and no locations")
    check(api.call("PUT", f"/cameras/{cam['id']}", {"display_name": "X", "connection_type": "RTSP", "stream_url": None}, o.admin)[0] == 404,
          "… cannot edit this camera (404)")
    check(api.call("GET", f"/cameras/{cam['id']}/history", token=o.admin)[0] == 404, "… nor read its Camera ID history (404)")
    check(api.call("POST", f"/cameras/{cam['id']}/unassign", token=o.admin)[0] == 404, "… nor unassign it (404)")
    check(api.call("DELETE", f"/locations/areas/{room['id']}", token=o.admin)[0] == 404, "… nor remove this area (404)")

    failed = [label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    print(json.dumps({"organization_name": a.name, "organization_id": a.org_id, "admin_email": a.admin_email,
                      "supervisor_email": sup_email, "password": PASSWORD}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
