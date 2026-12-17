"use client";

import { FACETS, type Facet, type Filters, type TagsResponse } from "@/lib/api";
import { formatHours } from "@/lib/format";
import TagChip, { FACET_LABEL } from "./TagChip";

export default function FilterPanel({
  tags,
  tagsError,
  selected,
  onToggle,
  onClear,
}: {
  tags: TagsResponse | null;
  tagsError: string | null;
  selected: Filters;
  onToggle: (facet: Facet, name: string) => void;
  onClear: () => void;
}) {
  const anySelected = FACETS.some((f) => (selected[f]?.length ?? 0) > 0);

  return (
    <section className="rounded-xl border border-zinc-200 bg-white p-4 shadow-sm">
      <div className="mb-1 flex items-center justify-between">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-zinc-500">Filters</h2>
        {anySelected && (
          <button onClick={onClear} className="text-xs text-blue-600 hover:underline">
            Clear filters
          </button>
        )}
      </div>
      <p className="mb-3 text-xs text-zinc-500">
        Any tag within a group (OR); every group you use (AND), in the same moment of the video.
      </p>

      {tagsError && <p className="text-xs text-red-600">{tagsError}</p>}
      {!tags && !tagsError && <p className="text-xs text-zinc-400">Loading tags…</p>}

      {tags &&
        FACETS.map((facet) => {
          const list = [...(tags.facets[facet] ?? [])].sort(
            (a, b) => b.segmentHours - a.segmentHours || a.name.localeCompare(b.name),
          );
          return (
            <div key={facet} className="mb-4 last:mb-0">
              <h3 className="mb-1.5 text-xs font-medium text-zinc-700">{FACET_LABEL[facet]}</h3>
              {list.length === 0 ? (
                <p className="text-xs text-zinc-400">No tags yet</p>
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {list.map((t) => (
                    <TagChip
                      key={t.id}
                      facet={facet}
                      label={t.segmentHours > 0 ? `${t.name} · ${formatHours(t.segmentHours)}` : t.name}
                      active={selected[facet]?.includes(t.name) ?? false}
                      onClick={() => onToggle(facet, t.name)}
                      title={`${t.videoCount} video(s)${t.status === "discovered" ? " · discovered tag" : ""}`}
                    />
                  ))}
                </div>
              )}
            </div>
          );
        })}
    </section>
  );
}
