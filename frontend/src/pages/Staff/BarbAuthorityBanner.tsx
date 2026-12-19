/**
 * BarbAuthorityBanner.tsx — read-only authority banner for the Staff
 * page (#5172, slice 2709; RM#2818 / ADR 0008).
 *
 * Shown when Barb reports degraded or fenced, when a replica has no
 * synchronous standby (rpo_scope.synchronous_standby === false), or
 * when the authority status endpoint fails (so an unreachable/broken
 * endpoint is never indistinguishable from healthy).
 * Presentational only: it receives the already-parsed status and
 * error from useBarbStatus via StaffPage and offers no promotion or
 * failover controls — there is deliberately no button here.
 */
import type { BarbStatusData } from "./useBarbStatus";
import "./BarbAuthorityBanner.css";

export interface BarbAuthorityBannerProps {
  readonly status: BarbStatusData | null;
  readonly error?: string | null;
}

export function BarbAuthorityBanner({ status, error }: BarbAuthorityBannerProps) {
  if (status === null) {
    const trimmedError = typeof error === "string" ? error.trim() : "";
    if (!trimmedError) return null;
    return (
      <div role="alert" className="barb-authority-banner">
        Barb authority status unavailable: {trimmedError}
      </div>
    );
  }

  const reasons: string[] = [];
  if (status.degraded) reasons.push("Barb delivery is degraded");
  if (status.fenced) reasons.push("Barb authority is fenced");
  if (
    status.role === "replica" &&
    status.rpo_scope !== null &&
    status.rpo_scope.synchronous_standby === false
  ) {
    reasons.push("replica has no synchronous standby");
  }

  if (reasons.length === 0) return null;

  return (
    <div role="alert" className="barb-authority-banner">
      Barb authority: {reasons.join("; ")}.
    </div>
  );
}

export default BarbAuthorityBanner;
