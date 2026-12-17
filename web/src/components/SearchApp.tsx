"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  API_URL,
  ApiError,
  FACETS,
  type Facet,
  type Filters,
  type SearchResponse,
  type TagsResponse,
} from "@/lib/api";
import FilterPanel from "./FilterPanel";
import MetricsBar from "./MetricsBar";
import ResultCard from "./ResultCard";
import UploadPanel from "./UploadPanel";

const PAGE_SIZE = 10;

function cleanFilters(f: Filters): Filters {
  const out: Filters = {};
  for (const facet of FACETS) if (f[facet]?.length) out[facet] = f[facet];
  return out;
}

export default function SearchApp() {
  const [tags, setTags] = useState<TagsResponse | null>(null);
  const [tagsError, setTagsError] = useState<string | null>(null);
  const [filters, setFilters] = useState<Filters>({});
  const [query, setQuery] = useState(""); // text box
  const [submittedQuery, setSubmittedQuery] = useState(""); // text actually searched
  const [page, setPage] = useState(1);
  const [data, setData] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const inflight = useRef<AbortController | null>(null);

  const loadTags = useCallback(async () => {
    try {
      setTags(await api.tags());
      setTagsError(null);
    } catch (e) {
      setTagsError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  const runSearch = useCallback(async (f: Filters, q: string, p: number) => {
    inflight.current?.abort();
    const controller = new AbortController();
    inflight.current = controller;
    setLoading(true);
    setError(null);
    try {
      const res = await api.search(
        { filters: cleanFilters(f), q: q.trim() || undefined, page: p, pageSize: PAGE_SIZE },
        controller.signal,
      );
      if (!controller.signal.aborted) setData(res);
    } catch (e) {
      if (controller.signal.aborted) return;
      setError(e instanceof ApiError || e instanceof Error ? e.message : String(e));
    } finally {
      if (inflight.current === controller) setLoading(false);
    }
  }, []);

  // Initial load: tags + an unfiltered search (lists everything indexed). State is set
  // only in promise callbacks; `loading` starts true for this first request.
  useEffect(() => {
    const controller = new AbortController();
    inflight.current = controller;
    api.tags().then(
      (t) => setTags(t),
      (e: unknown) => setTagsError(e instanceof Error ? e.message : String(e)),
    );
    api
      .search({ filters: {}, page: 1, pageSize: PAGE_SIZE }, controller.signal)
      .then(
        (res) => setData(res),
        (e: unknown) => {
          if (!controller.signal.aborted) setError(e instanceof Error ? e.message : String(e));
        },
      )
      .finally(() => {
        if (inflight.current === controller) setLoading(false);
      });
    return () => controller.abort();
  }, []);

  const toggle = (facet: Facet, name: string) => {
    const cur = filters[facet] ?? [];
    const next = { ...filters, [facet]: cur.includes(name) ? cur.filter((n) => n !== name) : [...cur, name] };
    setFilters(next);
    setPage(1);
    void runSearch(next, submittedQuery, 1);
  };

  const clearFilters = () => {
    setFilters({});
    setPage(1);
    void runSearch({}, submittedQuery, 1);
  };

  const submit = () => {
    setSubmittedQuery(query);
    setPage(1);
    void runSearch(filters, query, 1);
  };

  const goTo = (p: number) => {
    setPage(p);
    void runSearch(filters, submittedQuery, p);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const totalPages = data ? Math.max(1, Math.ceil(data.total / data.pageSize)) : 1;

  return (
    <div className="mx-auto w-full max-w-7xl px-4 py-6">
      <header className="mb-6">
        <h1 className="text-2xl font-semibold text-zinc-900">Video Search</h1>
        <p className="text-sm text-zinc-500">
          Find moments in long videos by environment, action and object tags, or describe them in
          words.
        </p>
      </header>

      <div className="grid gap-6 lg:grid-cols-[320px_minmax(0,1fr)]">
        <aside className="space-y-6">
          <UploadPanel onVideoReady={loadTags} />
          <FilterPanel
            tags={tags}
            tagsError={tagsError}
            selected={filters}
            onToggle={toggle}
            onClear={clearFilters}
          />
        </aside>

        <main className="space-y-4">
          <form
            onSubmit={(e) => {
              e.preventDefault();
              submit();
            }}
            className="flex gap-2"
          >
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="e.g. someone scrubbing a grill grate in a kitchen sink"
              className="min-w-0 flex-1 rounded-lg border border-zinc-300 bg-white px-3 py-2 text-sm outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-100"
            />
            <button
              type="submit"
              disabled={loading}
              className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-60"
            >
              {loading ? "Searching…" : "Search"}
            </button>
          </form>

          {error && (
            <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800">
              <p className="font-medium">Search failed</p>
              <p className="mt-1">{error}</p>
              <p className="mt-1 text-xs text-red-600">API: {API_URL}</p>
            </div>
          )}

          {data && !error && (
            <>
              <MetricsBar data={data} />

              {data.results.length === 0 ? (
                <div className="rounded-xl border border-dashed border-zinc-300 p-10 text-center text-sm text-zinc-500">
                  No matching footage. Try fewer filters or different words.
                </div>
              ) : (
                <div className={`space-y-4 ${loading ? "opacity-60" : ""}`}>
                  {data.results.map((r) => (
                    <ResultCard key={r.video.id} result={r} />
                  ))}
                </div>
              )}

              {data.total > data.pageSize && (
                <nav className="flex items-center justify-center gap-3 text-sm">
                  <button
                    onClick={() => goTo(page - 1)}
                    disabled={page <= 1 || loading}
                    className="rounded-lg border border-zinc-300 px-3 py-1.5 disabled:opacity-40"
                  >
                    Prev
                  </button>
                  <span className="text-zinc-600">
                    page {page} of {totalPages}
                  </span>
                  <button
                    onClick={() => goTo(page + 1)}
                    disabled={page >= totalPages || loading}
                    className="rounded-lg border border-zinc-300 px-3 py-1.5 disabled:opacity-40"
                  >
                    Next
                  </button>
                </nav>
              )}
            </>
          )}

          {!data && !error && loading && <p className="text-sm text-zinc-500">Loading…</p>}
        </main>
      </div>
    </div>
  );
}
