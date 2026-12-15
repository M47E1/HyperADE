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
const INVALID = /[<>:"/\\|?*\x00-\x1f]/g;
const reserved = (name: string) => DEVICE.test(name.split(".", 1)[0].replace(/ +$/, ""));
const encoder = new TextEncoder();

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
    !reserved(value) &&
    !value.toLowerCase().startsWith(TEMP_PREFIX) &&
    !/\.(?:lnk|url|scf|pif)$/i.test(value);
}

// Keep in sync with the receiver's clean_drop_name, including both filesystem budgets.
function cleanDropName(raw: string) {
  if ([...raw].length > 2048 || /[\uD800-\uDFFF]/u.test(raw)) return "";
  const leaf = raw.split(/[/\\]/).at(-1)!.replace(/^ +|[ .]+$/g, "");
  if (!leaf || leaf.toLowerCase().startsWith(TEMP_PREFIX)) return "";
  const name = leaf.replace(INVALID, "_");
  const dot = name.lastIndexOf(".");
  const ext = dot < 0 ? "" : name.slice(dot);
  const stem = dot < 0 ? name : name.slice(0, dot);
  const extBytes = encoder.encode(ext).length;
  if (ext.length > 154 || extBytes > 249 || /\.(?:lnk|url|scf|pif)$/i.test(ext)) return "";
  function fit(head: string) {
    let wide = 160 - ext.length, bytes = 255 - extBytes, result = "";
    for (const char of head) {
      if ((wide -= char.length) < 0 || (bytes -= encoder.encode(char).length) < 0) break;
      result += char;
    }
    return result.replace(/[ .]+$/, "") + ext;
  }
  const head = reserved(name) ? "_" + stem : stem;
  const fitted = fit(head);
  const result = reserved(fitted) ? fit("_" + head) : fitted;
  return safeName(result) ? result : "";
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
  maxRetries?: number;
  resumeSessionId?: string;
};

class DropRequestError extends Error {
  readonly status: number;

  constructor(status: number, action: string) {
    super("Drop " + action + " failed (HTTP " + status + ")");
    this.status = status;
  }
}

class DropNetworkError extends Error {}

const transient = (error: unknown) => error instanceof DropNetworkError ||
  (error instanceof DropRequestError && ([408, 409, 425, 429].includes(error.status) || error.status >= 500));

export async function uploadFileInChunks(file: File, options: UploadOptions): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new RangeError("Drop size is outside the supported range");
  }
  const { signal, onProgress, maxRetries = 3, resumeSessionId } = options;
  if (!Number.isSafeInteger(maxRetries) || maxRetries < 0 ||
      (resumeSessionId !== undefined && !SESSION.test(resumeSessionId))) {
    throw new RangeError("Invalid drop retry options");
  }
  const request = options.fetcher ?? fetch;
  const base = options.baseUrl.replace(/\/+$/, "");
  const expectedName = cleanDropName(file.name);
  if (!expectedName) throw new Error("Invalid drop filename");
  let session = resumeSessionId;
  let ownsSession = false, retries = 0;
  async function retry(error: unknown) {
    if (signal?.aborted || !transient(error) || retries >= maxRetries) throw error;
    await new Promise(resolve => setTimeout(resolve, Math.min(100 * 2 ** retries++, 500)));
    signal?.throwIfAborted();
  }
  async function send(action: string, body: BodyInit, headers: Record<string, string>,
                      requestSignal?: AbortSignal): Promise<unknown> {
    try {
      const response = await request(base + "/" + action, {
        method: "POST", headers, body, signal: requestSignal, redirect: "error", cache: "no-store",
      });
      if (!response.ok) throw new DropRequestError(response.status, action);
      return await response.json() as unknown;
    } catch (error) {
      if (error instanceof TypeError) throw new DropNetworkError("Drop " + action + " network error", { cause: error });
      throw error;
    }
  }

  const json = { "Content-Type": "application/json" };
  const sessionBody = () => JSON.stringify({ session_id: session });

  function info(value: unknown) {
    if (!session || !record(value) || value.session_id !== session || !safeName(value.name) ||
        typeof value.node_id !== "string" || !NODE.test(value.node_id) || value.size !== file.size ||
        typeof value.chunk_size !== "number" || !Number.isSafeInteger(value.chunk_size) ||
        value.chunk_size <= 0 || value.chunk_size > MAX_CHUNK) {
      throw new Error("Invalid drop session response");
    }
    return { node: value.node_id, name: value.name, chunk: value.chunk_size };
  }

  async function status() {
    for (;;) {
      try {
        const value = await send("status", sessionBody(), json, signal);
        const meta = info(value);
        if (!record(value) || value.ok !== true || typeof value.busy !== "boolean" ||
            typeof value.received !== "number" || !Number.isSafeInteger(value.received) ||
            value.received < 0 || value.received > file.size) {
          throw new Error("Invalid drop status response");
        }
        if (value.busy) throw new DropRequestError(409, "status");
        return { ...meta, offset: value.received };
      } catch (error) {
        await retry(error);
      }
    }
  }

  try {
    let meta: ReturnType<typeof info>, offset = 0;
    if (session) {
      const resumed = await status();
      if (resumed.name !== expectedName) throw new Error("Drop session belongs to another filename");
      meta = resumed;
      offset = resumed.offset;
      ownsSession = true;
    } else {
      const init = await send("init", JSON.stringify({ name: file.name, size: file.size }), json, signal);
      if (record(init) && typeof init.session_id === "string" && SESSION.test(init.session_id)) {
        session = init.session_id;
        ownsSession = true;
      }
      meta = info(init);
      if (meta.name !== expectedName) throw new Error("Invalid receiver-sanitized filename");
    }
    onProgress?.(offset, file.size);

    async function recover(error: unknown) {
      await retry(error);
      const current = await status();
      if (current.node !== meta.node || current.name !== meta.name || current.chunk !== meta.chunk ||
          current.offset < offset) {
        throw new Error("Drop session changed during upload");
      }
      if (current.offset > offset) retries = 0;
      offset = current.offset;
    }

    while (offset < file.size) {
      const next = Math.min(offset + meta.chunk, file.size);
      try {
        const result = await send("chunk", file.slice(offset, next), {
          "Content-Type": "application/octet-stream",
          [HEADER_SESSION]: session!,
          [HEADER_OFFSET]: String(offset),
        }, signal);
        if (!record(result) || result.ok !== true || result.session_id !== session ||
            result.received !== next || result.size !== file.size) {
          throw new Error("Invalid drop chunk response");
        }
        offset = next;
        retries = 0;
      } catch (error) {
        await recover(error);
      }
      onProgress?.(offset, file.size);
    }

    for (;;) {
      try {
        const receipt = await send("finish", sessionBody(), json, signal);
        if (!validDropReceipt(receipt) || receipt.size !== file.size || receipt.node_id !== meta.node) {
          throw new Error("Invalid drop receipt");
        }
        return receipt;
      } catch (error) {
        try {
          await recover(error);
        } catch (recovery) {
          // A lost finish reply may mean the commit succeeded; status cannot prove it.
          if (transient(error) && recovery instanceof DropRequestError && recovery.status === 404) throw error;
          throw recovery;
        }
      }
    }
  } catch (error) {
    if (!signal?.aborted && transient(error)) {
      if (session) {
        const interrupted = new Error("Drop interrupted; the session may be resumed", { cause: error });
        Object.defineProperty(interrupted, "resumeSessionId", { value: session });
        throw interrupted;
      }
      throw error;
    }
    if (session && (ownsSession || signal?.aborted)) {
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
