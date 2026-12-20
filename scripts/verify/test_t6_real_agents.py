"""T6: six isolated, process-backed Hub journeys. Run directly with -I -S -B -X utf8.

ACP is an offline protocol peer, not an in-process adapter double. In codex mode
the artifact journey uses the installed app-server with a loopback Responses
fixture: this checks CLI transport and task binding, not a cloud account/model.
Write --report outside the checkout or under dist/, like the release verifier.
"""

import argparse
from contextlib import ExitStack, closing, contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread, Timer
from time import monotonic, sleep
from unittest.mock import patch
from urllib.parse import quote

sys.dont_write_bytecode = True
PYTHON = [sys.executable, "-I", "-S", "-B", "-X", "utf8"]
HOST = "127.0.0.1"
ACP = "acp-generic"
PEER = "acp-peer"
BASE = b"base\n"
EDIT = "base\nT6 verified ✓\n".encode()
ARTIFACT = "résultat-数据.bin"
CONTENT = "T6 成果 🚀\n".encode() + bytes(range(256))
MCP_TOOLS = {"hyperade_room_" + op for op in ("peers", "send", "wait", "read", "work")}


class Failure(Exception):
    """Only fixed test diagnostics, never upstream text, identifiers or paths."""


def check(ok, label):
    if not ok:
        raise Failure(label)


def until(read, label, timeout=25):
    end = monotonic() + timeout
    while monotonic() < end:
        result = read()
        if result:
            return result
        sleep(0.04)
    raise Failure("timeout: " + label)


def public_wire(raw):
    # Neither kind of credential should be present even in rejected MCP calls.
    check(b"rmtok-" not in raw.lower() and not re.search(rb"(?i)[0-9a-f]{64}", raw), "credential on wire")


# The ACP child runs a temporary copy of this file. Nothing above the child
# entry point imports the checkout, the Hub, or either adapter.
def room_client(argv, spec, *, stale):
    """Run inside the Agent's process group/job. Exchange one frame at a time."""
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        timer = Timer(55, child.kill)
        timer.start()
        serial = 0

        def rpc(method, params, notify=False):
            nonlocal serial
            frame = dict(jsonrpc="2.0", method=method, params=params)
            if not notify:
                serial += 1
                frame["id"] = serial
            child.stdin.write(json.dumps(frame).encode() + b"\n")
            child.stdin.flush()
            if notify:
                return
            raw = child.stdout.readline(1 << 20)
            public_wire(raw)
            response = json.loads(raw)
            check(response["jsonrpc"] == "2.0" and response["id"] == serial and "error" not in response,
                  "MCP envelope")
            return response["result"]

        def tool(name, error=None, **arguments):
            result = rpc("tools/call", dict(name="hyperade_" + name, arguments=arguments))
            data = result["structuredContent"]
            check(isinstance(data, dict) and result["isError"] is (error is not None), "MCP structured result")
            if error:
                check((data["status"], data["error"]) == error, "MCP rejection")
            return data

        try:
            version = "2024-11-05"
            hello = rpc("initialize", dict(protocolVersion=version, capabilities={},
                                           clientInfo=dict(name="t6", version="1")))
            check(hello["protocolVersion"] == version and "tools" in hello["capabilities"], "MCP initialize")
            rpc("notifications/initialized", {}, notify=True)
            names = [t["name"] for t in rpc("tools/list", {})["tools"]]
            check(len(names) == 5 and set(names) == MCP_TOOLS, "MCP tool isolation")
            if stale:
                tool("room_peers", (409, "stale_epoch"))
                return
            tool("list_nodes", (403, "forbidden"))
            peers = tool("room_peers")
            check(set(peers) == {"peers"} and isinstance(peers["peers"], list)
                  and {p["seat_id"] for p in peers["peers"]} == set(spec["seats"]), "MCP peers")
            sent = tool("room_send", to_seat_id=spec["seats"][1], message="T6 question ✓", expect_reply=True)
            mid = sent["msg_id"]
            read = tool("room_read", msg_id=mid)
            check(read["msg_id"] == mid and read["text"] == "T6 question ✓" and not read["has_more"], "MCP read")
            waited = tool("room_wait", msg_ids=[mid], timeout_s=1)
            check(waited["kind"] == "timeout" and waited["pending"] == [mid], "MCP wait")
            task = tool("room_work", action="claim", task_id=spec["task"])["task"]
            check(task["status"] == "doing" and task["owner_seat_id"] == spec["seats"][0], "MCP claim")
            done = tool("room_work", action="done", summary="seat-complete")["task"]
            check(done["id"] == task["id"] and done["status"] == "done", "MCP work")
            Path("revoke-ready").touch()
            until(Path("revoked").exists, "scope revocation")
            tool("room_peers", (401, "invalid_room_token"))
        finally:
            try:
                child.stdin.close()
                child.wait(timeout=5)
                tail, errors = child.stdout.read(), child.stderr.read()
                public_wire(tail + errors)
                check(not tail and not errors and child.returncode == 0, "MCP shutdown")
            finally:
                timer.cancel()
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)


def acp_peer():
    """Minimal ACP v1 peer. File barriers pin transient states without timed sleeps."""
    roots, active, approvals = {}, {}, {}
    cancelled = set()

    def send(**fields):
        print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)

    def update(tid, **fields):
        send(method="session/update", params=dict(sessionId=tid, update=fields))

    def chunk(tid, text):
        update(tid, sessionUpdate="agent_message_chunk", content=dict(type="text", text=text))

    def finish(tid, text):
        chunk(tid, text)
        request, _ = active.pop(tid)
        send(id=request, result=dict(stopReason="end_turn"))

    for line in sys.stdin.buffer:
        msg = json.loads(line)
        check(msg["jsonrpc"] == "2.0", "ACP envelope")
        method, key, args = msg.get("method"), msg.get("id"), msg.get("params", {})
        tid = args.get("sessionId")
        if method == "initialize":
            check(args["protocolVersion"] == 1, "ACP version")
            send(id=key, result=dict(protocolVersion=1, agentCapabilities={"loadSession": True}))
        elif method in ("session/new", "session/load"):
            tid = tid or "t6-" + secrets.token_hex(10)
            root = Path(args["cwd"]).resolve(strict=True)
            check(root.is_relative_to(Path.cwd()) and (root / ".git").exists(), "isolated ACP checkout")
            roots[tid] = root
            send(id=key, result=dict(sessionId=tid))
        elif method == "session/cancel":
            request, prompt = active.pop(tid)
            if prompt == "T6 long":
                cancelled.add(tid)
            else:
                check(prompt == "T6 redirect" or "T6 hold" in prompt, "unexpected stop")
                Path("cancel-" + tid).write_text(str(os.getpid()), encoding="ascii")
                if prompt == "T6 redirect":
                    until(Path("finish-stop").exists, "stop acknowledgment")
            send(id=request, result=dict(stopReason="cancelled"))
            if tid not in cancelled:
                return  # A final stop retires this peer; steer must keep the same session.
        elif method is None and key in approvals:
            tid, answer = approvals.pop(key)
            check(msg["result"]["outcome"] == {"outcome": "selected", "optionId": "once"}, "one-time approval")
            finish(tid, answer)
        elif method == "session/prompt":
            root = roots[tid]
            prompt = args["prompt"][0]["text"]
            check(tid not in active, "overlapping ACP prompts")
            active[tid] = key, prompt
            if prompt == "T6 approve" or "Assigned work task" in prompt:
                approval = "perm-" + tid
                approvals[approval] = tid, "approved-reply" if prompt == "T6 approve" else "work-proof"
                send(id=approval, method="session/request_permission", params=dict(
                    sessionId=tid, toolCall=dict(toolCallId="inspect", title="Inspect sample file", kind="read"),
                    options=[dict(optionId="once", kind="allow_once", name="Allow once"),
                             dict(optionId="deny", kind="reject_once", name="Deny")]))
            elif prompt == "T6 long" or "T6 hold" in prompt or prompt == "T6 redirect":
                if prompt == "T6 redirect":
                    cancelled.remove(tid)
                    chunk(tid, "steer-received ")
                chunk(tid, "stream-one ")
                if prompt == "T6 long":
                    until(Path("next-chunk").exists, "stream barrier")
                chunk(tid, "stream-two")
                # No terminal result until an actual session/cancel arrives.
            elif "Assigned review task" in prompt:
                check("work-proof" in prompt and "Completed " in prompt, "missing predecessor evidence")
                finish(tid, "review-proof")
            elif "T6 kickoff" in prompt:
                finish(tid, "kickoff-complete")
            elif "Synthesize the independent answers" in prompt:
                check("@alpha: alpha-answer" in prompt and "@beta: beta-answer" in prompt, "synthesis inputs")
                chunk(tid, "combined-")
                until(Path("release-synthesis").exists, "synthesis barrier")
                finish(tid, "answer")
            elif "T6 blind" in prompt:
                check("Answer independently" in prompt and "-answer" not in prompt, "blind input isolation")
                if root.name == "peer":
                    until(Path("release-blind").exists, "blind barrier")
                    finish(tid, "beta-answer")
                else:
                    finish(tid, "alpha-answer")
            elif prompt == "T6 edit":
                target = root / "sample.txt"
                check(target.read_bytes() == BASE, "unexpected source")
                target.write_bytes(EDIT)
                update(tid, sessionUpdate="tool_call", toolCallId="edit", kind="edit", status="completed",
                       title="Edit sample", locations=[{"path": "sample.txt"}])
                print("t6-private-log", file=sys.stderr, flush=True)
                finish(tid, "edit-complete")
            elif prompt.startswith("Continue this task from its handoff:"):
                check("verify sample" in prompt and (root / "sample.txt").read_bytes() == EDIT, "applied checkout")
                finish(tid, "patch-confirmed")
            elif "T6 tools" in prompt:
                until(Path("launch-ready").exists, "private MCP launch")
                spec = json.loads((Path("private") / "launch.json").read_bytes())
                for epoch in (spec["old"], spec["epoch"]):
                    room_client([*spec["argv"], "--seat-epoch", str(epoch)], spec, stale=epoch == spec["old"])
                finish(tid, "mcp-verified")
            elif prompt == "T6 made":
                (root / ARTIFACT).write_bytes(CONTENT)
                finish(tid, "made-ready")
            else:
                raise Failure("unexpected prompt")
        else:
            send(id=key, error=dict(code=-32601, message="Unsupported method"))


if __name__ == "__main__" and sys.argv[1:] == ["--acp-peer"]:
    try:
        acp_peer()
    except Exception:
        # Do not echo protocol messages or exceptions from the child.
        raise SystemExit(1) from None
    raise SystemExit(0)


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_release_bundle import isolated_env, validate_output, write_report  # noqa: E402
from hyperade_adapter_acp import AcpAdapter  # noqa: E402
from hyperade_adapter_base.discovery import discover_cli  # noqa: E402
from hyperade_adapter_base.process import terminate_process  # noqa: E402
from hyperade_adapter_codex import CodexAdapter  # noqa: E402
from hyperade_artifact_sandbox.policy import AGENT_PRIVATE  # noqa: E402
from hyperade_hub_gateway.gateway import Gateway  # noqa: E402
from hyperade_hub_gateway.local import EmbeddedNode, create_local_node  # noqa: E402
from hyperade_hub_gateway.server import GatewayServer  # noqa: E402
from hyperade_loopback_auth import HEADER_TOKEN, create, verify_peer  # noqa: E402
from hyperade_loopback_auth.fs import write_private  # noqa: E402


def git(repo, *args, data=b""):
    return subprocess.run(["git", *args], input=data, cwd=repo, capture_output=True,
                          timeout=25, check=True).stdout


def repository(repo):
    """Seed only disposable repos, via a Git import stream, not porcelain staging."""
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=", "--initial-branch=main")
    stream = (b"commit refs/heads/main\ncommitter T6 <fixture@example.invalid> 1700000000 +0000\n"
              b"data 4\nseed\nM 100644 inline sample.txt\ndata 5\n" + BASE + b"\n\ndone\n")
    git(repo, "fast-import", "--quiet", data=stream)
    git(repo, "read-tree", "HEAD")
    (repo / "sample.txt").write_bytes(BASE)
    check(not git(repo, "status", "--porcelain"), "seed checkout")


@contextmanager
def serving(server):
    with server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(5)
            if isinstance(server, GatewayServer):
                server.gateway.close(timeout=15)
            check(not thread.is_alive(), "HTTP shutdown")


class Responses(BaseHTTPRequestHandler):
    """Only the model endpoint is a fixture. No tool calls, external keys or cloud traffic."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        self.connection.settimeout(5)
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/responses" or not 0 < size <= 4 << 20:
            return self.send_error(400)
        body = self.rfile.read(size)
        if b"T6 read-only receipt" not in body:
            return self.send_error(400)
        self.server.received.set()
        item = dict(id="msg_t6", type="message", role="assistant", status="completed",
                    content=[dict(type="output_text", text="made-ready", annotations=[])])
        response = dict(id="resp_t6", object="response", model="t6-offline", status="completed", output=[item],
                        usage=dict(input_tokens=1, output_tokens=1, total_tokens=2))
        events = [
            dict(type="response.created", response=dict(response, status="in_progress", output=[])),
            dict(type="response.output_item.added", output_index=0, item=dict(item, status="in_progress", content=[])),
            dict(type="response.output_text.delta", item_id=item["id"], output_index=0, content_index=0,
                 delta="made-ready"),
            dict(type="response.output_item.done", output_index=0, item=item),
            dict(type="response.completed", response=response),
        ]
        wire = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)


def codex_adapter(lab, exe, stack):
    model = ThreadingHTTPServer((HOST, 0), Responses)
    lab.inference = model.received = Event()
    port = stack.enter_context(serving(model))
    home = lab.home / "cli"
    home.mkdir(mode=0o700)
    (home / "config.toml").write_text(f"""model = "t6-offline"
model_provider = "t6"
sandbox_mode = "read-only"
approval_policy = "on-request"
check_for_update_on_startup = false
[analytics]
enabled = false
[feedback]
enabled = false
[model_providers.t6]
name = "T6"
base_url = "http://{HOST}:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
""", encoding="utf-8")
    return CodexAdapter(exe=str(Path(exe).resolve()), codex_home=home, workspace_roots=[lab.repo], spawn=lab.spawn)


class Lab:
    def __init__(self, home, live):
        self.home, self.repo, self.peer = home, home / "repo", home / "peer"
        self.agent = "codex" if live else ACP
        self.children = []
        self.token_file = home / "private" / "hub.token"
        self.token = create(self.token_file)

    def spawn(self, argv, **kwargs):
        # Preserve the production supervisor's suspended/job or process-group flags.
        if os.name == "nt":
            kwargs["creationflags"] |= subprocess.CREATE_NO_WINDOW
        child = subprocess.Popen(argv, cwd=self.repo if self.agent == "codex" else self.home, **kwargs)
        self.children.append(child)
        return child

    def reap(self):
        leaked = [proc for proc in self.children if proc.poll() is None]
        for proc in leaked:
            if not terminate_process(proc, 3) and proc.poll() is None:
                proc.kill()
        for proc in self.children:
            proc.wait(timeout=5)
        check(not leaked, "adapter left a child running")

    @contextmanager
    def request(self, path, body=None, *, status=200, headers=None, owner=True):
        with closing(HTTPConnection(HOST, self.port, timeout=35)) as conn:
            verify_peer(conn, self.token, host=f"{HOST}:{self.port}")
            fields = {"Connection": "close", **(headers or {})}
            if owner:
                fields[HEADER_TOKEN] = self.token
            if body is not None:
                fields["Content-Type"] = "application/json"
                body = json.dumps(body).encode()
            conn.request("GET" if body is None else "POST", path, body, fields)
            with conn.getresponse() as response:
                check(response.status == status, f"HTTP {response.status} (expected {status})")
                yield response

    def api(self, path, body=None, **options):
        with self.request(path, body, **options) as response:
            raw = response.read()
            check(self.token.encode() not in raw and b"rmtok-" not in raw, "credential in HTTP response")
            return json.loads(raw)

    def start(self, prompt):
        body = dict(workspace_id=str(self.repo), request_id=secrets.token_hex(12), prompt=prompt)
        if self.agent == "codex":
            body["model"] = "t6-offline"
        row = self.api(f"/api/nodes/local/agents/{self.agent}/turns", body)
        check(row["thread_id"] and row["turn_id"] and type(row["turn_seq"]) is int and row["turn_seq"] > 0,
              "turn receipt")
        return row

    def thread(self, tid, agent=None):
        return f"/api/nodes/local/agents/{agent or self.agent}/threads/{quote(tid, safe='')}"

    def task(self, tid, state, agent=None):
        def find():
            for row in self.api("/api/tasks")["tasks"]:
                if (row["node_id"], row["adapter_id"], row["thread_id"]) == ("local", agent or self.agent, tid):
                    check(type(row["id"]) is int and row["id"] > 0, "integer task id")
                    if row["state"] == state:
                        return row
                    check(state != "DONE" or row["state"] != "ABORTED", "unexpected aborted task")
        return until(find, "task " + state)

    def reply(self, tid, expected, *, running=False, agent=None):
        def visible():
            detail = self.api(self.thread(tid, agent))
            messages = detail["messages"]
            if (detail["running"] is running and messages and messages[-1]["role"] == "assistant"
                    and expected in messages[-1]["text"]):
                return detail
        return until(visible, "thread reply")

    def room(self, mode, *, local_only=False):
        seats = [dict(node_id="local", adapter_id=aid, workspace_id=str(root), nickname=name,
                      permission_tier="full_access" if local_only and name == "alpha" else "read_only")
                 for name, aid, root in (("alpha", ACP, self.repo), ("beta", PEER, self.peer))]
        room = self.api("/api/rooms", dict(title="T6", mode=mode, seats=seats), status=201)["room"]
        check(room["mode"] == mode and room["status"] == "active", "room creation")
        return "/api/rooms/" + room["id"]

    def phase(self, path, phase):
        return until(lambda: view if (view := self.api(path))["room"]["phase"] == phase else None, phase)

    def seat_token(self, seat):
        return self.hub.room_runner.mcp_env(seat["room_id"], seat["id"], seat["epoch"])["HYPERADE_ROOM_TOKEN"]


@contextmanager
def isolated_lab(live, pair):
    with tempfile.TemporaryDirectory(prefix="t6-") as folder, ExitStack() as stack:
        home = Path(folder).resolve()
        env = isolated_env(home)
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1",
                   GIT_TERMINAL_PROMPT="0", XDG_CACHE_HOME=str(home), XDG_DATA_HOME=str(home),
                   CODEX_HOME=str(home / "cli"), T6_PRIVATE="env-" + secrets.token_hex(16))
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(tempfile, "tempdir", str(home)))
        stack.callback(os.chdir, Path.cwd())
        os.chdir(home)
        lab = Lab(home, live)
        repository(lab.repo)
        stack.callback(lab.reap)
        if live:
            adapters = {"codex": codex_adapter(lab, live, stack)}
        else:
            script = home / "peer.py"
            shutil.copyfile(__file__, script)
            if pair:
                repository(lab.peer)
            adapters = {}
            for aid, workspace in [(ACP, lab.repo)] + ([(PEER, lab.peer)] if pair else []):
                adapters[aid] = AcpAdapter(
                    adapter_id=aid, display_name=aid, cli_name=str(Path(sys.executable).resolve()),
                    cli_args=[*PYTHON[1:], str(script), "--acp-peer"], spawn=lab.spawn,
                    workspace_roots=[workspace], data_dir=home / aid, prompt_timeout=90)
        lab.adapters = adapters
        for adapter in adapters.values():
            stack.callback(adapter.close)
        data = home / "hub"
        local = create_local_node(data, adapters=adapters)
        check(isinstance(local, EmbeddedNode), "embedded node")
        # Production shutdown is deadline-bounded and leaves already-running
        # checkpoint jobs to finish. Join them before deleting Windows checkouts.
        stack.callback(local.app._checkpoint_worker.shutdown, wait=True, cancel_futures=True)
        stack.callback(local.close)
        lab.hub = Gateway(data_dir=data, local_node=local)
        for pool in (lab.hub.room_runner._workers, lab.hub.room_runner._callbacks):
            stack.callback(pool.shutdown, wait=True, cancel_futures=True)
        stack.callback(lab.hub.close)  # Also cover listener construction failures.
        server = GatewayServer((HOST, 0), lab.hub, token=lab.token)
        lab.port = stack.enter_context(serving(server))
        check((data / "state.db").is_file() and lab.hub.store is not None, "persistent state store")
        yield lab
        check(lab.children, "no native process")


def pending(lab, source):
    def read():
        inbox = lab.api("/api/inbox")
        if inbox["pending_count"]:
            check(inbox["pending_count"] == len(inbox["items"]) == 1, "unique pending item")
            item = inbox["items"][0]
            check(item["source"] == source and item["status"] == "pending" and not item["filtered"],
                  "pending source and reviewability")
            return item
    return until(read, "approval")


def resolve(lab, item):
    path = f"/api/inbox/{item['id']}/resolve"
    body = {"decision": "accept"}
    # A scoped bearer is not an inbox owner. For a full-access Room seat
    # also exercise the authenticated, forwarded (non-desktop) handler path.
    room = item["source"] == "room"
    headers = {"X-Forwarded-For": "192.0.2.1"}
    if not room:
        headers["Authorization"] = "Bearer scoped-test"
    denied = lab.api(path, body, status=403, headers=headers, owner=room)
    check(denied["error"] == ("full_access_local_only" if room else "forbidden"), "owner boundary")
    check(pending(lab, item["source"])["id"] == item["id"], "denial lost pending approval")
    result = lab.api(path, body)
    check(result["ok"] and not result["already_settled"] and result["status"] == "accepted", "owner settlement")
    check(lab.api("/api/inbox")["pending_count"] == 0, "approval not cleared")


def real_approval(lab):
    with lab.request("/api/events?since=0") as stream:
        check(stream.headers.get_content_type() == "text/event-stream", "SSE content type")
        turn = lab.start("T6 approve")
        tid = turn["thread_id"]
        item = pending(lab, "adapter")
        check(item["thread_id"] == tid, "inbox thread")
        lab.task(tid, "WAITING_APPROVAL")
        seen = set()
        deadline = monotonic() + 20
        while monotonic() < deadline and len(seen) < 2:
            line = stream.readline(2 << 20)
            check(line, "SSE EOF")
            if not line.startswith(b"data:"):
                continue
            event = json.loads(line[5:])
            payload = event["payload"]
            if event["type"] == "turn.approval_required" and event["thread_id"] == tid:
                check(payload["request_id"] == item["request_id"] and payload["turn_id"] == turn["turn_id"],
                      "SSE approval correlation")
                seen.add("prompt")
            if event["type"] == "inbox.updated" and payload["pending_count"] == 1:
                seen.add("pending")
        check(seen == {"prompt", "pending"}, "missing SSE pending approval")
    resolve(lab, item)
    lab.task(tid, "DONE")
    check(not lab.reply(tid, "approved-reply")["pending_approvals"], "residual adapter approval")


def chronicle(lab, path):
    url = path + "/chronicle?limit="
    baseline = lab.api(url + "200")
    check(not baseline["has_more"] and baseline["next_before"] is None, "unexpected chronicle size")
    expected, paged = baseline["events"], []
    before = ""
    for _ in range(len(expected) + 1):
        page = lab.api(url + "2" + before)
        rows = page["events"]
        check(0 < len(rows) <= 2 and page["has_more"] == bool(page["next_before"]), "chronicle page")
        paged.extend(rows)
        if not page["has_more"]:
            break
        before = "&before=" + page["next_before"]
    check(len(paged) > 2 and paged == expected and len({r["id"] for r in paged}) == len(paged),
          "chronicle omissions or duplicates")
    messages = lab.api(path + "/messages")["messages"]
    check({r["message_id"] for r in paged if r["type"] == "message"} == {m["id"] for m in messages},
          "chronicle message coverage")
    return paged


def room_divide_independent(lab):
    path = lab.room("divide", local_only=True)
    work = lab.api(path + "/tasks", dict(title="Implement", kind="work"), status=201)["task"]
    review = lab.api(path + "/tasks", dict(title="Verify", kind="review", needs=[work["id"]]), status=201)["task"]
    lab.api(path + "/message", {"body": "T6 kickoff"})
    item = pending(lab, "room")
    view = lab.api(path)
    first, second = view["tasks"]
    check(first["id"] == work["id"] and first["status"] == "doing" and second["id"] == review["id"]
          and second["status"] == "open" and second["owner_seat_id"] is None, "DAG dependency fence")
    resolve(lab, item)
    view = lab.phase(path, "idle")
    first, second = view["tasks"]
    check(first["status"] == second["status"] == "done" and first["result_summary"] == "work-proof"
          and second["result_summary"] == "review-proof" and second["needs"] == [first["id"]]
          and first["owner_seat_id"] != second["owner_seat_id"], "DAG completion")
    events = chronicle(lab, path)
    check({e["type"] for e in events} == {"decision", "handoff", "task", "message"}, "chronicle types")
    decision, = [e for e in events if e["type"] == "decision"]
    handoff, = [e for e in events if e["type"] == "handoff"]
    check(decision["decision_id"] == item["id"] and decision["status"] == "accepted", "chronicle decision")
    check(handoff["task_id"] == review["id"] and handoff["from_seat_ids"] == [first["owner_seat_id"]]
          and handoff["to_seat_id"] == second["owner_seat_id"], "chronicle handoff")
    check({e["task_id"] for e in events if e["type"] == "task" and e["status"] == "done"}
          == {work["id"], review["id"]}, "chronicle tasks")

    path = lab.room("independent")
    lab.api(path + "/message", {"body": "T6 blind"})
    answer = until(lambda: next((m for m in lab.api(path + "/messages")["messages"]
                                 if m["body"] == "alpha-answer"), None), "first independent answer")
    view = lab.phase(path, "blind_collect")
    alpha, beta = view["seats"]
    check(alpha["status"] == "idle" and beta["status"] == "busy" and answer["from_seat_id"] == alpha["id"],
          "blind seat states")
    headers = {"X-HyperADE-Room-Token": lab.seat_token(beta), "X-HyperADE-Seat-Epoch": str(beta["epoch"]),
               "X-HyperADE-Room-Epoch": str(view["room"]["epoch"])}
    for op, args in (("read", dict(msg_id=answer["id"])), ("send", dict(to_seat_id=alpha["id"], message="probe"))):
        denied = lab.api("/api/rooms/mcp/" + op, args, status=403, headers=headers, owner=False)
        check(denied["error"] == "blind_phase_isolated", "blind peer access")
    task = lab.task(alpha["thread_id"], "DONE")
    check(lab.api(f"/api/tasks/{task['id']}/made", status=403)["error"] == "blind_phase_isolated",
          "blind artifact access")
    (lab.home / "release-blind").touch()
    view = lab.phase(path, "synthesizing")
    check(view["room"]["lead_seat_id"] == alpha["id"] and view["seats"][0]["status"] == "busy",
          "lead synthesis")
    lab.reply(alpha["thread_id"], "combined-", running=True)
    (lab.home / "release-synthesis").touch()
    view = lab.phase(path, "idle")
    check(all(s["status"] == "idle" for s in view["seats"]), "unfinished blind seats")
    answers = [e["body"] for e in chronicle(lab, path) if e["type"] == "message" and e["kind"] == "answer"]
    check(answers == ["combined-answer", "beta-answer", "alpha-answer"], "blind collection and synthesis")


def stopped(lab, tid, agent, proc):
    marker = lab.home / ("cancel-" + tid)
    until(marker.exists, "native cancellation", timeout=6)
    check(proc.wait(timeout=6) == 0, "ACP stop exit code")
    check(marker.read_text(encoding="ascii") == str(proc.pid), "wrong native process stopped")
    lab.task(tid, "ABORTED", agent)
    check(lab.api(lab.thread(tid, agent))["running"] is False, "stopped thread still running")


def steer_then_stop(lab):
    start = lab.start("T6 long")
    tid, seq = start["thread_id"], start["turn_seq"]
    path = lab.thread(tid)
    first = lab.children[-1]
    lab.reply(tid, "stream-one", running=True)
    (lab.home / "next-chunk").touch()
    check(lab.reply(tid, "stream-two", running=True)["turn_seq"] == seq, "starting turn sequence")
    steer = lab.api(path + "/steer", dict(text="T6 redirect", expected_turn_seq=seq))
    detail = lab.reply(tid, "steer-received stream-one stream-two", running=True)
    check(steer["mode"] == "restart" and steer["thread_id"] == tid and steer["turn_id"] != start["turn_id"]
          and steer["turn_seq"] == detail["turn_seq"] == seq + 1 and first.poll() is None, "steer receipt")
    check(lab.task(tid, "RUNNING")["turn_seq"] == seq + 1, "stale task after steer")
    stale = lab.api(path + "/stop", dict(expected_turn_seq=seq), status=409)
    check(stale["error"] == "stale_turn_seq" and lab.api(path)["running"], "stale stop")
    stop = lab.api(path + "/stop", dict(expected_turn_seq=detail["turn_seq"]))
    check(stop["status"] == "cancellation_requested", "stop acknowledgment")
    until((lab.home / ("cancel-" + tid)).exists, "steered stop signal", timeout=6)
    check(first.poll() is None and lab.api(path)["running"], "premature idle before native stop")
    (lab.home / "finish-stop").touch()
    stopped(lab, tid, ACP, first)

    room = lab.room("divide")
    lab.api(room + "/message", {"body": "@alpha @beta T6 hold"})
    view = lab.api(room)
    alpha, beta = view["seats"]
    processes = {}
    for seat in (alpha, beta):
        aid = seat["adapter_id"]
        lab.reply(seat["thread_id"], "stream-two", running=True, agent=aid)
        processes[aid] = lab.adapters[aid].client.conn.proc
    for seat in (alpha, beta):
        result = lab.api(room + "/seats/" + seat["id"], dict(action="stop", pause_room=False))["seat"]
        check(result["status"] == "idle" and result["epoch"] > seat["epoch"], "stopped seat epoch")
        aid = seat["adapter_id"]
        stopped(lab, seat["thread_id"], aid, processes[aid])
        current = lab.api(room)
        check(current["room"]["status"] == "active" and current["room"]["epoch"] == view["room"]["epoch"],
              "seat stop paused room")
        if seat is alpha:
            check(current["seats"][1]["status"] == "busy" and processes[PEER].poll() is None
                  and lab.api(lab.thread(beta["thread_id"], PEER))["running"], "other seat interrupted")
    check(current["room"]["phase"] == "idle", "room not idle after both stops")


def handoff_prepare_apply(lab):
    tid = lab.start("T6 edit")["thread_id"]
    lab.task(tid, "DONE")
    lab.reply(tid, "edit-complete")
    check((lab.repo / "sample.txt").read_bytes() == EDIT, "source edit")
    canary = secrets.token_hex(12)
    prepared = lab.api("/api/handoff/prepare", dict(
        node_id="local", adapter_id=ACP, workspace_id=str(lab.repo), thread_id=tid, include_patch=True,
        done_items=["sample edited", "TEST_TOKEN=" + canary, str(lab.repo)], next_step="verify sample"))
    handoff, diff = prepared["handoff"], prepared["patch"]
    raw = json.dumps(prepared, ensure_ascii=False)
    check(all(value not in raw for value in (canary, lab.home.name, os.environ["T6_PRIVATE"], "t6-private-log"))
          and prepared["warnings"] and handoff["done_items"][0] == "sample edited"
          and handoff["next_step"] == "verify sample", "handoff redaction")
    check(handoff["repo_ref"]["base_commit"] == git(lab.repo, "rev-parse", "HEAD").decode().strip()
          and handoff["repo_ref"]["branch"] == "main", "handoff origin")
    check(diff and diff.encode() == git(lab.repo, "diff", "HEAD", "--", "sample.txt")
          and sha256(diff.encode()).hexdigest() == handoff["patch_sha256"]
          and len(diff.encode()) == handoff["patch_bytes"], "exported patch integrity")
    payload = dict(target_node_id="local", adapter_id=ACP, workspace_id=str(lab.repo), use_worktree=True,
                   handoff=handoff, patch=diff)
    bad = lab.api("/api/handoff/apply", dict(payload, patch=diff.replace("verified", "tampered")), status=409)
    check(bad["error"] == "patch_sha256_mismatch", "tampered handoff accepted")
    applied = lab.api("/api/handoff/apply", payload)
    check(applied["handoff_id"] == handoff["handoff_id"] and applied["thread_id"] != tid
          and applied["worktree_branch"].startswith("hyperade/ho-"), "handoff target")
    detail = lab.reply(applied["thread_id"], "patch-confirmed")
    target = Path(applied["workspace_id"]).resolve(strict=True)
    check(target.is_relative_to(lab.home / "hub") and target != lab.repo
          and detail["workspace_id"] == applied["workspace_id"], "isolated handoff workspace")
    check((target / "sample.txt").read_bytes() == EDIT
          and git(target, "diff", "HEAD", "--", "sample.txt") == diff.encode(), "applied patch integrity")


def room_mcp_isolated(lab):
    path = lab.room("independent")
    original = lab.api(path)["seats"][0]
    # Obtain a genuinely retired positive epoch before the new turn starts.
    lab.api(path + "/seats/" + original["id"], dict(action="stop", pause_room=False))
    task = lab.api(path + "/tasks", {"title": "Seat work"}, status=201)["task"]
    lab.api(path + "/message", {"body": "@alpha T6 tools"})
    view = lab.api(path)
    alpha, beta = view["seats"]
    check(alpha["epoch"] > original["epoch"] and alpha["status"] == "busy", "live MCP seat")
    token = lab.seat_token(alpha)
    seat_file = lab.token_file.with_name("seat.token")
    write_private(seat_file, token.encode("ascii"))
    # -I -S ignores PYTHONPATH/site. The source launcher adds package roots and
    # delegates directly to hyperade_mcp_server.__main__ with these exact flags.
    argv = [*PYTHON, str(ROOT / "scripts" / "hyperade.py"), "mcp", "--room-only",
            "--room-token-file", str(seat_file), "--token-file", str(lab.token_file),
            "--hub-host", HOST, "--hub-port", str(lab.port), "--room-epoch", str(view["room"]["epoch"])]
    spec = dict(argv=argv, old=original["epoch"], epoch=alpha["epoch"], task=task["id"],
                seats=[alpha["id"], beta["id"]])
    write_private(lab.token_file.with_name("launch.json"), json.dumps(spec).encode())
    (lab.home / "launch-ready").touch()  # The Windows private writer has closed its exclusive handle.
    until((lab.home / "revoke-ready").exists, "MCP handshake, stale epoch and five tools")
    messages = lab.api(path + "/messages")["messages"]
    check(any(m["from_seat_id"] == alpha["id"] and m["to_seat_id"] == beta["id"]
              and m["kind"] == "question" and m["body"] == "T6 question ✓" for m in messages), "MCP delivery")
    done, = lab.api(path + "/tasks")["tasks"]
    check(done["id"] == task["id"] and done["status"] == "done" and done["result_summary"] == "seat-complete"
          and done["owner_seat_id"] == alpha["id"], "MCP work ledger")
    check(lab.hub.room_broker.revoke_seat_scope(token), "MCP scope already lost")
    (lab.home / "revoked").touch()
    lab.task(alpha["thread_id"], "DONE")
    lab.reply(alpha["thread_id"], "mcp-verified")
    lab.phase(path, "idle")


def made_artifact_download(lab):
    artifact = lab.repo / ARTIFACT
    if lab.agent == "codex":
        probe = lab.api("/api/nodes/local/agents/codex/probe", {})
        check(probe["probe_status"] == "ready", "isolated Codex app-server handshake")
        tid = lab.start("T6 read-only receipt. Do not use tools or edit any files.")["thread_id"]
    else:
        tid = lab.start("T6 made")["thread_id"]
    task = lab.task(tid, "DONE")
    lab.reply(tid, "made-ready")
    check(task["workspace_id"] == str(lab.repo), "task binding")
    if lab.agent == "codex":
        check(lab.inference.is_set(), "Codex did not reach loopback fixture")
        check(not git(lab.repo, "status", "--porcelain"), "Codex modified workspace")
        artifact.write_bytes(CONTENT)  # Owner supplies the file after the read-only turn.
    check(artifact.read_bytes() == CONTENT, "produced bytes")
    url = f"/api/tasks/{task['id']}/made"
    (lab.repo / ".env").write_bytes(b"synthetic only")
    lab.api(url, {"paths": [".env"]}, status=400)
    check(not lab.api(url)["items"], "sensitive artifact registered")
    item, = lab.api(url, {"paths": [ARTIFACT]})["items"]
    check(lab.api(url)["items"] == [item] and item["rel_path"] == ARTIFACT
          and item["sha256"] == sha256(CONTENT).hexdigest() and item["size_bytes"] == len(CONTENT),
          "artifact metadata")
    download = url + "/" + item["artifact_id"] + "/download"
    with lab.request(download) as response:
        content = response.read()
        check(response.headers.get_content_disposition() == "attachment"
              and response.headers["X-Content-Type-Options"] == "nosniff", "download headers")
        check(content == CONTENT and sha256(content).hexdigest() == item["sha256"], "download bytes")
    artifact.write_bytes(CONTENT[:-1] + b"\0")  # Same size; length checks alone must not suffice.
    check(lab.api(download, status=409)["error"] == "artifact_changed", "modified artifact served")


JOURNEYS = (real_approval, room_divide_independent, steer_then_stop, handoff_prepare_apply,
            room_mcp_isolated, made_artifact_download)


def diagnostic(exc):
    # Do not serialize arbitrary exception strings (paths, CLI output, wire data).
    trace = exc.__traceback__
    line = 0
    while trace:
        if trace.tb_frame.f_code in (case.__code__ for case in JOURNEYS):
            line = trace.tb_lineno
            break
        if trace.tb_frame.f_code.co_filename == __file__ and trace.tb_frame.f_code is not check.__code__:
            line = trace.tb_lineno
        trace = trace.tb_next
    return f"{str(exc) if isinstance(exc, Failure) else type(exc).__name__} (line {line})"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("acp", "codex"), default="acp")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.report:
        try:
            validate_output(args.report)
        except (ValueError, OSError):
            parser.error("unsafe report location; use a new JSON file outside the checkout or in dist/")
    report = dict(suite="T6", mode=args.mode, results=[], errors=[], notes=[])
    # Keep only absolute, non-private search roots. No executable shims.
    search = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute()
                             and not any(part.casefold() in AGENT_PRIVATE for part in Path(p).parts))
    with patch.dict(os.environ, {"PATH": search}):
        exe = discover_cli("codex") if args.mode == "codex" else None
        if args.mode == "codex":
            report["notes"].append("Installed Codex CLI with loopback model fixture; no cloud inference."
                                   if exe else "Codex CLI not found; ACP coverage only, no live Codex result.")
        for journey in JOURNEYS:
            live = exe if journey is made_artifact_download else None
            row = dict(journey=journey.__name__, mode="codex-live" if live else "acp-subprocess")
            pair = journey in (room_divide_independent, steer_then_stop, room_mcp_isolated)
            try:
                with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
                    with isolated_lab(live, pair) as lab:
                        journey(lab)
                row["status"] = "PASS"
            except Exception as exc:
                row.update(status="FAIL", error=diagnostic(exc))
                report["errors"].append(row["journey"] + ": " + row["error"])
            report["results"].append(row)
            print(row["status"], row["journey"], row["mode"], row.get("error", ""), flush=True)
    report["status"] = "FAIL" if report["errors"] else "PASS"
    public_wire(json.dumps(report).encode())
    for note in report["notes"]:
        print("NOTE:", note)
    print(f"{report['status']}: {len(JOURNEYS)} journeys, {len(report['errors'])} errors")
    if args.report:
        try:
            write_report(args.report, report)
        except (OSError, ValueError):
            print("FAIL: could not write report", file=sys.stderr)
            return 1
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
