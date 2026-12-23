import { useId, useState } from "react";
import type { HourlyDelivery } from "./deliveryMetricsApi";
import "./deliveryCharts.css";

const stages = ["Active work", "Queue wait", "Automated run", "Rework loop", "Review wait", "Ready", "Release"];
// Static names so the design-token coverage guard can resolve every var().
const stageColors = ["var(--st-1)", "var(--st-2)", "var(--st-3)", "var(--st-4)", "var(--st-5)", "var(--st-6)", "var(--st-7)"];
const seriesColors = ["var(--series-a)", "var(--series-b)", "var(--series-c)"];
const hour = 3600000;
type Value = number | null;
const valid = (n?: Value): n is number => n != null && Number.isFinite(n) && n >= 0;
const isCount = (n: number) => Number.isSafeInteger(n) && n >= 0;
const hours = (n?: Value) => valid(n) ? n / 3600 : null;
const label = (n: Value) => n === null ? "unavailable" : n > 0 && n < .01 ? "<0.01h" : Number(n.toFixed(2)) + "h";
const stamp = (t: number) => new Date(t).toISOString().slice(0, 13).replace("T", " ") + ":00";

function prepare({ hourly_buckets = [], hourly_repos = {} }: HourlyDelivery) {
  if (!Array.isArray(hourly_buckets)) return null;
  const buckets = new Map<number, (typeof hourly_buckets)[number]>();
  let end = -Infinity;
  for (const row of hourly_buckets) {
    if (typeof row?.hour_start !== "string") continue;
    const time = Date.parse(row.hour_start);
    if (time % hour !== 0) continue;
    buckets.set(time, row);
    end = Math.max(end, time);
  }
  if (!Number.isFinite(end)) return null;
  const times = Array.from({ length: 24 }, (_, index) => end - (23 - index) * hour);
  const rows = times.map(t => buckets.get(t));
  const groups = rows.map(r => r && hourly_repos?.[r.hour_start]);
  const repos = [...new Set(groups.flatMap(g => Object.keys(g ?? {})))].sort();
  // A matching total alone can hide offsetting negative or fractional counts.
  const breakdown = repos.length > 0 && rows.every((row, i) => {
    if (!row) return true;
    const group = groups[i];
    const parts = Object.values(group ?? {});
    return !Array.isArray(group) && parts.every(isCount) &&
      parts.reduce((a, b) => a + b, 0) === row.merges;
  });
  const names = !breakdown ? ["Merged"] : repos.length > 3 ? [...repos.slice(0, 2), "Other repos"] : repos;
  const counts = rows.map((r, i) => names.map((name, k) => {
    if (!r || !isCount(r.merges)) return null;
    if (!breakdown) return r.merges;
    const parts = groups[i] ?? {};
    if (k === 2 && repos.length > 3) return repos.slice(2).reduce((n, key) => n + (parts[key] ?? 0), 0);
    return parts[name] ?? 0;
  }));
  const cycle = rows.map(r => stages.map((_, i) => hours(r?.stage_seconds?.[i + 1])));
  return { times, names, counts, cycle, medians: rows.map(r => hours(r?.median_cycle_seconds)) };
}

type ChartProps = {
  times: number[]; names: string[]; values: Value[][]; medians?: Value[];
};

function Plot({ times, names, values, medians }: ChartProps) {
  const title = medians ? "Cycle hours by stage" : "Deliverables per hour";
  const [hidden, hide] = useState<number[]>([]);
  const [index, select] = useState(times.length - 1);
  const [open, show] = useState(false);
  const id = useId();
  const color = (k: number) => (medians ? stageColors[k] : seriesColors[k]) ?? "currentColor";
  const total = (row: Value[], n: number) => row.slice(0, n).reduce<number>((sum,v) => sum + (v ?? 0), 0);
  const peak = Math.max(1, ...values.map(row => total(row, names.length)), ...(medians ?? []).filter(valid));
  const x = (i: number) => 10 + 20 * i;
  const y = (n: number) => 164 - n * 152 / peak;
  const text = (v: Value) => medians ? label(v) : String(v ?? "unavailable");
  const describe = names.map((name, k) => name + " " + text(values[index][k]));
  const available = (k: number) => k < 0 ? medians?.some(valid)
    : values.some(row => medians ? row.slice(0,k+1).every(valid) : valid(row[k]));
  const unavailable = medians && values.every(row => !row.some(valid));

  function area(k: number) {
    const result = [];
    const line = k === -1;
    const value = (i: number) => line ? medians![i] : total(values[i], k + 1);
    const present = (i: number) => line ? valid(medians![i]) : values[i].slice(0, k + 1).every(valid);
    for (let i = 0; i < times.length; i++) {
      if (!present(i)) continue;
      const top = x(i) + "," + y(value(i)!);
      if (i && present(i - 1)) {
        const edge = x(i-1) + "," + y(value(i-1)!);
        if (!line) result.push(<polygon key={"fill"+i} fillOpacity="var(--chart-fill-stage)"
          points={edge+" "+top+" "+x(i)+","+y(total(values[i],k))+" "+x(i-1)+","+y(total(values[i-1],k))} />);
        if (!line) result.push(<polyline key={"edge"+i} points={edge+" "+top} fill="none"
          stroke="var(--ink)" strokeWidth="3" vectorEffect="non-scaling-stroke" />);
        result.push(<polyline key={i} points={edge+" "+top} fill="none" stroke="currentColor"
          strokeWidth={line ? 2 : 1.4} vectorEffect="non-scaling-stroke" strokeDasharray={line ? "5 3" : undefined} />);
      } else result.push(<circle key={i} cx={x(i)} cy={y(value(i)!)} r="3" stroke="var(--ink)" />);
    }
    return result;
  }
  // Separate labels even when two adjacent stage durations are close to zero.
  let bottom = 160;
  const ends = values[values.length - 1];
  const labels = names.map((_, k) => {
    const level = y(total(ends, k + 1));
    const position = Math.max(12 + (names.length - k - 1) * 18, Math.min(bottom, level));
    bottom = position - 18;
    return position;
  });
  const inspect = (n: number) => { select(Math.min(times.length - 1, Math.max(0, n))); show(true); };
  function pointAt(event: React.MouseEvent<HTMLDivElement>) {
    const box = event.currentTarget.getBoundingClientRect();
    inspect(Math.floor((event.clientX - box.left) * times.length / box.width));
  }
  return (
    <section className="hourly-plot">
      <h3>{title}</h3>
      <div>{medians ? "Median cycle " + label(medians[index]) : "Merged pull requests"} · {stamp(times[index])} UTC</div>
      <div className="hourly-frame" role="slider" aria-label={title} tabIndex={0}
        aria-valuemin={0} aria-valuemax={times.length - 1} aria-valuenow={index}
        aria-valuetext={[stamp(times[index]), ...(medians ? ["Median " + label(medians[index])] : []), ...describe].join(", ")} aria-describedby={open ? id : undefined}
        onFocus={() => show(true)} onBlur={() => show(false)}
        onKeyDown={e => {
          if (e.key === "Escape") { show(false); return; }
          const move = new Map([["ArrowLeft", index-1], ["ArrowRight", index+1], ["ArrowDown", index-1],
            ["ArrowUp", index+1], ["Home", 0], ["End", times.length-1]]);
          if (move.has(e.key)) { e.preventDefault(); inspect(move.get(e.key)!); }
        }}
        onPointerMove={e => { if (e.pointerType === "mouse") pointAt(e); }}
        onPointerLeave={e => { if (e.pointerType === "mouse" && !e.currentTarget.matches(":focus")) show(false); }}
        onClick={pointAt}>
        <span className="hourly-max" aria-hidden="true">{medians ? label(peak) : peak}</span>
        <svg viewBox="0 0 480 174" width="100%" height="174" preserveAspectRatio="none" aria-hidden="true">
          <line x2="480" y1="12" y2="12" stroke="var(--ch-available)" strokeDasharray="1 5" />
          <line x2="480" y1="164" y2="164" stroke="var(--ch-ceiling)" />
          {names.map((name,k) => !hidden.includes(k) &&
            <g key={name} fill={color(k)} color={color(k)}>
              {medians ? area(k) : values.map((row,i) => valid(row[k]) &&
                <rect key={i} x={x(i)-6} width="12" rx="1" y={y(total(row,k+1))} height={164-y(row[k])} />)}
            </g>)}
          {medians && !hidden.includes(-1) && <g fill="currentColor">{area(-1)}</g>}
          <line x1={x(index)} x2={x(index)} y2="174" stroke="currentColor" />
        </svg>
        {medians && names.map((name, k) => !hidden.includes(k) && ends.slice(0, k+1).every(valid) &&
          <span key={name} aria-hidden="true" className="hourly-number" style={{ top: labels[k] - 9 }}>{k+1}</span>)}
        {open && <ul role="tooltip" id={id} style={index < 12 ? { left: "auto", right: 4 } : undefined}>{describe.map(item => <li key={item}>{item}</li>)}</ul>}
      </div>
      <div className="hourly-range"><span>{stamp(times[0]).slice(-5)}</span><span>{stamp(times[23]).slice(-5)}</span></div>
      {unavailable && <p>Stage durations unavailable.</p>}
      <div className="hourly-key">
        {(medians ? ["Median", ...names] : names).map((name, i) => {
          const k = medians ? i-1 : i;
          return <button key={name} type="button" disabled={!available(k)} aria-pressed={available(k) && !hidden.includes(k)}
            onClick={() => hide(hidden.includes(k) ? hidden.filter(v => v !== k) : [...hidden,k])}>
            <span aria-hidden="true" className={k < 0 ? "median-key" : undefined} style={k < 0 ? undefined : { background: color(k) }} />
            {medians && k >= 0 ? k+1 + " " : ""}{name}
          </button>;
        })}
      </div>
    </section>
  );
}

export function DeliveryCharts(props: HourlyDelivery) {
  const data = prepare(props);
  if (!data) return <p>No hourly samples available.</p>;
  const { times, names, cycle, counts, medians } = data;
  return (
    <div className="hourly-charts">
      <div className="hourly-note">24 hours ending at the latest recorded merge · Repository filter applies to both charts</div>
      <Plot times={times} names={names} values={counts} />
      <Plot times={times} names={stages} values={cycle} medians={medians} />
      <div className="visually-hidden"><table>
        <caption>Hourly delivery data</caption>
        <thead><tr>{["UTC", ...names, "Median", ...stages].map((name,i) => <th scope="col" key={i}>{name}</th>)}</tr></thead>
        <tbody>{times.map((t,i) => <tr key={t}>
          <th scope="row">{stamp(t)}</th>
          {counts[i].map((n,k) => <td key={k}>{n ?? "unavailable"}</td>)}
          {[medians[i], ...cycle[i]].map((n,k) => <td key={k}>{label(n)}</td>)}
        </tr>)}</tbody>
      </table></div>
    </div>
  );
}
