import assert from "node:assert/strict";
import { test } from "node:test";
import { HEADER_OFFSET, HEADER_SESSION, uploadFileInChunks } from "./dropClient.ts";

const sid = "a".repeat(32);
const file = new File(["abcdef"], "report.txt");
const baseUrl = "https://fixture.invalid/api/nodes/desk/drop";
const init = { session_id: sid, node_id: "desk", name: file.name, size: file.size, chunk_size: 3 };
const receipt = { ok: true, node_id: "desk", name: file.name, size: file.size, saved_at: 123 };

function fixture({ received = 0, lostChunk = false, busy = false, terminal = false, failFinish = false,
                   abort, offline = false, name = file.name } = {}) {
  const calls = [];
  const fetcher = async (url, { headers, body, signal }) => {
    assert.ok(!url.includes(sid) && !new URL(url).search);
    assert.ok(url.startsWith(baseUrl + "/"));
    const action = url.split("/").at(-1);
    calls.push(action);
    switch (action) {
      case "init":
        return Response.json({ ...init, name });
      case "status":
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        if (failFinish && received === file.size) return new Response(null, { status: 404 });
        const response = Response.json({ ...init, name, ok: true, received, busy });
        busy = false;
        return response;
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
        const data = await body.text();
        assert.equal(data, received === 0 ? "abc" : "def");
        received += data.length;
        if (lostChunk) {
          lostChunk = false;
          throw new TypeError("lost reply after commit");
        }
        return Response.json({ ok: true, session_id: sid, received, size: file.size });
      }
      case "finish":
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        assert.equal(received, file.size);
        if (failFinish) throw new TypeError("finish reply lost");
        return Response.json({ ...receipt, name });
      case "cancel":
        assert.deepEqual(JSON.parse(body), { session_id: sid });
        assert.ok(!signal?.aborted);
        return Response.json({ ok: true });
      default:
        throw new Error("Unexpected action: " + action);
    }
  };
  return { calls, options: { baseUrl, fetcher, signal: abort?.signal } };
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
    const resumed = fixture({ name, received: 3 });
    assert.equal((await uploadFileInChunks(upload, { ...resumed.options, resumeSessionId: sid })).name, name);
    assert.deepEqual(resumed.calls, ["status", "chunk", "finish"]);
  }
  const wrong = fixture({ name: "another.txt", received: 3 });
  await assert.rejects(uploadFileInChunks(new File(["abcdef"], "draft:2026.txt"),
    { ...wrong.options, resumeSessionId: sid }), /another filename/);
  assert.deepEqual(wrong.calls, ["status"]);
});

test("explicit resume does not create a new session", async () => {
  const { calls, options } = fixture({ received: 3 });
  assert.deepEqual(await uploadFileInChunks(file, { ...options, resumeSessionId: sid }), receipt);
  assert.deepEqual(calls, ["status", "chunk", "finish"]);
});

test("retry exhaustion returns a resume ID and leaves the partial session intact", async () => {
  const { calls, options } = fixture({ offline: true });
  await assert.rejects(uploadFileInChunks(file, { ...options, maxRetries: 0 }),
                       error => error.resumeSessionId === sid);
  assert.deepEqual(calls, ["init", "chunk"]);
});

test("terminal failure and explicit abort cancel without using the aborted signal", async () => {
  for (const scenario of [{ terminal: true }, { abort: new AbortController() }]) {
    const { calls, options } = fixture(scenario);
    await assert.rejects(uploadFileInChunks(file, options));
    assert.deepEqual(calls, ["init", "chunk", "cancel"]);
  }
});

test("lost finish reply is not reported as success and does not cancel", async () => {
  const { calls, options } = fixture({ failFinish: true });
  await assert.rejects(uploadFileInChunks(file, options), { message: /interrupted/ });
  assert.deepEqual(calls, ["init", "chunk", "chunk", "finish", "status"]);
});
