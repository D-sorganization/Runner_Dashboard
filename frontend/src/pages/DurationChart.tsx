import { useLayoutEffect, useRef, useState } from "react";
import "./durations.css";

export interface TimeseriesPoint {
  t: string;
  p50_duration: number | null;
  p95_duration: number | null;
}

const DAY = 86_400_000;
const metrics = ["p50_duration", "p95_duration"] as const;
const measured = (v: number | null): v is number => v !== null && Number.isFinite(v) && v >= 0;
const duration = (v: number | null) => measured(v) ? Number(v.toFixed(2)) + "s" : "unavailable";

function daily(series: TimeseriesPoint[]) {
  const byDay = new Map<number, TimeseriesPoint>();
  for (const point of series) {
    const day = Math.floor(Date.parse(point.t) / DAY);
    if (Number.isFinite(day)) byDay.set(day, point);
  }
  if (!byDay.size) return [];
  // The API accepts at most 90 days from this view. Bound even malformed payloads.
  const end = Math.max(...byDay.keys());
  const start = Math.max(end - 90, Math.min(...byDay.keys()));
  return Array.from({ length: end - start + 1 }, (_, i) => ({
    day: new Date((start + i) * DAY).toISOString().slice(0, 10),
    point: byDay.get(start + i),
  }));
}

export function DurationChart({ series, opener }: {
  series: TimeseriesPoint[];
  opener?: React.RefObject<HTMLButtonElement | null>;
}) {
  const days = daily(series);
  const last = days.length - 1;
  const [selected, setSelected] = useState<number>();
  const [width, setWidth] = useState(640);
  const plot = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!plot.current) return;
    if (opener?.current === document.activeElement) plot.current.focus();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => setWidth(Math.max(180, entry.contentRect.width)));
    observer.observe(plot.current);
    return () => observer.disconnect();
  }, [last, opener]);
  if (last < 0) return <p>Not enough data yet. The collector runs every 10 minutes.</p>;

  const peak = Math.max(1, ...days.flatMap(({ point }) =>
    metrics.map(key => point?.[key] ?? null).filter(measured)));
  const span = width - 62;
  const x = (i: number) => 8 + (last ? i / last : 0.5) * span;
  const y = (value: number) => 172 - 144 * value / peak;
  const index = Math.min(last, selected ?? last);
  const { day, point } = days[index];
  const detail = day + " · P50 " + duration(point?.p50_duration ?? null) +
    " · P95 " + duration(point?.p95_duration ?? null);
  function inspect(event: React.MouseEvent<HTMLDivElement>) {
    const offset = event.clientX - event.currentTarget.getBoundingClientRect().left;
    setSelected(Math.min(last, Math.max(0, Math.round((offset - 8) * last / span))));
  }
  const lines = metrics.map((key, k) => {
    let path = "", join = false;
    const marks = [];
    let labelY = 0;
    for (const [i, bucket] of days.entries()) {
      const value = bucket.point?.[key] ?? null;
      if (!measured(value)) { join = false; continue; }
      labelY = y(value);
      path += (join ? "L" : "M") + x(i) + " " + labelY;
      join = true;
      marks.push(<circle key={i} cx={x(i)} cy={labelY} r={index === i ? 4 : 2.5} />);
    }
    return { path, marks, labelY, label: k ? "P95" : "P50" };
  });
  if (Math.abs(lines[0].labelY - lines[1].labelY) < 18) lines[0].labelY = lines[1].labelY + 18;

  return (
    <div className="duration-chart">
      <div className="duration-detail">{detail}</div>
      <div role="slider" tabIndex={0} ref={plot} aria-label="Workflow duration by day"
        aria-valuemin={0} aria-valuemax={last} aria-valuenow={index} aria-valuetext={detail}
        onKeyDown={e => {
          const move: Record<string, number> = { ArrowRight: index + 1, ArrowUp: index + 1,
            ArrowLeft: index - 1, ArrowDown: index - 1, Home: 0, End: last };
          if (Object.prototype.hasOwnProperty.call(move, e.key)) {
            e.preventDefault();
            setSelected(Math.min(last, Math.max(0, move[e.key])));
          }
        }}
        onPointerMove={e => { if (e.pointerType === "mouse") inspect(e); }} onClick={inspect}>
        <svg width="100%" height="216" aria-hidden="true">
          <text x="8" y="15">{duration(peak)}</text>
          <line x1="8" x2={8 + span} y1="28" y2="28" stroke="var(--ch-ceiling, currentColor)" />
          <line x1="8" x2={8 + span} y1="100" y2="100" stroke="var(--ch-available, currentColor)" strokeDasharray="1 4" />
          <line x1="8" x2={8 + span} y1="172" y2="172" stroke="currentColor" />
          <line x1={x(index)} x2={x(index)} y1="22" y2="180" stroke="currentColor" />
          {lines.map(({ path, marks, labelY, label }, k) => path &&
            <g key={label} fill={k ? "var(--series-b, currentColor)" : "var(--series-a, currentColor)"}>
              <path d={path} fill="none" stroke={k ? "var(--series-b, currentColor)" : "var(--series-a, currentColor)"}
                strokeWidth="2" strokeDasharray={k ? "6 4" : undefined} />
              {marks}
              <text x={width - 42} y={labelY + 4}>{label}</text>
            </g>)}
          <text x="8" y="207">{days[0].day}</text>
          {last > 0 && <text textAnchor="end" x={width - 8} y="207">{days[last].day}</text>}
        </svg>
      </div>
    </div>
  );
}
