import { Archive } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";

import { Button, useToast } from "../../../components/ui";
import { formatDateTime } from "../../../lib/format";
import { evidence } from "../api";

/** What the vault state needs of an alert (an ``Alert`` or a case's linked alert, mapped to its ID). */
export interface VaultAlert {
  id: string;
  has_snapshot?: boolean;
  snapshot_expired?: boolean;
  snapshot_expires_at?: string | null;
  ml_feedback_retained_until?: string | null;
  vault_snapshot_id?: string | null;
  vault_clip_id?: string | null;
}

/** "3h 05m" until ``iso`` (decision D-032: the temporary detector snapshot's 24-hour staging deadline). */
export function expiresIn(iso: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.floor((new Date(iso).getTime() - now) / 60_000));
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

/** Where an alert's evidence stands: in the permanent vault, or only a temporary detector snapshot (D-032). */
export function VaultBadge({ alert, now = Date.now() }: { alert: VaultAlert; now?: number }) {
  if (alert.vault_snapshot_id || alert.vault_clip_id) {
    return <span className="badge tone-resolved">In Permanent Vault</span>;
  }
  const expires = alert.snapshot_expires_at;
  if (alert.has_snapshot && !alert.snapshot_expired && expires) {
    const heldUntil = alert.ml_feedback_retained_until;
    if (heldUntil && new Date(heldUntil).getTime() > Math.max(now, new Date(expires).getTime())) {
      return <span className="badge tone-warning">Temporary · Kept for model review until {formatDateTime(heldUntil)}</span>;
    }
    return <span className="badge tone-warning">Temporary · Expires in {expiresIn(expires, now)}</span>;
  }
  if (alert.snapshot_expired) return <span className="badge tone-inactive">Temporary snapshot expired</span>;
  return <span className="badge tone-inactive">No detector snapshot</span>;
}

/** The badge plus "Save to Permanent Vault" (or "View in Vault" once saved). Saving twice returns the same item. */
export function VaultPromotion({ alert, onSaved }: { alert: VaultAlert; onSaved?: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [savedId, setSavedId] = useState<string | null>(null);
  const inVault = savedId ?? alert.vault_snapshot_id ?? alert.vault_clip_id ?? null;

  async function promote() {
    setBusy(true);
    try {
      const result = await evidence.promote(alert.id);
      setSavedId(result.evidence.id);
      toast("success", result.created ? "Saved to the permanent vault." : "Already in the permanent vault.");
      onSaved?.();
    } catch (e) {
      toast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const fromRecording = !alert.has_snapshot || alert.snapshot_expired;
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <VaultBadge alert={inVault ? { ...alert, vault_snapshot_id: inVault } : alert} />
      {inVault ? (
        <Link to={`/evidence/${inVault}`}>View in Vault</Link>
      ) : (
        <Button
          variant="outline"
          icon={Archive}
          loading={busy}
          onClick={() => void promote()}
          title={fromRecording ? "Saves the recorded frame at the detection time" : "Saves an independent copy of the detector snapshot"}
        >
          Save to Permanent Vault
        </Button>
      )}
    </span>
  );
}
