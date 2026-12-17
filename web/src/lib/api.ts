// Types and a small fetch client for the FastAPI contract (README section 5).

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").replace(
  /\/$/,
  "",
);

export const FACETS = ["environment", "action", "object"] as const;
export type Facet = (typeof FACETS)[number];
export type FacetTags = Record<Facet, string[]>;
export type Filters = Partial<Record<Facet, string[]>>;

export type VideoStatus = "uploading" | "uploaded" | "processing" | "ready" | "failed";

export interface PartUrl {
  partNumber: number;
  url: string;
}

export interface UploadInit {
  videoId: string;
  uploadId: string;
  key: string;
  partSize: number;
  parts: PartUrl[];
}

export interface CompletedPart {
  partNumber: number;
  etag: string;
}

export interface VideoItem {
  id: string;
  filename: string;
  status: VideoStatus;
  error: string | null;
  durationSec: number | null;
  segmentCount: number;
  createdAt: string;
}

export interface VideoList {
  total: number;
  items: VideoItem[];
}

export interface TagInfo {
  id: string;
  name: string;
  status: "seed" | "discovered";
  segmentHours: number;
  videoCount: number;
}

export interface TagsResponse {
  facets: Record<Facet, TagInfo[]>;
}

export interface SearchRequest {
  filters?: Filters;
  q?: string;
  page: number;
  pageSize: number;
}

export interface SegmentHit {
  start: number;
  end: number;
  score: number;
  caption: string;
  tags: FacetTags;
  thumbUrl: string | null;
}

export interface SearchResult {
  video: { id: string; filename: string; durationSec: number | null; url: string };
  score: number;
  segments: SegmentHit[];
}

export interface SearchResponse {
  metrics: { segmentHours: number; videoHours: number; videoCount: number };
  page: number;
  pageSize: number;
  total: number;
  /** filters = hard (chips); boosts = tags read from the free text, ranking only. */
  interpreted: { filters: Filters; boosts?: Filters; residual: string };
  results: SearchResult[];
}

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number | null,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...init?.headers },
    });
  } catch {
    throw new ApiError(`Cannot reach the API at ${API_URL}. Is it running?`, null);
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      /* body was not JSON; keep statusText */
    }
    throw new ApiError(`${res.status} ${detail}`, res.status);
  }
  return (await res.json()) as T;
}

const post = <T>(path: string, body: unknown, signal?: AbortSignal) =>
  request<T>(path, { method: "POST", body: JSON.stringify(body), signal });

export const api = {
  health: () => request<{ ok: boolean }>("/health"),
  initUpload: (file: File) =>
    post<UploadInit>("/uploads/init", {
      filename: file.name,
      sizeBytes: file.size,
      contentType: file.type || "video/mp4",
    }),
  completeUpload: (videoId: string, uploadId: string, parts: CompletedPart[]) =>
    post<{ videoId: string; status: VideoStatus }>(`/uploads/${videoId}/complete`, {
      uploadId,
      parts,
    }),
  abortUpload: (videoId: string, uploadId: string) =>
    post<unknown>(`/uploads/${videoId}/abort`, { uploadId }),
  videosByIds: (ids: string[]) =>
    request<VideoList>(`/videos?ids=${ids.map(encodeURIComponent).join(",")}`),
  tags: () => request<TagsResponse>("/tags"),
  search: (req: SearchRequest, signal?: AbortSignal) =>
    post<SearchResponse>("/search", req, signal),
};
