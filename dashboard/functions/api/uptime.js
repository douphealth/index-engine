// The engine's heartbeats per hour for the uptime strip: GET /api/uptime?days=14 ->
// {days, buckets: [{start, ticks, busy}]}, oldest first, one bucket for every hour (0 ticks = the PC was silent).
// ticks counts every heartbeat in the hour; busy counts those sent while a run held the PC's lock.
import { handle, HOUR_MS, json } from "../../lib/http.js";

export const onRequestGet = handle(async ({ request, env }) => {
  const asked = Number(new URL(request.url).searchParams.get("days") || 14);
  const days = Number.isFinite(asked) ? Math.min(14, Math.max(1, Math.round(asked))) : 14;
  const end = Math.floor(Date.now() / HOUR_MS) * HOUR_MS;           // the start of the current hour
  const first = end - (days * 24 - 1) * HOUR_MS;
  const { results } = await env.DB.prepare(
    "SELECT substr(at, 1, 13) AS hour, COUNT(*) AS ticks, SUM(busy) AS busy FROM heartbeats WHERE at >= ? GROUP BY hour"
  ).bind(new Date(first).toISOString()).all();
  const byHour = new Map(results.map((r) => [r.hour, r]));
  const buckets = [];
  for (let t = first; t <= end; t += HOUR_MS) {
    const start = new Date(t).toISOString();
    const r = byHour.get(start.slice(0, 13));
    buckets.push({ start, ticks: r ? Number(r.ticks) : 0, busy: r ? Number(r.busy || 0) : 0 });
  }
  return json({ days, buckets });
});
