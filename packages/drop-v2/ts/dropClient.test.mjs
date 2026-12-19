import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import {
  DropCommitUnknownError, HEADER_OFFSET, HEADER_SESSION, MAX_FILE, RESUME_FINGERPRINT_BYTES, uploadFileInChunks,
} from "./dropClient.ts";

let nextId = 0;
const sha256 = data => createHash("sha256").update(data).digest("hex");
const sampleOf = async source => sha256(new Uint8Array(await source.slice(0, RESUME_FINGERPRINT_BYTES).arrayBuffer()));
const file = new File(["abcdef"], "report.txt");
const sample = sha256("abcdef");
const baseUrl = "https://fixture.invalid/api/nodes/desk/drop";
const receipt = { ok: true, node_id: "desk", name: file.name, size: file.size, saved_at: 123 };

function fixture({ received = 0, lostChunk = false, busy = false, terminal = false, failFinish = false,
                   abort, offline = false, source = file, name = source.name, statusFields = {},
                   sid = (++nextId).toString(16).padStart(32, "0"), withPrefix = false, advance } = {}) {
  const init = { session_id: sid, node_id: "desk", name, size: source.size, chunk_size: 3 };
  const calls = [];
  const fetcher = async (url, { headers, body, signal }) => {
    assert.ok(!url.includes(sid) && !new URL(url).search);
    assert.ok(url.startsWith(baseUrl + "/"));
    const action = url.split("/").at(-1);
    calls.push(action);
    switch (action) {
      case "init":
        return Response.json(init);
      case "status": {
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        if (failFinish && received === source.size) return new Response(null, { status: 404 });
        const status = { ...init, ok: true, received, busy };
        if (withPrefix) status.prefix_sha256 = sha256(new Uint8Array(await source.slice(0, received).arrayBuffer()));
        busy = false;
        return Response.json({ ...status, ...statusFields });
      }
      case "chunk": {
        assert.equal(headers[HEADER_SESSION], sid);
        assert.equal(Number(headers[HEADER_OFFSET]), received);
        if (abort) {
          assert.equal(signal, abort.signal);
          abort.abort();
          throw abort.signal.reason;
        }
        if (offline) throw new TypeError("offline");
        if (terminal) return new Response(null, { status: 413 });
        if (advance) {
          const { offset, status } = advance;
          advance = undefined;
          received = offset;
          if (!status) throw new TypeError("lost reply");
          return new Response(null, { status });
        }
        assert.deepEqual(await body.arrayBuffer(), await source.slice(received, received + init.chunk_size).arrayBuffer());
        received += body.size;
        if (lostChunk) {
          lostChunk = false;
          throw new TypeError("lost reply after commit");
        }
        return Response.json({ ok: true, session_id: sid, received, size: source.size });
      }
      case "finish":
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        assert.equal(received, source.size);
        if (failFinish) throw new TypeError("finish reply lost");
        return Response.json({ ...receipt, name, size: source.size });
      case "cancel":
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        assert.ok(!signal?.aborted);
        return Response.json({ ok: true });
      default:
        throw new Error("Unexpected action: " + action);
    }
  };
  const options = { baseUrl, fetcher, signal: abort?.signal };
  return { calls, options, resume: { ...options, resumeSessionId: sid } };
}

test("lost chunk response uses status and skips server-confirmed bytes, including a busy poll", async () => {
  const { calls, options } = fixture({ lostChunk: true, busy: true });
  const offsets = [];
  assert.deepEqual(await uploadFileInChunks(file, { ...options, onProgress: n => offsets.push(n) }), receipt);
  assert.deepEqual(calls, ["init", "chunk", "status", "status", "chunk", "finish"]);
  assert.deepEqual(offsets, [0, 3, 6]);
});

test("init recovery and explicit resume both accept exactly the receiver-sanitized name", async () => {
  for (const [raw, name] of [["draft:2026.txt", "draft_2026.txt"], [" CON.txt ", "_CON.txt"],
    ["😀".repeat(200) + ".txt", "😀".repeat(62) + ".txt"]]) {
    const upload = new File(["abcdef"], raw);
    const initial = fixture({ name, lostChunk: true });
    assert.equal((await uploadFileInChunks(upload, initial.options)).name, name);
    assert.deepEqual(initial.calls, ["init", "chunk", "status", "chunk", "finish"]);
    const resumed = fixture({ name, received: 3, withPrefix: true });
    assert.equal((await uploadFileInChunks(upload, { ...resumed.resume, resumePrefixSha256: sample })).name, name);
    assert.deepEqual(resumed.calls, ["status", "chunk", "finish"]);
  }
  const wrong = fixture({ name: "another.txt", received: 3 });
  await assert.rejects(uploadFileInChunks(new File(["abcdef"], "draft:2026.txt"), wrong.resume), /another filename/);
  assert.deepEqual(wrong.calls, ["status"]);
});

test("interruption binds same-process and fresh-client resumes to the original sample", async () => {
  const initial = fixture({ lostChunk: true });
  const error = await uploadFileInChunks(file, { ...initial.options, maxRetries: 0 }).catch(error => error);
  assert.equal(error.resumeSessionId, initial.resume.resumeSessionId);
  assert.equal(error.resumePrefixSha256, sample);
  assert.deepEqual(initial.calls, ["init", "chunk"]);
  const sid = error.resumeSessionId;
  const different = new File(["abcxyz"], file.name);
  const conflict = fixture({ sid, received: 3 });
  await assert.rejects(uploadFileInChunks(different, { ...conflict.resume, resumePrefixSha256: sha256("abcxyz") }),
                       /content does not match/);
  assert.deepEqual(conflict.calls, ["status"]);

  const fresh = await import("./dropClient.ts?fresh");
  for (const [upload, proof] of [
    [uploadFileInChunks, {}], [fresh.uploadFileInChunks, { resumePrefixSha256: error.resumePrefixSha256 }],
  ]) {
    const wrong = fixture({ sid, received: 3 });
    await assert.rejects(upload(different, { ...wrong.resume, ...proof }), /content does not match/);
    assert.deepEqual(wrong.calls, ["status"]);
    const right = fixture({ sid, received: 3, withPrefix: true });
    assert.deepEqual(await upload(file, { ...right.resume, ...proof }), receipt);
    assert.deepEqual(right.calls, ["status", "chunk", "finish"]);
    const finished = fixture({ sid });
    await assert.rejects(upload(file, finished.resume), /requires a verified content fingerprint/);
    assert.deepEqual(finished.calls, ["status"]);
  }
});

test("only the last 256 interrupted sessions can resume without a supplied sample", async () => {
  const ids = [];
  for (let i = 0; i < 257; i++) {
    const { options, resume } = fixture({ offline: true });
    await assert.rejects(uploadFileInChunks(file, { ...options, maxRetries: 0 }), /interrupted/);
    ids.push(resume.resumeSessionId);
  }
  const oldest = fixture({ sid: ids[0] });
  await assert.rejects(uploadFileInChunks(file, oldest.resume), /requires a verified content fingerprint/);
  assert.deepEqual(oldest.calls, ["status"]);
  const retained = fixture({ sid: ids[1] });
  assert.deepEqual(await uploadFileInChunks(file, retained.resume), receipt);
});

test("explicit resume never assumes an unverified session, even at offset zero", async () => {
  const different = new File(["abcxyz"], file.name);
  for (const [received, withPrefix] of [[0, false], [0, true], [3, false], [3, true]]) {
    const { calls, resume } = fixture({ received, withPrefix });
    await assert.rejects(uploadFileInChunks(different, resume), /requires a verified content fingerprint/);
    assert.deepEqual(calls, ["status"]);
  }
  for (const resumePrefixSha256 of ["A".repeat(64), "a".repeat(63), null]) {
    const { calls, resume } = fixture();
    await assert.rejects(uploadFileInChunks(file, { ...resume, resumePrefixSha256 }), RangeError);
    assert.deepEqual(calls, []);
  }
});

test("a supplied server digest must be valid and match even with a valid local sample", async () => {
  for (const [received, prefix_sha256, message] of [
    [3, sha256("xyz"), /content does not match/],
    [0, "0".repeat(64), /content does not match/],
    [3, "A".repeat(64), /Invalid drop status response/],
    [3, null, /Invalid drop status response/],
  ]) {
    const { calls, resume } = fixture({ received, statusFields: { prefix_sha256 } });
    await assert.rejects(uploadFileInChunks(file, { ...resume, resumePrefixSha256: sample }), message);
    assert.deepEqual(calls, ["status"]);
  }
});

test("eight-key status requires just a 64 KiB sample even at a 100 GiB offset", async () => {
  assert.equal(RESUME_FINGERPRINT_BYTES, 64 * 1024);
  const bytes = new Uint8Array(RESUME_FINGERPRINT_BYTES);
  const reads = [];
  const source = {
    name: file.name, size: MAX_FILE,
    slice(start, end) {
      reads.push([start, end]);
      return new Blob([bytes]);
    },
  };
  const { calls, resume } = fixture({ source, received: MAX_FILE });
  await uploadFileInChunks(source, { ...resume, resumePrefixSha256: sha256(bytes) });
  assert.deepEqual(reads, [[0, RESUME_FINGERPRINT_BYTES]]);
  assert.deepEqual(calls, ["status", "finish"]);
});

test("resume checks empty, block-boundary and multi-slice binary prefixes against Node SHA-256", async () => {
  for (const received of [0, 55, 56, 63, 64, 65, (1 << 20) + 63]) {
    const source = new File([Uint8Array.from({ length: received + 3 }, (_, i) => i)], file.name);
    const { calls, resume } = fixture({ source, received, withPrefix: true });
    const result = await uploadFileInChunks(source, { ...resume, resumePrefixSha256: await sampleOf(source) });
    assert.equal(result.size, source.size);
    assert.deepEqual(calls, ["status", "chunk", "finish"]);
  }
});

test("short sample, non-final, final and zero-byte reads cannot be padded into a match", async () => {
  const size = (1 << 20) + 65;
  const source = new File([new Uint8Array(size)], file.name);
  const resumePrefixSha256 = await sampleOf(source);
  for (const [at, missing] of [[RESUME_FINGERPRINT_BYTES, 1], [1 << 20, 1], [size, 1], [size, 65]]) {
    const { calls, resume } = fixture({ source, received: size, withPrefix: true });
    const local = new File([source], source.name);
    local.slice = (start, end) => source.slice(start, end === at ? end - missing : end);
    await assert.rejects(uploadFileInChunks(local, { ...resume, resumePrefixSha256 }),
                         /Local file changed while verifying drop content/);
    assert.deepEqual(calls, ["status"]);
  }
});

test("aborting a prefix read stops before the next slice and leaves the session alone", async () => {
  const abort = new AbortController();
  const source = new File([new Uint8Array((1 << 20) + 4)], file.name);
  const { calls, resume } = fixture({ source, received: source.size - 3, abort, withPrefix: true });
  const local = new File([source], source.name);
  const reads = [];
  local.slice = (start, end) => {
    reads.push([start, end]);
    if (end === 1 << 20) abort.abort();
    return source.slice(start, end);
  };
  await assert.rejects(uploadFileInChunks(local, { ...resume, resumePrefixSha256: await sampleOf(source) }),
                       { name: "AbortError" });
  assert.deepEqual(reads, [[0, RESUME_FINGERPRINT_BYTES], [0, 1 << 20]]);
  assert.deepEqual(calls, ["status"]);
});

test("retry exhaustion returns a resume ID and leaves the partial session intact", async () => {
  const { calls, options, resume } = fixture({ offline: true });
  await assert.rejects(uploadFileInChunks(file, { ...options, maxRetries: 0 }),
                       error => error.resumeSessionId === resume.resumeSessionId && error.resumePrefixSha256 === sample);
  assert.deepEqual(calls, ["init", "chunk"]);
});

test("recovery refuses out-of-bounds offsets and unverified progress by another writer", async () => {
  const other = new File(["xyzdef"], file.name);
  for (const [status, received, offset, withPrefix, source] of [
    [408, 0, 1],
    [409, 0, 3], [409, 0, 6], [409, 0, 6, true], [409, 0, 3, true, other],
    [503, 0, 6], [503, 3, 0], [503, 0, 3, true, other], [0, 0, 3, true, other],
  ]) {
    const { calls, resume } = fixture({ received, source, withPrefix, advance: { offset, status } });
    await assert.rejects(uploadFileInChunks(file, { ...resume, resumePrefixSha256: sample }),
                         /Drop session changed during upload/);
    assert.deepEqual(calls, ["status", "chunk", "status"]);
  }
});

test("recovery rejects a changed digest even when the offset did not advance", async () => {
  const { options, calls } = fixture({
    advance: { offset: 0, status: 408 }, statusFields: { prefix_sha256: sha256("unexpected") },
  });
  await assert.rejects(uploadFileInChunks(file, options), /Drop session changed during upload/);
  assert.deepEqual(calls, ["init", "chunk", "status"]);
});

test("a matching server digest confirms partial progress or a conflicting commit", async () => {
  for (const [status, received, offset] of [[408, 3, 4], [409, 0, 3]]) {
    const { calls, resume } = fixture({ received, withPrefix: true, advance: { offset, status } });
    assert.deepEqual(await uploadFileInChunks(file, { ...resume, resumePrefixSha256: sample }), receipt);
    assert.deepEqual(calls, ["status", "chunk", "status", "chunk", "finish"]);
  }
});

test("terminal failure and explicit abort cancel without using the aborted signal", async () => {
  for (const scenario of [{ terminal: true }, { abort: new AbortController() }]) {
    const { calls, options, resume } = fixture(scenario);
    await assert.rejects(uploadFileInChunks(file, options));
    assert.deepEqual(calls, ["init", "chunk", "cancel"]);
    const canceled = fixture({ sid: resume.resumeSessionId });
    await assert.rejects(uploadFileInChunks(file, canceled.resume), /requires a verified content fingerprint/);
    assert.deepEqual(canceled.calls, ["status"]);
  }
});

test("lost finish reply and missing session is indeterminate, not resumable or canceled", async () => {
  const { calls, options } = fixture({ failFinish: true });
  await assert.rejects(uploadFileInChunks(file, options), error => {
    assert.ok(error instanceof DropCommitUnknownError);
    assert.equal(error.indeterminate, true);
    assert.equal(error.code, "DROP_COMMIT_UNKNOWN");
    assert.ok(!("resumeSessionId" in error));
    assert.equal(error.resumeSessionId, undefined);
    assert.ok(!("resumePrefixSha256" in error));
    return true;
  });
  assert.deepEqual(calls, ["init", "chunk", "chunk", "finish", "status"]);
});
