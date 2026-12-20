"""Room v1.0.1 regressions through the isolated Hub/Node HTTP fixture."""

from hashlib import sha256
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import Mock, patch

from hyperade_adapter_base import AdapterError
from hyperade_hub_gateway.remote import reply
from hyperade_state_store import events, rooms
import test_room_runner as fixture


class RoomV101Tests(unittest.TestCase):
    def setUp(self):
        # Compose the existing fixture without inheriting and rerunning its suite.
        self.f = fixture.RoomRunnerTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def task(self, title, *needs, kind="work"):
        f = self.f
        return f.api("POST", f.path + "/tasks", dict(title=title, kind=kind, needs=list(needs)), 201)["task"]

    def updates(self, since=0):
        with self.f.hub.store.transaction() as db:
            return [json.loads(row["payload_json"])["payload"] for row in events.replay(db, since)
                    if row["type"] == "room.updated"]

    def test_stop_refreshes_sequence_for_same_native_turn_only(self):
        f = self.f
        seat, = f.room(fixture.READER)
        f.send()
        receipt = f.calls[-1][1]
        original = receipt["turn_seq"]
        live = dict(receipt, id=receipt["thread_id"], messages=[], running=True, turn_seq=original + 1)
        f.app.get_thread.side_effect = lambda *_: live

        def stop(adapter, tid, action, text, *, expected_turn_seq):
            self.assertEqual((adapter, tid, action, text), ("codex", live["id"], "stop", ""))
            self.assertEqual(f.state()["seats"][0]["status"], "busy")
            if expected_turn_seq != live["turn_seq"]:
                raise AdapterError(409, "stale_turn_seq", "Steered")
            live["running"] = False
            return {"ok": True}

        f.app.steer_or_stop.side_effect = stop
        self.assertEqual(f.seat(seat, action="stop", pause_room=False)["status"], "idle")
        self.assertFalse(live["running"])
        self.assertEqual(receipt["turn_seq"], original)
        self.assertEqual([c.kwargs["expected_turn_seq"] for c in f.app.steer_or_stop.call_args_list],
                         [original, original + 1])
        f.app.get_thread.assert_called_once_with("codex", live["id"])

    def test_stale_stop_rejects_recycled_turn_and_bounds_steer_races(self):
        f = self.f
        seat, = f.room(fixture.READER)
        f.send()
        receipt = f.calls[-1][1]
        detail = dict(receipt, id=receipt["thread_id"], messages=[], running=True, turn_seq=receipt["turn_seq"] + 1)
        f.app.steer_or_stop.side_effect = AdapterError(409, "stale_turn_seq", "Changed")
        for fields in (dict(turn_id="successor"), dict(node_instance_id="new"), dict(turn_seq=True),
                       dict(turn_seq=receipt["turn_seq"]), dict(running=False), dict(seat_epoch=2)):
            with self.subTest(fields=fields):
                f.app.steer_or_stop.reset_mock()
                f.app.get_thread.side_effect = lambda *_: detail | fields
                error = f.api("POST", f.seat_path(seat), {"action": "stop"}, 409)
                self.assertEqual(error["error"], "stale_turn_seq")
                f.app.steer_or_stop.assert_called_once()
                self.assertEqual(f.state()["seats"][0]["status"], "busy")
        f.app.steer_or_stop.reset_mock()
        f.app.get_thread.side_effect = [detail, dict(detail, turn_seq=detail["turn_seq"] + 1)]
        error = f.api("POST", f.seat_path(seat), {"action": "stop"}, 409)
        self.assertEqual(error["error"], "stale_turn_seq")
        self.assertEqual(f.app.steer_or_stop.call_count, 3)
        self.assertEqual(f.state()["room"]["status"], "active")
        self.assertEqual(f.state()["seats"][0]["status"], "busy")
        self.assertFalse(f.runner._retiring)

    def test_pause_does_not_commit_idle_on_unconfirmed_stop(self):
        f = self.f
        f.room(fixture.READER)
        f.send()
        f.app.steer_or_stop.return_value = {"ok": False}
        self.assertEqual(f.api("POST", f.path + "/pause", {}, 502)["error"], "stop_unconfirmed")
        self.assertEqual(f.state()["seats"][0]["status"], "busy")
        f.app.steer_or_stop.side_effect = [AdapterError(409, "thread_busy", "Busy"), {"ok": True}]
        self.assertEqual(f.api("POST", f.path + "/pause", {})["room"]["status"], "paused")
        self.assertEqual(f.app.steer_or_stop.call_count, 3)
        self.assertFalse(f.runner._running)

    def test_remote_stop_never_replays_an_executed_failure(self):
        f = self.f
        node = f.hub.remote["peer"] = Mock(snapshot_instance_id="pin", allowlist=None)
        self.addCleanup(f.hub.remote.pop, "peer", None)
        receipt = dict(thread_id="thread", turn_id="same", turn_seq=7, node_instance_id="pin")
        node.request.side_effect = [
            reply([dict(id="source", path="/remote/source")]), reply(receipt),
            reply({"error": "stale_turn_seq", "executed": False}, 409),
            reply(dict(receipt, id="thread", turn_seq=9, running=True)),
            reply({"error": "stale_turn_seq", "executed": True, "action_completed": False}, 409)]
        seat, = f.room(dict(fixture.READER, node_id="peer"))
        f.send()
        result = f.api("POST", f.seat_path(seat), {"action": "stop"}, 409)
        self.assertIs(result["executed"], True)
        self.assertIs(result["action_completed"], False)
        calls = node.request.call_args_list[-3:]
        self.assertEqual([c.args[0] for c in calls], ["POST", "GET", "POST"])
        self.assertEqual([json.loads(c.args[3])["expected_turn_seq"] for c in calls[::2]], [7, 9])
        self.assertEqual(f.api("POST", f.seat_path(seat), {"action": "stop"}, 409), result)
        state = f.state()
        self.assertEqual((state["seats"][0]["status"], state["room"]["status"]), ("busy", "active"))
        self.assertEqual(node.request.call_count, 5)
        f.runner._stop(list(f.runner._running.values()))
        self.assertEqual(node.request.call_count, 5)

    def test_failed_resume_drops_isolation_and_accepts_new_confirmed_approval(self):
        f = self.f
        seat, = f.room(fixture.READER)
        with f.hub.store.transaction() as db:
            rooms.seat_touch_activity(db, f.rid, seat["id"], thread_id="existing")
        f.app.start_turn.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            f.runner.dispatch(f.rid, "Resume", "timeout")
        self.assertFalse(f.runner._isolated or f.runner._early_prompts)
        self.assertEqual(f.state()["seats"][0]["thread_id"], "existing")
        f.app.get_thread.side_effect = lambda aid, tid: dict(
            id=tid, messages=[], pending_approvals=[dict(request_id="plan", title="Late plan")])
        base = "/api/nodes/local/agents/codex/threads/existing"
        f.api("GET", base)
        path = base + "/approve"
        answer = dict(request_id="plan", decision="accept")
        self.assertEqual(f.api("POST", path, answer, 409)["error"], "unconfirmed_receipt")
        f.app.answer_approval.assert_not_called()
        f.app.start_turn.side_effect = f.start
        f.send("Next")
        call = f.calls[-1]
        self.assertEqual(call[0]["thread_id"], "existing")
        f.publish(call, "turn.approval_required", request_id="plan", title="New plan")
        item, = f.hub.list_inbox({})["items"]
        self.assertEqual((item["source"], item["title"]), ("room", "New plan"))
        f.app.answer_approval.return_value = {"ok": True}
        f.api("POST", path, answer)
        f.app.answer_approval.assert_called_once_with("codex", "existing", "plan", "accept")
        f.finish(call, "Completed")
        self.assertEqual(f.messages()[0]["body"], "Completed")
        self.assertFalse(f.runner._uncertain_threads)

    def test_divide_review_in_middle_of_dag_and_cycle_rejection(self):
        f = self.f
        a, b = f.room(fixture.READER, fixture.SECOND)
        first = self.task("Implement")
        review = self.task("Checkpoint", first["id"], kind="review")
        last = self.task("Publish notes", first["id"], review["id"])
        with f.hub.store.transaction() as db, self.assertRaises(rooms.CyclicDependency):
            rooms.admin_update_task(db, f.rid, first["id"], needs=[last["id"]])
        f.runner.advance_room(f.rid)
        guards = dict(expected_room_epoch=1, expected_seat_epoch=1)
        with f.hub.store.transaction() as db, self.assertRaises(rooms.StaleEpoch):
            rooms.claim_task(db, f.rid, first["id"], b["id"], **guards)
        with f.hub.store.transaction() as db, self.assertRaises(rooms.UnmetDependencies):
            rooms.claim_task(db, f.rid, last["id"], b["id"], **guards)
        self.assertEqual([t["status"] for t in f.state()["tasks"]], ["doing", "open", "open"])
        f.finish(f.call_for(a), "Implementation ready")
        self.assertEqual([t["status"] for t in f.state()["tasks"]], ["done", "doing", "open"])
        self.assertIn("Implementation ready", f.call_for(b)[0]["prompt"])
        f.finish(f.call_for(b), "Reviewed")
        prompt = f.call_for(a)[0]["prompt"]
        self.assertIn("Implementation ready", prompt)
        self.assertIn("Reviewed", prompt)
        f.finish(f.call_for(a))
        self.assertEqual([t["status"] for t in f.state()["tasks"]], ["done"] * 3)
        self.assertEqual(f.state()["room"]["phase"], "idle")
        self.assertEqual(len(f.calls), 3)
        self.assertIn("handoff.completed", {u["reason"] for u in self.updates()})

    def test_review_can_be_first_and_does_not_invent_another_review(self):
        f = self.f
        f.room(fixture.READER)
        review = self.task("Read plan", kind="review")
        work = self.task("Implement plan", review["id"])
        f.runner.advance_room(f.rid)
        self.assertIn(review["id"], f.calls[-1][0]["prompt"])
        f.finish(f.calls[-1], "Plan accepted")
        self.assertIn(work["id"], f.calls[-1][0]["prompt"])
        f.finish(f.calls[-1])
        self.assertEqual(len(f.state()["tasks"]), 2)
        self.assertEqual(f.state()["room"]["phase"], "idle")

    def test_mcp_progress_tracks_committed_epoch_until_terminal(self):
        f = self.f
        seat, = f.room(fixture.READER)
        job = self.task("Work")
        f.runner.advance_room(f.rid)
        turn = f.runner._running[f.rid, seat["id"]]
        initial = turn.task["epoch"]
        args = dict(action="update", task_id=job["id"], expected_task_epoch=initial, summary="Progress")
        updated = f.mcp(seat, "work", **args)["task"]
        self.assertEqual(turn.task["epoch"], updated["epoch"])
        self.assertEqual(f.mcp(seat, "work", 409, **args)["error"], "stale_epoch")
        self.assertEqual(turn.task["epoch"], initial + 1)
        f.mcp(seat, "work", action="update", summary="Second update")
        self.assertEqual(turn.task["epoch"], initial + 2)
        f.finish(f.calls[-1], "Final result")
        task, review = f.state()["tasks"]
        self.assertEqual((task["status"], task["result_summary"], review["status"]), ("done", "Final result", "doing"))
        f.finish(f.calls[-1])
        self.assertEqual(f.state()["room"]["phase"], "idle")

    def test_mcp_need_remains_authoritative_after_terminal(self):
        f = self.f
        seat, = f.room(fixture.READER)
        self.task("Blocked")
        f.runner.advance_room(f.rid)
        active = f.runner._running[f.rid, seat["id"]].task
        f.mcp(seat, "work", action="update", task_id=active["id"], expected_task_epoch=active["epoch"])
        explicit = f.mcp(seat, "work", action="need", summary="Awaiting operator")["task"]
        f.finish(f.calls[-1], "Not a completion")
        self.assertEqual(f.state()["tasks"], [explicit])
        self.assertEqual(explicit["status"], "need")

    @unittest.skipUnless(shutil.which("git"), "Git required")
    def test_read_only_downgrade_retires_clean_checkout_and_never_reads_it_again(self):
        f = self.f
        fixture.repository(f.repo)
        seat, = f.room(fixture.LOCAL)
        f.send()
        f.finish(f.calls[-1])
        bound, = f.state()["seats"]
        old = bound["worktree_workspace_id"]
        self.assertNotEqual(old, "source")
        file = Path(f.catalog[old]) / "file.txt"
        file.write_bytes(b"dirty")
        f.seat(seat, 409, permission_tier="read_only")
        self.assertEqual(file.read_bytes(), b"dirty")
        self.assertEqual(f.state()["seats"], [bound])
        file.write_bytes(b"base\n")
        reader = f.seat(seat, permission_tier="read_only")
        self.assertGreater(reader["epoch"], seat["epoch"])
        self.assertFalse(any(reader[key] for key in ("thread_id", "worktree_task_id", "worktree_branch",
                                                       "worktree_workspace_id")))
        self.assertNotIn(old, f.catalog)
        self.assertNotIn(old, [v[1] for v in f.runner._checkouts.values()])
        with f.hub.store.transaction() as db:
            self.assertIsNone(rooms.get_seat(db, f.rid, seat["id"])["worktree_task_id"])
        self._check_source(reader, f.repo, b"base\n")

    def test_read_only_rebind_and_legacy_checkout_use_source_for_made_paths(self):
        f = self.f
        seat, = f.room(fixture.LOCAL)
        reader = f.seat(seat, action="rebind", **fixture.SECOND)
        self.assertEqual((reader["permission_tier"], reader["workspace_id"]), ("read_only", "second"))
        source = Path(f.catalog["second"])
        source.mkdir()
        (source / "file.txt").write_bytes(b"source")
        with f.hub.store.transaction() as db:
            rooms.seat_touch_activity(db, f.rid, reader["id"], worktree_task_id="old", worktree_branch="hyperade/old")
        view, = f.state()["seats"]
        self.assertIsNone(view["worktree_workspace_id"])
        self.assertIsNone(view["worktree_task_id"])
        self._check_source(reader, source, b"source")
        f.app.worktrees.assert_not_called()

    def _check_source(self, reader, source, content):
        f = self.f
        f.send()
        turn = f.runner._running[f.rid, reader["id"]]
        self.assertEqual((turn.root_path, turn.workspace_id), (source, reader["workspace_id"]))
        self.assertEqual(f.calls[-1][0]["workspace_id"], reader["workspace_id"])
        with f.hub.store.transaction() as db:
            task = rooms.create_task(db, f.rid, title="Inspect")
        result = f.mcp(reader, "work", action="claim", task_id=task["id"], made_paths=["file.txt"])
        self.assertEqual(result["artifacts"][0]["sha256"], sha256(content).hexdigest())
        with f.hub.store.transaction() as db:
            row = db.execute("SELECT workspace_root_real FROM task_artifacts WHERE task_id=?", (task["id"],)).fetchone()
        self.assertEqual(Path(row[0]), source)

    def test_updates_are_lightweight_monotone_and_delta_is_throttled_per_room(self):
        f = self.f
        a, b = f.room(fixture.READER, fixture.SECOND)
        f.send()
        call = f.call_for(a)
        with patch("hyperade_hub_gateway.room_runner.monotonic", return_value=10) as now:
            for _ in range(12):
                f.publish(call, "turn.delta", delta="Do not broadcast this")
            now.return_value = 11
            f.publish(call, "turn.delta", delta="Stale", seat_epoch=99)
            f.publish(call, "turn.delta", delta="Visible to owner")
        f.mcp(a, "send", to_seat_id=b["id"], message="Peer text")
        with f.hub.store.transaction() as db:
            task = rooms.create_task(db, f.rid, title="Task")
        f.mcp(a, "work", action="claim", task_id=task["id"])
        f.mcp(a, "work", action="update", summary="Partial text")
        f.drain()
        before = f.hub.log.cursor()
        f.mcp(a, "send", 400, to_seat_id=a["id"], message="Rollback")
        self.assertEqual(self.updates(before), [])
        updates = self.updates()
        for payload in updates:
            self.assertEqual(set(payload), {"room_id", "reason", "seq"})
            self.assertEqual(payload["room_id"], f.rid)
        seqs = [u["seq"] for u in updates]
        self.assertEqual(seqs, sorted(set(seqs)))
        reasons = [u["reason"] for u in updates]
        self.assertEqual(reasons.count("turn.delta"), 2)
        self.assertTrue({"room.created", "message", "message.sent", "task.claim", "task.update"} <= set(reasons))
        self.assertNotIn("Peer text", json.dumps(updates))

    def test_approval_invalidation_and_real_filtered_chronicle(self):
        f = self.f
        seat, = f.room(fixture.READER)
        f.send()
        call = f.calls[-1]
        f.publish(call, "turn.approval_required", request_id="edit", title="Edit", summary="Check docs")
        f.drain()
        pending, = f.hub.list_inbox({})["items"]
        event, = (e for e in f.api("GET", f.path + "/chronicle")["events"] if e["type"] == "decision")
        self.assertEqual((event["seat_id"], event["status"], event["summary"]), (seat["id"], "pending", "Check docs"))
        self.assertIn("approval.pending", [u["reason"] for u in self.updates()])
        f.app.answer_approval.return_value = {"ok": True}
        f.api("POST", "/api/inbox/" + pending["id"] + "/resolve", {"decision": "accept"})
        f.drain()
        self.assertIn("approval.settled", [u["reason"] for u in self.updates()])
        f.publish(call, "turn.approval_required", request_id="private", title="Hide", filtered=True,
                  summary="Filtered prompt body", options=[{"name": "Secret option"}])
        hidden, = f.hub.list_inbox({})["items"]
        with f.hub.store.transaction() as db:
            # Even a historical row whose body was not erased is projected structurally.
            db.execute("UPDATE decision_items SET title=?, summary=? WHERE id=?",
                       ("Secret title", "Filtered prompt body", hidden["id"]))
            rooms.create_room(db, "Other", "divide", room_id="elsewhere")
            other = rooms.add_seat(db, "elsewhere", **fixture.READER, thread_id=call[1]["thread_id"])
            rooms.record_tool_decision(db, "elsewhere", other["id"], "ExitPlanMode", request_id="edit",
                                       expected_seat_epoch=1, expected_room_epoch=1, summary="Not our room")
        page = f.api("GET", f.path + "/chronicle")
        decisions = {e["decision_id"]: e for e in page["events"] if e["type"] == "decision"}
        self.assertEqual(set(decisions), {pending["id"], hidden["id"]})
        self.assertEqual(decisions[pending["id"]]["status"], "accepted")
        self.assertIsNotNone(decisions[pending["id"]]["settled_at"])
        self.assertEqual(decisions[hidden["id"]]["summary"], "[redacted]")
        for marker in ("Secret title", "Filtered prompt body", "Secret option", "Not our room", "request_id"):
            self.assertNotIn(marker, json.dumps(page))

    def test_default_list_includes_manual_pause_and_brake_not_tombstones(self):
        f = self.f
        ids = {}
        for status in ("active", "paused", "archived", "deleted"):
            f.room()
            ids[status] = f.rid
            if status == "deleted":
                f.api("DELETE", f.path)
                f.api("GET", f.path + "/chronicle", status=410)
            elif status != "active":
                f.api("POST", f.path + ("/pause" if status == "paused" else "/archive"), {})
        f.room(fixture.READER, max_turns=1)
        f.runner.dispatch(f.rid, "Tick", "first")
        f.finish(f.calls[-1])
        with self.assertRaises(rooms.RoomPaused):
            f.runner.dispatch(f.rid, "Tick", "second")
        self.assertIn("max_turns", {e["reason"] for e in self.updates()})

        def listed(query=""):
            return {r["id"] for r in f.api("GET", query)["rooms"]}

        self.assertEqual(listed(), {ids["active"], ids["paused"], f.rid})
        self.assertEqual(listed("?status=all"), listed() | {ids["archived"]})
        self.assertEqual(listed("?status=paused"), {ids["paused"], f.rid})
        for status in ("active", "archived"):
            self.assertEqual(listed("?status=" + status), {ids[status]})
        f.api("GET", "?status=deleted", status=400)

    def test_chronicle_real_task_handoff_and_safe_message_fidelity(self):
        f = self.f
        a, b = f.room(fixture.READER, fixture.SECOND)
        job = self.task("Prepare notes")
        review = self.task("Review notes", job["id"], kind="review")
        f.runner.advance_room(f.rid)
        f.finish(f.call_for(a), "Notes ready")
        self.assertEqual(f.state()["tasks"][1]["owner_seat_id"], b["id"])
        with f.hub.store.transaction() as db:
            rooms.append_message(db, f.rid, root_id="old", kind="system", body="password=fake-value rmtok-" + "a" * 64)
            rooms.append_message(db, f.rid, root_id="old", kind="system", body="Unicode 😀\nsee src/report.token")
        page = f.api("GET", f.path + "/chronicle")
        self.assertEqual(set(page), {"events", "has_more", "next_before"})
        self.assertFalse(page["has_more"])
        self.assertIsNone(page["next_before"])
        rows = page["events"]
        self.assertEqual([r["ts"] for r in rows], sorted((r["ts"] for r in rows), reverse=True))
        self.assertEqual(rows[0]["body"], "Unicode 😀\nsee src/report.token")
        tasks = {r["task_id"]: r for r in rows if r["type"] == "task"}
        self.assertEqual((tasks[job["id"]]["status"], tasks[job["id"]]["result_summary"]), ("done", "Notes ready"))
        handoff, = (r for r in rows if r["type"] == "handoff")
        self.assertEqual((handoff["task_id"], handoff["needs"], handoff["to_seat_id"]),
                         (review["id"], [job["id"]], b["id"]))
        self.assertEqual(handoff["from_seat_ids"], [a["id"]])
        bundle = f.api("GET", f.path + "/messages?include_events=1")
        for marker in ("fake-value", "rmtok-", "a" * 64):
            self.assertNotIn(marker, json.dumps(page))
            self.assertNotIn(marker, json.dumps(bundle))

    def test_chronicle_keyset_ties_200_cap_and_exact_message_pages(self):
        f = self.f
        f.room()
        with f.hub.store.transaction() as db:
            for i in range(211):
                rooms.append_message(db, f.rid, root_id="batch", kind="system", body=str(i), now=17.125)
            rooms.create_task(db, f.rid, title="Tied", now=17.125)
        path = f.path + "/chronicle"
        self.assertEqual(len(f.api("GET", path)["events"]), 100)
        first = f.api("GET", path + "?limit=999")
        self.assertEqual(len(first["events"]), 200)
        self.assertTrue(first["has_more"])
        bundle = f.api("GET", f.path + "/messages?limit=200&include_events=1")
        self.assertEqual(bundle["events"], first["events"])
        self.assertEqual((len(bundle["messages"]), bundle["has_more"]), (200, True))
        with f.hub.store.transaction() as db:
            rooms.append_message(db, f.rid, root_id="batch", kind="system", body="new", now=18)
        last = f.api("GET", path + "?before=" + first["next_before"])
        older = f.api("GET", f.path + "/messages?include_events=1&before=" + first["next_before"])
        self.assertEqual(older["events"], last["events"])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_before"])
        rows = first["events"] + last["events"]
        self.assertEqual(len({r["id"] for r in rows}), 212)
        self.assertEqual([r["body"] for r in rows if r["type"] == "message"], [str(i) for i in reversed(range(211))])
        for query in ("?limit=bad", "?before=0", "?before=" + "f" * 34, "?before_id=1", "?limit=3&limit=4"):
            f.api("GET", path + query, status=400)
        f.api("GET", f.path + "/messages?include_events=true", status=400)


if __name__ == "__main__":
    unittest.main()
