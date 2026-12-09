import { Lock, LockOpen } from "lucide-react";
import { useState, type FormEvent, type ReactNode } from "react";

import { Button, ErrorState, Field, PasswordInput } from "../../../components/ui";
import { formatTime } from "../../../lib/format";
import { personnel } from "../api";
import { clearUnlock, setUnlock, useUnlock } from "../unlock";

/** The Personnel page's password gate (decision D-030). Until the Organization Admin re-enters the current password,
 * nothing below it is shown or loaded: no search, view, create, bulk upload or remove. The unlock lasts a short time
 * (set by the server) and ends at once with "Lock now", on sign-out, or when the server answers PERSONNEL_LOCKED. */
export function PersonnelGate({ children, compact = false }: { children: ReactNode; compact?: boolean }) {
  const unlock = useUnlock();
  const [password, setPassword] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const grant = await personnel.unlock(password);
      setUnlock(grant.unlock_token, grant.expires_at);
      setPassword("");
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  }

  if (unlock) {
    return (
      <>
        <div className="notice personnel-unlocked" role="status">
          <LockOpen className="icon" aria-hidden="true" />
          <span>Personnel unlocked until {formatTime(unlock.expiresAt)}.</span>
          <Button variant="ghost" size="sm" icon={Lock} onClick={clearUnlock}>
            Lock now
          </Button>
        </div>
        {children}
      </>
    );
  }
  return (
    <form className={`card stack personnel-gate${compact ? " is-compact" : ""}`} onSubmit={submit} aria-label="Unlock personnel">
      <h2>
        <Lock className="icon" aria-hidden="true" /> Enter your password to continue
      </h2>
      <p className="muted small">
        Member records are personal data. Confirm it is you with your current password before searching, viewing, adding,
        importing or removing members.
      </p>
      <Field label="Current password" required>
        <PasswordInput value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" required />
      </Field>
      {error ? <ErrorState error={error} /> : null}
      <div className="actions">
        <Button type="submit" icon={LockOpen} loading={busy} disabled={!password}>
          Unlock
        </Button>
      </div>
    </form>
  );
}
