import { FACETS, type SearchResponse } from "@/lib/api";
import { formatHours } from "@/lib/format";
import TagChip from "./TagChip";

export default function MetricsBar({ data }: { data: SearchResponse }) {
  const { segmentHours, videoHours, videoCount } = data.metrics;
  const interp = data.interpreted;
  const interpTags = FACETS.flatMap((f) => (interp?.filters?.[f] ?? []).map((n) => [f, n] as const));
  const boostTags = FACETS.flatMap((f) => (interp?.boosts?.[f] ?? []).map((n) => [f, n] as const));

  return (
    <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-sm">
      <p className="text-sm text-zinc-700">
        <span className="text-2xl font-semibold text-zinc-900">{formatHours(segmentHours)}</span>{" "}
        of matching footage across <span className="font-semibold">{videoCount}</span>{" "}
        {videoCount === 1 ? "video" : "videos"}{" "}
        <span className="text-zinc-500">({formatHours(videoHours)} total)</span>
      </p>
      {interpTags.length > 0 && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-xs text-zinc-500">
          <span>Filtered by:</span>
          {interpTags.map(([f, n]) => (
            <TagChip key={`${f}:${n}`} facet={f} label={n} />
          ))}
        </div>
      )}
      {(boostTags.length > 0 || interp?.residual) && (
        <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs text-zinc-500">
          <span title="Tags read from your text. They rank matching segments higher but never exclude results.">
            Ranked higher if tagged:
          </span>
          {boostTags.map(([f, n]) => (
            <TagChip key={`boost:${f}:${n}`} facet={f} label={n} />
          ))}
          {interp?.residual && (
            <span className="rounded-full border border-zinc-200 bg-zinc-50 px-2 py-0.5 italic">
              “{interp.residual}”
            </span>
          )}
        </div>
      )}
    </div>
  );
}
