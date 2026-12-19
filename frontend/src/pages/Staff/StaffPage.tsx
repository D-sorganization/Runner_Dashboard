/**
 * StaffPage.tsx — the "Staff" tab (issue #1198, epic #1192).
 *
 * Composition: the Board status monitor on top (polled), then a SubTabs strip
 * with Console, Roster, Runs, Assign and Holds. Console is the default
 * section (#1446): the three-pane Staff Console where the operator talks to a
 * role. It loads its own `/api/v1/staff` roster and threads. The roster is fetched once here and
 * shared with Roster, Assign (role/provider options), RunLog and Holds
 * (role filter / applies-to) — one source of truth per page (DRY).
 *
 * Selecting a run (from the Runs table or the Board) swaps the Runs section
 * for RunDetail; dispatching from Assign jumps straight to the new run, and a
 * `?run=<id>` query opens that run directly (deep link from Fleet Command).
 */
import { useCallback, useEffect, useState } from "react";
import { SubTabs } from "../../components/SubTabs";
import { StaffConsoleDesktop } from "../StaffConsole/Desktop";
import {
  invalidateStaffQueries,
  useResolvedQueryClient,
  useStaffRoster,
} from "../../hooks/useStaffQueries";
import { AdvancedDispatchForm } from "./AdvancedDispatchForm";
import { BarbAuthorityBanner } from "./BarbAuthorityBanner";
import { Board } from "./Board";
import { Holds } from "./Holds";
import { InboxPanel } from "./InboxPanel";
import { OutcomesTable } from "./OutcomesTable";
import { Roster } from "./Roster";
import { RunDetail } from "./RunDetail";
import { RunLog } from "./RunLog";
import { errorMessage } from "./staffApi";
import { useBarbStatus } from "./useBarbStatus";
import "./StaffPage.css";

import type { WorkRequest } from "./staffApi";

export type StaffSection =
  | "console"
  | "roster"
  | "runs"
  | "outcomes"
  | "assign"
  | "holds";

const SECTION_TABS: { key: StaffSection; label: string }[] = [
  { key: "console", label: "Console" },
  { key: "roster", label: "Roster" },
  { key: "runs", label: "Runs" },
  { key: "outcomes", label: "Outcomes" },
  { key: "assign", label: "Assign" },
  { key: "holds", label: "Holds" },
];

/** Run id deep-linked via `?run=<id>` (Fleet Command's "Open run", #1233). */
function runFromUrl(): string | null {
  if (typeof window === "undefined") return null;
  return new URLSearchParams(window.location.search).get("run") || null;
}

/** `?thread=` from an inbox or push link: the console opens that thread (#1712). */
function threadFromUrl(): string | null {
  if (typeof window === "undefined") return null;
  return new URLSearchParams(window.location.search).get("thread") || null;
}

function prefillFromUrl(): Partial<WorkRequest> | null {
  if (typeof window === "undefined") return null;
  const p = new URLSearchParams(window.location.search);
  const kind = p.get("kind");
  const repo = p.get("repo");
  const runId = p.get("run_id");
  const issue = p.get("issue");
  const pr = p.get("pr");
  const prompt = p.get("prompt");
  const provider = p.get("provider");
  const model = p.get("model");
  const role = p.get("role");
  const machine = p.get("machine");

  if (!kind && !repo && !runId && !issue && !pr && !prompt) return null;

  return {
    kind: kind || undefined,
    role: role || undefined,
    provider: provider || undefined,
    model: model || undefined,
    machine: machine || undefined,
    prompt: prompt || undefined,
    target: {
      repo: repo || "",
      ref: p.get("ref") || "",
      run_id: runId ? Number(runId) : undefined,
      issue: issue ? Number(issue) : undefined,
      pr: pr ? Number(pr) : undefined,
    },
  };
}

function sectionFromUrl(): StaffSection | null {
  if (typeof window === "undefined") return null;
  const p = new URLSearchParams(window.location.search);
  const s = p.get("section");
  if (
    s === "assign" ||
    s === "roster" ||
    s === "runs" ||
    s === "console" ||
    s === "holds"
  ) {
    return s;
  }
  if (p.get("kind") || p.get("run_id") || p.get("prompt")) {
    return "assign";
  }
  return null;
}

export interface StaffPageProps {
  routeThreadId?: string | null;
  onThreadSelected?: (threadId: string, role: string) => void;
}

export function StaffPage({ routeThreadId, onThreadSelected }: StaffPageProps = {}) {
  const client = useResolvedQueryClient();
  const {
    data: roster = null,
    isLoading: rosterLoading,
    error: rosterErr,
    refetch: refetchRoster,
  } = useStaffRoster();
  const rosterError = rosterErr ? errorMessage(rosterErr) : null;
  // Read-only Barb authority status (#5172, RM#2818): StaffPage forwards
  // the parsed status and fetch/parse error to the banner without inspecting
  // nested fields.
  const { status: barbStatus, error: barbError } = useBarbStatus();
  const [initialPrefill] = useState<Partial<WorkRequest> | null>(
    prefillFromUrl,
  );
  const [selectedRun, setSelectedRun] = useState<string | null>(runFromUrl);
  const [selectedThread, setSelectedThread] = useState<string | null>(
    threadFromUrl,
  );
  useEffect(() => {
    if (routeThreadId) setSelectedThread(routeThreadId);
  }, [routeThreadId]);
  const [section, setSection] = useState<StaffSection>(
    () => sectionFromUrl() || (selectedRun ? "runs" : "console"),
  );
  const [assignRole, setAssignRole] = useState<string | undefined>(undefined);
  const [runsRefresh, setRunsRefresh] = useState(0);

  const openRun = useCallback((id: string) => {
    setSelectedRun(id);
    setSection("runs");
  }, []);

  const onDispatched = useCallback(
    (id: string, threadId?: string) => {
      invalidateStaffQueries(client);
      setRunsRefresh((n) => n + 1);
      // The run card lands in the thread the request API names; without one,
      // fall back to the run's own detail view.
      if (threadId) {
        setSelectedThread(threadId);
        setSection("console");
      } else {
        openRun(id);
      }
    },
    [client, openRun],
  );

  const openThread = useCallback((id: string) => {
    setSelectedThread(id);
    setSection("console");
  }, []);

  const onAssign = useCallback((role: string) => {
    setAssignRole(role);
    setSection("assign");
  }, []);

  const roleNames = roster ? roster.roles.map((r) => r.name) : [];
  const activityPanel = (
    <details className="staff__activity" open={section !== "console"}>
      <summary>Activity and approvals</summary>
      <InboxPanel onOpenRun={openRun} onOpenThread={openThread} />
      <Board onOpenRun={openRun} />
    </details>
  );

  return (
    <div className="staff">
      <BarbAuthorityBanner status={barbStatus} error={barbError} />
      <SubTabs
        tabs={SECTION_TABS}
        activeKey={section}
        onChange={(key) => setSection(key as StaffSection)}
        ariaLabel="Staff sections"
        className="staff__tabs"
      />
      {section !== "console" && activityPanel}
      <div className="staff__content">
        {section === "console" ? (
          <StaffConsoleDesktop initialThreadId={selectedThread} onThreadSelected={onThreadSelected} chatFirst />
        ) : null}
        {section === "roster" ? (
          <Roster
            roster={roster}
            loading={rosterLoading}
            error={rosterError}
            onRetry={() => refetchRoster()}
            onAssign={onAssign}
          />
        ) : null}
        {section === "runs" && selectedRun ? (
          <RunDetail runId={selectedRun} onBack={() => setSelectedRun(null)} />
        ) : null}
        {section === "runs" && !selectedRun ? (
          <RunLog
            roles={roleNames}
            onOpenRun={openRun}
            refreshKey={runsRefresh}
          />
        ) : null}
        {section === "outcomes" ? <OutcomesTable /> : null}
        {section === "assign" ? (
          <AdvancedDispatchForm
            roster={roster}
            initialRole={assignRole}
            initialValues={initialPrefill ?? undefined}
            onDispatched={onDispatched}
          />
        ) : null}
        {section === "holds" ? <Holds roles={roleNames} /> : null}
      </div>
      {section === "console" && activityPanel}
    </div>
  );
}

export default StaffPage;
