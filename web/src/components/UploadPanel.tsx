"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, type VideoItem, type VideoStatus } from "@/lib/api";
import { formatBytes, formatClock } from "@/lib/format";
import { startUpload, UploadCancelled, type UploadHandle } from "@/lib/upload";

const POLL_MS = 3000;

type Phase = "starting" | "uploading" | "cancelled" | "error" | VideoStatus;

interface UploadItem {
  localId: string;
  file: File;
  loaded: number;
  phase: Phase;
  videoId?: string;
  error?: string;
  video?: VideoItem;
  handle?: UploadHandle;
}

const FINAL: Phase[] = ["ready", "failed", "cancelled", "error"];

const BADGE: Record<Phase, string> = {
  starting: "bg-zinc-100 text-zinc-700",
  uploading: "bg-blue-100 text-blue-800",
  uploaded: "bg-indigo-100 text-indigo-800",
  processing: "bg-amber-100 text-amber-800",
  ready: "bg-emerald-100 text-emerald-800",
  failed: "bg-red-100 text-red-800",
  error: "bg-red-100 text-red-800",
  cancelled: "bg-zinc-200 text-zinc-600",
};

export default function UploadPanel({ onVideoReady }: { onVideoReady: () => void }) {
  const [items, setItems] = useState<UploadItem[]>([]);
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const patch = useCallback((localId: string, p: Partial<UploadItem>) => {
    setItems((xs) => xs.map((x) => (x.localId === localId ? { ...x, ...p } : x)));
  }, []);

  const addFiles = useCallback(
    (files: FileList | File[]) => {
      const videos = [...files].filter((f) => f.type.startsWith("video/") || !f.type);
      for (const file of videos) {
        const localId = crypto.randomUUID();
        const handle = startUpload(
          file,
          (loaded) => patch(localId, { loaded, phase: "uploading" }),
          (videoId) => patch(localId, { videoId, phase: "uploading" }),
        );
        setItems((xs) => [{ localId, file, loaded: 0, phase: "starting", handle }, ...xs]);
        handle.done.then(
          () => patch(localId, { phase: "uploaded", loaded: file.size }),
          (err: unknown) =>
            patch(
              localId,
              err instanceof UploadCancelled
                ? { phase: "cancelled" }
                : { phase: "error", error: err instanceof Error ? err.message : String(err) },
            ),
        );
      }
    },
    [patch],
  );

  // Poll processing status for uploaded videos until they are ready or failed.
  const pendingIds = items
    .filter((x) => x.videoId && (x.phase === "uploaded" || x.phase === "processing"))
    .map((x) => x.videoId!)
    .join(",");

  useEffect(() => {
    if (!pendingIds) return;
    const timer = setInterval(async () => {
      try {
        const { items: videos } = await api.videosByIds(pendingIds.split(","));
        setItems((xs) =>
          xs.map((x) => {
            const v = videos.find((vv) => vv.id === x.videoId);
            if (!v || FINAL.includes(x.phase)) return x;
            return { ...x, video: v, phase: v.status, error: v.error ?? undefined };
          }),
        );
        if (videos.some((v) => v.status === "ready")) onVideoReady();
      } catch {
        /* transient; next tick retries */
      }
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [pendingIds, onVideoReady]);

  return (
    <section className="rounded-xl border border-zinc-200 bg-white p-4 shadow-sm">
      <h2 className="mb-3 text-sm font-semibold uppercase tracking-wide text-zinc-500">Upload</h2>
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          addFiles(e.dataTransfer.files);
        }}
        onClick={() => inputRef.current?.click()}
        className={`cursor-pointer rounded-lg border-2 border-dashed p-6 text-center text-sm transition ${
          dragging ? "border-blue-500 bg-blue-50" : "border-zinc-300 hover:border-zinc-400"
        }`}
      >
        <p className="font-medium text-zinc-700">Drop videos here or click to choose</p>
        <p className="mt-1 text-xs text-zinc-500">Large files upload in parts straight to S3</p>
        <input
          ref={inputRef}
          type="file"
          accept="video/*"
          multiple
          hidden
          onChange={(e) => {
            if (e.target.files) addFiles(e.target.files);
            e.target.value = "";
          }}
        />
      </div>

      {items.length > 0 && (
        <ul className="mt-3 space-y-2">
          {items.map((x) => {
            const pct = x.file.size ? Math.round((x.loaded / x.file.size) * 100) : 0;
            const uploading = x.phase === "starting" || x.phase === "uploading";
            return (
              <li key={x.localId} className="rounded-lg border border-zinc-100 p-2 text-sm">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium" title={x.file.name}>
                    {x.file.name}
                  </span>
                  <span className={`shrink-0 rounded-full px-2 py-0.5 text-xs ${BADGE[x.phase]}`}>
                    {x.phase}
                  </span>
                </div>
                <div className="mt-1 flex items-center gap-2 text-xs text-zinc-500">
                  <span>{formatBytes(x.file.size)}</span>
                  {x.video?.durationSec != null && <span>· {formatClock(x.video.durationSec)}</span>}
                  {x.video?.status === "ready" && <span>· {x.video.segmentCount} segments</span>}
                  {uploading && (
                    <button
                      onClick={() => x.handle?.cancel()}
                      className="ml-auto text-red-600 hover:underline"
                    >
                      Cancel
                    </button>
                  )}
                </div>
                {uploading && (
                  <div className="mt-1 h-1.5 overflow-hidden rounded bg-zinc-100">
                    <div className="h-full bg-blue-500 transition-all" style={{ width: `${pct}%` }} />
                  </div>
                )}
                {x.error && <p className="mt-1 text-xs text-red-600">{x.error}</p>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
