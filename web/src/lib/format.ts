/** "1.4 h" for an hour or more, otherwise "12 min" (or "40 s" under a minute). */
export function formatHours(hours: number): string {
  if (hours >= 1) return `${hours.toFixed(1)} h`;
  const minutes = hours * 60;
  if (minutes >= 1) return `${Math.round(minutes)} min`;
  return `${Math.round(minutes * 60)} s`;
}

/** 75 -> "1:15", 3725 -> "1:02:05" */
export function formatClock(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(sec)) return "–";
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

export function formatBytes(n: number): string {
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}
