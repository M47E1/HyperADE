/** Browser client for the standalone drop protocol. No runtime imports. */
export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_CHUNK = 16 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const HEADER_SESSION = "X-HyperADE-Drop-Session";
export const HEADER_OFFSET = "X-HyperADE-Drop-Offset";

const SESSION = /^[0-9a-f]{32}$/;
const NODE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const TEMP_PREFIX = ".hyperade-drop-";
const DEVICE = /^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)$/i;

export type DropReceipt = {
  ok: true;
  node_id: string;
  name: string;
  size: number;
  saved_at: number;
};

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function safeName(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 160 &&
    !/[<>:"/\\|?*\x00-\x1f\uD800-\uDFFF]/u.test(value) && !/[ .]$/.test(value) &&
    !DEVICE.test(value.split(".", 1)[0].trimEnd()) &&
    !value.toLowerCase().startsWith(TEMP_PREFIX) &&
    !/\.(?:lnk|url|scf|pif)$/i.test(value);
}

export function validDropReceipt(value: unknown): value is DropReceipt {
  return record(value) && value.ok === true &&
    typeof value.node_id === "string" && NODE.test(value.node_id) && safeName(value.name) &&
    typeof value.size === "number" && Number.isSafeInteger(value.size) &&
    value.size > 0 && value.size <= MAX_FILE &&
    typeof value.saved_at === "number" && Number.isFinite(value.saved_at) && value.saved_at > 0;
}

type Entry = {
  isFile: boolean;
  isDirectory: boolean;
};
type FileEntry = Entry & { file(ok: (file: File) => void, fail: (error: DOMException) => void): void };
type Reader = { readEntries(ok: (entries: Entry[]) => void, fail: (error: DOMException) => void): void };
type DirectoryEntry = Entry & { createReader(): Reader };

/** Capture DataTransfer entries before the first await; drain all Chromium batches. */
export async function filesFromDrop(transfer: DataTransfer): Promise<File[]> {
  const fallback = Array.from(transfer.files);
  const roots = Array.from(transfer.items).filter(item => item.kind === "file").map(item => {
    const chromium = item as unknown as { webkitGetAsEntry?(): Entry | null };
    return { entry: chromium.webkitGetAsEntry?.(), file: item.getAsFile() };
  });
  if (!roots.some(root => root.entry || root.file)) return fallback;

  const found: File[] = [];
  async function walk(entry: Entry): Promise<void> {
    if (entry.isFile) {
      found.push(await new Promise<File>((ok, fail) => (entry as FileEntry).file(ok, fail)));
    } else if (entry.isDirectory) {
      const reader = (entry as DirectoryEntry).createReader();
      for (;;) {
        const batch = await new Promise<Entry[]>((ok, fail) => reader.readEntries(ok, fail));
        if (!batch.length) break;
        for (const child of batch) await walk(child);
      }
    }
  }
  for (const root of roots) {
    if (root.entry) await walk(root.entry);
    else if (root.file) found.push(root.file);
  }
  return found;
}

export type UploadOptions = {
  baseUrl: string;
  signal?: AbortSignal;
  onProgress?: (received: number, total: number) => void;
  fetcher?: typeof fetch;
};

export async function uploadFileInChunks(file: File, options: UploadOptions): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new RangeError("Drop size is outside the supported range");
  }
  const { signal, onProgress } = options;
  const request = options.fetcher ?? fetch;
  const base = options.baseUrl.replace(/\/+$/, "");
  let session: string | undefined;
  async function send(action: string, body: BodyInit, headers: Record<string, string>,
                      requestSignal?: AbortSignal): Promise<unknown> {
    const response = await request(base + "/" + action, {
      method: "POST", headers, body, signal: requestSignal, redirect: "error", cache: "no-store",
    });
    if (!response.ok) throw new Error("Drop " + action + " failed (HTTP " + response.status + ")");
    return response.json() as Promise<unknown>;
  }

  const json = { "Content-Type": "application/json" };
  try {
    const init = await send("init", JSON.stringify({ name: file.name, size: file.size }), json, signal);
    if (record(init) && typeof init.session_id === "string" && SESSION.test(init.session_id)) {
      session = init.session_id;
    }
    if (!session || !record(init) || !safeName(init.name) ||
        typeof init.node_id !== "string" || !NODE.test(init.node_id) || init.size !== file.size ||
        typeof init.chunk_size !== "number" || !Number.isSafeInteger(init.chunk_size) ||
        init.chunk_size <= 0 || init.chunk_size > MAX_CHUNK) {
      throw new Error("Invalid drop session response");
    }
    const chunkSize = init.chunk_size;
    onProgress?.(0, file.size);
    for (let offset = 0; offset < file.size;) {
      const next = Math.min(offset + chunkSize, file.size);
      const result = await send("chunk", file.slice(offset, next), {
        "Content-Type": "application/octet-stream",
        [HEADER_SESSION]: session,
        [HEADER_OFFSET]: String(offset),
      }, signal);
      if (!record(result) || result.ok !== true || result.session_id !== session ||
          result.received !== next || result.size !== file.size) {
        throw new Error("Invalid drop chunk response");
      }
      offset = next;
      onProgress?.(offset, file.size);
    }
    const receipt = await send("finish", JSON.stringify({ session_id: session }), json, signal);
    if (!validDropReceipt(receipt) || receipt.size !== file.size || receipt.node_id !== init.node_id) {
      throw new Error("Invalid drop receipt");
    }
    return receipt;
  } catch (error) {
    if (session) {
      // Abort only the upload; send cleanup on a separate, bounded request.
      const cleanup = new AbortController();
      const timer = setTimeout(() => cleanup.abort(), 5_000);
      try {
        await send("cancel", JSON.stringify({ session_id: session }), json, cleanup.signal);
      } catch {
        // The server reaps idle sessions if cancellation cannot be delivered.
      } finally {
        clearTimeout(timer);
      }
    }
    throw error;
  }
}
