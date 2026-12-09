import { Plus, Search, Upload, UserMinus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";

import { Button, DataTable, ErrorState, PageHeader, Pagination, StatusBadge, useToast, type Column } from "../../../components/ui";
import { useAsync } from "../../../hooks/useAsync";
import { useConfirm } from "../../../hooks/useConfirm";
import { personnel, type DirectoryQuery } from "../api";
import { MemberSummaryBar } from "../components/MemberSummaryBar";
import { PersonnelGate } from "../components/PersonnelGate";
import type { DirectoryRow } from "../types";
import { useUnlock } from "../unlock";

const PAGE = 25;
const MEMBER_ID = /^\d{1,9}$/;

/** Personnel / Members of the campus (decisions D-016 and D-030), for Organization Admins only. The counter (total
 * members, last used and next Member ID) is shown at once; everything else needs the page unlock (password). */
export function DirectoryPage() {
  const summary = useAsync(() => personnel.summary(), []);
  const unlock = useUnlock();
  return (
    <section>
      <PageHeader
        title="Personnel Directory"
        description="The members of this campus. Each active member has a sequential Member ID; their picture has the same Picture ID."
        actions={
          unlock && (
            <>
              <Link className="button" to="/personnel/new">
                <Plus className="icon" aria-hidden="true" />
                Add member
              </Link>
              <Link className="button secondary" to="/personnel/imports/new">
                <Upload className="icon" aria-hidden="true" />
                Bulk import
              </Link>
            </>
          )
        }
      />
      <MemberSummaryBar summary={summary.data ?? null} />
      <PersonnelGate>
        <Directory onChanged={summary.reload} />
      </PersonnelGate>
    </section>
  );
}

function Directory({ onChanged }: { onChanged: () => void }) {
  const navigate = useNavigate();
  const toast = useToast();
  const { confirm, dialog } = useConfirm();
  const [draft, setDraft] = useState<DirectoryQuery>({ q: "", category_id: "", status: "ACTIVE" });
  const [query, setQuery] = useState<DirectoryQuery>({ status: "ACTIVE", limit: PAGE, offset: 0 });
  const categories = useAsync(() => personnel.categories(), []);
  const directory = useAsync(() => personnel.directory(query), [query]);

  async function search(event: FormEvent) {
    event.preventDefault();
    const text = (draft.q ?? "").trim();
    if (MEMBER_ID.test(text)) {
      // A Member ID ("11" or "011") opens that member's details directly.
      try {
        const found = await personnel.directory({ q: text, status: "ACTIVE", limit: 1, offset: 0 });
        const member = found.items[0];
        if (member && member.member_number === Number(text)) {
          navigate(`/personnel/${member.id}`);
          return;
        }
      } catch {
        // Fall back to the list below.
      }
    }
    setQuery({ ...draft, limit: PAGE, offset: 0 });
  }

  async function remove(row: DirectoryRow) {
    const answer = await confirm({
      title: `Remove ${row.full_name} from the members?`,
      message: `Member ID ${row.member_id ?? "—"} is released and every later member moves down by one, with the same Picture ID. The photo is deleted, restricted-area access is revoked and cameras treat this person as UNKNOWN from now on. The record stays in the history.`,
      confirmLabel: "Remove member",
      tone: "danger",
    });
    if (!answer.confirmed) return;
    try {
      const counter = await personnel.remove(row.id);
      toast("success", `${row.full_name} was removed. ${counter.total_members} member(s) remain.`);
      onChanged();
      directory.reload();
    } catch (e) {
      toast("error", e instanceof Error ? e.message : String(e));
    }
  }

  const columns: Column<DirectoryRow>[] = [
    { key: "member", header: "Member ID", render: (p) => <span className="mono">{p.member_id ?? "—"}</span> },
    { key: "id", header: "Personnel ID", render: (p) => <span className="mono">{p.personnel_id}</span> },
    { key: "name", header: "Name", render: (p) => <Link to={`/personnel/${p.id}`}>{p.full_name}</Link> },
    { key: "external", header: "Institutional ID", render: (p) => p.external_id ?? "—" },
    { key: "category", header: "Category", render: (p) => p.category.label },
    { key: "department", header: "Department", render: (p) => p.department ?? "—" },
    { key: "designation", header: "Designation", render: (p) => p.designation ?? "—" },
    { key: "email", header: "Email", render: (p) => p.email ?? "—" },
    { key: "status", header: "Status", render: (p) => <StatusBadge status={p.status} /> },
    {
      key: "actions",
      header: "Actions",
      render: (p) =>
        p.status === "ACTIVE" ? (
          <Button variant="ghost" size="sm" icon={UserMinus} aria-label={`Remove ${p.full_name}`} onClick={() => void remove(p)}>
            Remove
          </Button>
        ) : null,
    },
  ];

  return (
    <>
      <form className="filters" onSubmit={(e) => void search(e)} role="search">
        <input
          aria-label="Search"
          placeholder="Member ID (11 or 011), name, Personnel ID, Institutional ID or email"
          value={draft.q ?? ""}
          onChange={(e) => setDraft({ ...draft, q: e.target.value })}
        />
        <select aria-label="Category" value={draft.category_id ?? ""} onChange={(e) => setDraft({ ...draft, category_id: e.target.value })}>
          <option value="">All categories</option>
          {(categories.data ?? []).map((c) => (
            <option key={c.id} value={c.id}>
              {c.label}
            </option>
          ))}
        </select>
        <select aria-label="Status" value={draft.status ?? ""} onChange={(e) => setDraft({ ...draft, status: e.target.value })}>
          <option value="">Any status</option>
          <option value="ACTIVE">Active</option>
          <option value="INACTIVE">Inactive</option>
        </select>
        <input aria-label="Department" placeholder="Department" value={draft.department ?? ""} onChange={(e) => setDraft({ ...draft, department: e.target.value })} />
        <input aria-label="Designation" placeholder="Designation" value={draft.designation ?? ""} onChange={(e) => setDraft({ ...draft, designation: e.target.value })} />
        <Button type="submit" icon={Search}>
          Search
        </Button>
      </form>
      {directory.error ? (
        <ErrorState error={directory.error} onRetry={directory.reload} />
      ) : (
        <>
          <DataTable
            caption="Personnel"
            columns={columns}
            rows={directory.data?.items ?? []}
            rowKey={(p) => p.id}
            loading={directory.loading && !directory.data}
            empty="No personnel found."
          />
          {directory.data && (
            <Pagination
              total={directory.data.total}
              limit={PAGE}
              offset={query.offset ?? 0}
              onChange={(offset) => setQuery({ ...query, offset })}
            />
          )}
        </>
      )}
      {dialog}
    </>
  );
}
