/** The Camera ID people use (decision D-029): the location-based ID (e.g. SEN-F02-BP-001). A camera without one —
 * unassigned at that time — shows its internal ID instead, marked as such. */
export function cameraIdText(code: string | null | undefined, id: string | null | undefined): string {
  return code || id || "—";
}

export function CameraIdLabel({ code, id }: { code?: string | null; id?: string | null }) {
  if (code) {
    return (
      <span className="mono small" title="Camera ID">
        {code}
      </span>
    );
  }
  if (!id) return null;
  return (
    <span className="mono muted small" title="Internal camera ID (no Camera ID: the camera was unassigned)">
      {id}
    </span>
  );
}
