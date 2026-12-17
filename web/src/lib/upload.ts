// Multipart upload straight to S3 with presigned part URLs (README D12).

import { api, type CompletedPart, type UploadInit } from "./api";

const CONCURRENCY = 4;
const MAX_ATTEMPTS = 3;

export interface UploadHandle {
  /** Resolves with the videoId once S3 has the whole file and the API queued it. */
  done: Promise<string>;
  cancel: () => void;
}

export class UploadCancelled extends Error {
  constructor() {
    super("Upload cancelled");
  }
}

/** PUT one part with XHR (fetch has no upload progress). Resolves with the ETag. */
function putPart(
  url: string,
  body: Blob,
  onProgress: (loaded: number) => void,
  signal: AbortSignal,
): Promise<string> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const onAbort = () => xhr.abort();
    signal.addEventListener("abort", onAbort, { once: true });
    xhr.open("PUT", url);
    xhr.upload.onprogress = (e) => onProgress(e.loaded);
    xhr.onload = () => {
      signal.removeEventListener("abort", onAbort);
      const etag = xhr.getResponseHeader("ETag");
      if (xhr.status >= 200 && xhr.status < 300 && etag) resolve(etag);
      else if (!etag && xhr.status < 300)
        reject(new Error("S3 response had no ETag header (check bucket CORS ExposeHeaders)"));
      else reject(new Error(`part upload failed: HTTP ${xhr.status}`));
    };
    xhr.onerror = () => {
      signal.removeEventListener("abort", onAbort);
      reject(new Error("network error while uploading a part"));
    };
    xhr.onabort = () => reject(new UploadCancelled());
    xhr.send(body);
  });
}

async function uploadParts(
  file: File,
  init: UploadInit,
  onProgress: (loadedBytes: number) => void,
  signal: AbortSignal,
): Promise<CompletedPart[]> {
  const loaded = new Map<number, number>();
  const report = () => onProgress([...loaded.values()].reduce((a, b) => a + b, 0));
  const queue = [...init.parts];
  const done: CompletedPart[] = [];

  const worker = async () => {
    for (let p = queue.shift(); p; p = queue.shift()) {
      const start = (p.partNumber - 1) * init.partSize;
      const blob = file.slice(start, Math.min(start + init.partSize, file.size));
      for (let attempt = 1; ; attempt++) {
        if (signal.aborted) throw new UploadCancelled();
        try {
          const etag = await putPart(
            p.url,
            blob,
            (n) => {
              loaded.set(p!.partNumber, n);
              report();
            },
            signal,
          );
          loaded.set(p.partNumber, blob.size);
          report();
          done.push({ partNumber: p.partNumber, etag });
          break;
        } catch (err) {
          if (err instanceof UploadCancelled || attempt >= MAX_ATTEMPTS) throw err;
          loaded.set(p.partNumber, 0);
          report();
        }
      }
    }
  };

  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, init.parts.length) }, worker));
  return done.sort((a, b) => a.partNumber - b.partNumber);
}

export function startUpload(
  file: File,
  onProgress: (loadedBytes: number) => void,
  onStarted: (videoId: string) => void,
): UploadHandle {
  const controller = new AbortController();

  const done = (async () => {
    const init = await api.initUpload(file);
    onStarted(init.videoId);
    try {
      const parts = await uploadParts(file, init, onProgress, controller.signal);
      await api.completeUpload(init.videoId, init.uploadId, parts);
      return init.videoId;
    } catch (err) {
      // Stop the other in-flight parts before aborting the multipart upload.
      controller.abort();
      // Free the partial upload in S3; failure to abort must not hide the real error.
      await api.abortUpload(init.videoId, init.uploadId).catch(() => undefined);
      throw err;
    }
  })();

  return { done, cancel: () => controller.abort() };
}
