/** Browser client for the standalone drop protocol. No runtime imports. */
export const CHUNK_SIZE = 8 * 2 ** 20;
export const MAX_CHUNK = 16 * 2 ** 20;
export const MAX_FILE = 100 * 2 ** 30;
export const RESUME_FINGERPRINT_BYTES = 64 * 1024;
export const HEADER_SESSION = "X-HyperADE-Drop-Session";
export const HEADER_OFFSET = "X-HyperADE-Drop-Offset";

const SESSION = /^[0-9a-f]{32}$/;
const validSha256 = (value: unknown): value is string => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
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
  resumePrefixSha256?: string;
};

const sessionFingerprints = new Map<string, { name: string; size: number; prefixSha256: string }>();

class DropRequestError extends Error {
  readonly status: number;

  constructor(status: number, action: string) {
    super("Drop " + action + " failed (HTTP " + status + ")");
    this.status = status;
  }
}

class DropNetworkError extends Error {}

export class DropCommitUnknownError extends Error {
  readonly code = "DROP_COMMIT_UNKNOWN";
  readonly indeterminate = true;
}

const transient = (error: unknown) => error instanceof DropNetworkError ||
  (error instanceof DropRequestError && ([408, 409, 425, 429].includes(error.status) || error.status >= 500));

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));

// SHA-256 in block-aligned slices: Web Crypto's one-shot digest would buffer the entire prefix.
async function sha256Prefix(file: File, length: number, signal?: AbortSignal) {
  const state = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const w = new Uint32Array(64);
  function block(data: DataView, offset: number) {
    for (let i = 0; i < 16; i++) w[i] = data.getUint32(offset + i * 4);
    for (let i = 16; i < 64; i++) {
      const x = w[i - 15], y = w[i - 2];
      const s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3);
      const s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10);
      w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    let [a, b, c, d, e, f, g, h] = state;
    for (let i = 0; i < 64; i++) {
      const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const t1 = h + s1 + ((e & f) ^ (~e & g)) + SHA256_K[i] + w[i];
      const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const t2 = s0 + ((a & b) ^ (a & c) ^ (b & c));
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
    state[4] += e; state[5] += f; state[6] += g; state[7] += h;
  }

  const sliceSize = 1 << 20;
  const tail = new Uint8Array(length % 64 < 56 ? 64 : 128);
  for (let pos = 0; pos < length; pos += sliceSize) {
    signal?.throwIfAborted();
    const end = Math.min(pos + sliceSize, length);
    const buffer = await file.slice(pos, end).arrayBuffer();
    signal?.throwIfAborted();
    if (buffer.byteLength !== end - pos) throw new Error("Local file changed while verifying drop content");
    const data = new DataView(buffer);
    let offset = 0;
    for (; offset + 64 <= data.byteLength; offset += 64) block(data, offset);
    if (offset < data.byteLength) tail.set(new Uint8Array(buffer, offset));
  }
  tail[length % 64] = 0x80;
  const padded = new DataView(tail.buffer);
  padded.setBigUint64(tail.length - 8, BigInt(length) * 8n);
  for (let i = 0; i < tail.length; i += 64) block(padded, i);
  return Array.from(state, word => word.toString(16).padStart(8, "0")).join("");
}

export async function uploadFileInChunks(file: File, options: UploadOptions): Promise<DropReceipt> {
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > MAX_FILE) {
    throw new RangeError("Drop size is outside the supported range");
  }
  const { signal, onProgress, maxRetries = 3, resumeSessionId, resumePrefixSha256 } = options;
  if (!Number.isSafeInteger(maxRetries) || maxRetries < 0 ||
      (resumeSessionId !== undefined && !SESSION.test(resumeSessionId)) ||
      (resumePrefixSha256 !== undefined && !validSha256(resumePrefixSha256))) {
    throw new RangeError("Invalid drop retry options");
  }
  const request = options.fetcher ?? fetch;
  const base = options.baseUrl.replace(/\/+$/, "");
  const expectedName = cleanDropName(file.name);
  if (!expectedName) throw new Error("Invalid drop filename");
  let session = resumeSessionId;
  const saved = session ? sessionFingerprints.get(session) : undefined;
  let prefixSha256 = session ? saved?.prefixSha256 ?? resumePrefixSha256 : undefined;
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
    return { session, node: value.node_id, name: value.name, chunk: value.chunk_size };
  }

  async function status() {
    for (;;) {
      try {
        const value = await send("status", sessionBody(), json, signal);
        const meta = info(value);
        if (!record(value) || value.ok !== true || typeof value.busy !== "boolean" ||
            typeof value.received !== "number" || !Number.isSafeInteger(value.received) ||
            value.received < 0 || value.received > file.size ||
            (value.prefix_sha256 !== undefined && !validSha256(value.prefix_sha256))) {
          throw new Error("Invalid drop status response");
        }
        if (value.busy) throw new DropRequestError(409, "status");
        return { ...meta, offset: value.received, prefixSha256: value.prefix_sha256 };
      } catch (error) {
        await retry(error);
      }
    }
  }

  try {
    let meta: ReturnType<typeof info>, offset = 0;
    let committedPrefix: string | undefined;
    if (session) {
      const resumed = await status();
      if (resumed.name !== expectedName) throw new Error("Drop session belongs to another filename");
      if (saved && (saved.name !== expectedName || saved.size !== file.size ||
          (resumePrefixSha256 !== undefined && resumePrefixSha256 !== saved.prefixSha256))) {
        throw new Error("Drop session content does not match local file");
      }
      if (!prefixSha256) throw new Error("Drop resume requires a verified content fingerprint");
      committedPrefix = resumed.prefixSha256;
      meta = resumed;
      offset = resumed.offset;
    } else {
      const init = await send("init", JSON.stringify({ name: file.name, size: file.size }), json, signal);
      if (record(init) && typeof init.session_id === "string" && SESSION.test(init.session_id)) {
        session = init.session_id;
        ownsSession = true;
      }
      meta = info(init);
      if (meta.name !== expectedName) throw new Error("Invalid receiver-sanitized filename");
    }
    // The local sample is independent of the committed offset, including when no bytes arrived.
    const sampleSize = Math.min(file.size, RESUME_FINGERPRINT_BYTES);
    const actual = await sha256Prefix(file, sampleSize, signal);
    if (prefixSha256 && prefixSha256 !== actual) throw new Error("Drop session content does not match local file");
    if (committedPrefix) {
      const committed = offset === sampleSize ? actual : await sha256Prefix(file, offset, signal);
      if (committed !== committedPrefix) throw new Error("Drop session content does not match local file");
    }
    prefixSha256 = actual;
    sessionFingerprints.set(meta.session, { name: expectedName, size: file.size, prefixSha256 });
    if (sessionFingerprints.size > 256) sessionFingerprints.delete(sessionFingerprints.keys().next().value!);
    ownsSession = true;
    onProgress?.(offset, file.size);

    function changedSession(): never {
      sessionFingerprints.delete(meta.session);
      throw new Error("Drop session changed during upload");
    }

    async function recover(error: unknown, expectedMaxOffset: number) {
      const conflict = error instanceof DropRequestError && error.status === 409;
      if (conflict) ownsSession = false;
      await retry(error);
      // Do not cancel a session while its ownership is in doubt.
      ownsSession = false;
      const current = await status();
      if (current.node !== meta.node || current.name !== meta.name || current.chunk !== meta.chunk ||
          current.offset < offset || current.offset > expectedMaxOffset) changedSession();
      if (current.prefixSha256 !== undefined) {
        if (current.prefixSha256 !== await sha256Prefix(file, current.offset, signal)) changedSession();
      } else if (current.offset > offset && (conflict || current.offset !== expectedMaxOffset)) {
        // Chunks commit atomically. A rejected or partial write cannot explain this progress.
        changedSession();
      }
      if (current.offset > offset) retries = 0;
      ownsSession = true;
      offset = current.offset;
    }

    while (offset < file.size) {
      const next = Math.min(offset + meta.chunk, file.size);
      try {
        const result = await send("chunk", file.slice(offset, next), {
          "Content-Type": "application/octet-stream",
          [HEADER_SESSION]: meta.session,
          [HEADER_OFFSET]: String(offset),
        }, signal);
        if (!record(result) || result.ok !== true || result.session_id !== session ||
            result.received !== next || result.size !== file.size) {
          throw new Error("Invalid drop chunk response");
        }
        offset = next;
        retries = 0;
      } catch (error) {
        await recover(error, next);
      }
      onProgress?.(offset, file.size);
    }

    for (;;) {
      try {
        const receipt = await send("finish", sessionBody(), json, signal);
        if (!validDropReceipt(receipt) || receipt.size !== file.size || receipt.node_id !== meta.node) {
          throw new Error("Invalid drop receipt");
        }
        sessionFingerprints.delete(meta.session);
        return receipt;
      } catch (error) {
        try {
          await recover(error, file.size);
        } catch (recovery) {
          // A lost finish reply may mean the commit succeeded; status cannot prove it.
          if (transient(error) && recovery instanceof DropRequestError && recovery.status === 404) {
            sessionFingerprints.delete(meta.session);
            throw new DropCommitUnknownError("Drop finish outcome is unknown; session no longer exists", { cause: error });
          }
          throw recovery;
        }
      }
    }
  } catch (error) {
    if (error instanceof DropCommitUnknownError) throw error;
    if (!signal?.aborted && transient(error)) {
      if (session && prefixSha256) {
        const interrupted = new Error("Drop interrupted; the session may be resumed", { cause: error });
        Object.defineProperties(interrupted, {
          resumeSessionId: { value: session },
          resumePrefixSha256: { value: prefixSha256 },
        });
        throw interrupted;
      }
      throw error;
    }
    if (session && ownsSession) {
      // Abort only the upload; send cleanup on a separate, bounded request.
      sessionFingerprints.delete(session);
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
