"use client";

import { useRef } from "react";
import { FACETS, type SearchResult } from "@/lib/api";
import { formatClock } from "@/lib/format";
import TagChip from "./TagChip";

export default function ResultCard({ result }: { result: SearchResult }) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const { video, segments, score } = result;

  const seek = (start: number) => {
    const el = videoRef.current;
    if (!el) return;
    el.currentTime = start;
    void el.play().catch(() => undefined); // autoplay may be blocked; the seek still applies
    el.scrollIntoView({ behavior: "smooth", block: "nearest" });
  };

  return (
    <article className="overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-sm">
      <header className="flex items-baseline justify-between gap-2 px-4 pt-3">
        <h3 className="truncate font-medium text-zinc-900" title={video.filename}>
          {video.filename}
        </h3>
        <span className="shrink-0 text-xs text-zinc-500">
          {formatClock(video.durationSec)} · score {score.toFixed(2)}
        </span>
      </header>

      <div className="grid gap-3 p-4 md:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)]">
        <video
          ref={videoRef}
          src={video.url}
          controls
          preload="metadata"
          className="aspect-video w-full rounded-lg bg-black"
        />

        <ul className="max-h-80 space-y-2 overflow-y-auto pr-1">
          {segments.map((s) => (
            <li key={`${s.start}-${s.end}`}>
              <button
                type="button"
                onClick={() => seek(s.start)}
                className="flex w-full gap-3 rounded-lg p-1.5 text-left hover:bg-zinc-50"
              >
                {s.thumbUrl ? (
                  // eslint-disable-next-line @next/next/no-img-element -- presigned S3 URLs, no optimisation wanted
                  <img
                    src={s.thumbUrl}
                    alt=""
                    className="h-14 w-24 shrink-0 rounded object-cover"
                    loading="lazy"
                  />
                ) : (
                  <div className="h-14 w-24 shrink-0 rounded bg-zinc-100" />
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 text-xs">
                    <span className="font-mono font-medium text-blue-700">
                      {formatClock(s.start)}–{formatClock(s.end)}
                    </span>
                    <span className="text-zinc-400">{s.score.toFixed(2)}</span>
                  </div>
                  <p className="line-clamp-2 text-sm text-zinc-700">{s.caption}</p>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {FACETS.flatMap((f) =>
                      (s.tags?.[f] ?? []).map((n) => <TagChip key={`${f}:${n}`} facet={f} label={n} />),
                    )}
                  </div>
                </div>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </article>
  );
}
