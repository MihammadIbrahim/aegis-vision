import { useEffect, useState, type FormEvent } from "react";

import { imports } from "../api";
import type { ImportDetail } from "../types";
import { FileDown, Upload } from "lucide-react";

import { Button, ErrorState } from "../../../components/ui";
import { personnel, type MemberSummary } from "../../personnel";

export function UploadStep({ onUploaded }: { onUploaded: (detail: ImportDetail) => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [sheet, setSheet] = useState("");
  const [headerRow, setHeaderRow] = useState(1);
  const [pictures, setPictures] = useState<File[]>([]);
  const [counter, setCounter] = useState<MemberSummary | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    personnel.summary().then(setCounter).catch(() => setCounter(null));
  }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!file) return;
    setBusy(true);
    setError(null);
    try {
      onUploaded(await imports.upload(file, sheet, headerRow, pictures));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="stack">
      <div className="card">
        <h2>1. Use the standard template (recommended)</h2>
        <p>
          The template matches this campus's categories and fields, marks required columns and explains every column. Other column
          names also work: you will match them to fields in the next step.
        </p>
        <div>
          <Button
            variant="secondary"
            icon={FileDown}
            onClick={() => imports.template().catch(setError)}
          >
            Download template (.xlsx)
          </Button>
        </div>
      </div>
      <form className="card stack" onSubmit={submit}>
        <h2>2. Upload the information sheet and the pictures</h2>
        <p className="muted small">
          Rows get Member IDs in order{counter ? ` from ${String(counter.next_id).padStart(2, "0")} (${counter.total_members} member(s) already use 01–${String(counter.last_used_id ?? 0).padStart(2, "0")})` : ""}.
          An <strong>id</strong> column, if present, must say exactly those numbers. Name each picture after its row&apos;s Member ID
          (12.jpg belongs to the row whose id is 12): every row needs one picture and every picture a row. Nothing is imported
          until the whole upload passes.
        </p>
        {error ? <ErrorState error={error} /> : null}
        <label>
          Information sheet: Excel (.xlsx) or CSV (UTF-8)
          <input type="file" accept=".xlsx,.csv" required onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
        </label>
        <label>
          Pictures (optional): one .zip, or .jpg / .jpeg / .png files
          <input
            type="file"
            aria-label="Pictures"
            accept=".zip,.jpg,.jpeg,.png,image/jpeg,image/png,application/zip"
            multiple
            onChange={(e) => setPictures(Array.from(e.target.files ?? []))}
          />
        </label>
        {pictures.length > 0 && <p className="small">{pictures.length === 1 ? pictures[0].name : `${pictures.length} picture files`} selected.</p>}
        <div className="row">
          <label>
            Sheet name (optional)
            <input value={sheet} onChange={(e) => setSheet(e.target.value)} placeholder="First sheet" />
          </label>
          <label>
            Header row
            <input type="number" min={1} value={headerRow} onChange={(e) => setHeaderRow(Number(e.target.value) || 1)} />
          </label>
        </div>
        <div>
          <Button type="submit" icon={Upload} disabled={!file} loading={busy}>
            Upload and read columns
          </Button>
        </div>
      </form>
    </div>
  );
}
