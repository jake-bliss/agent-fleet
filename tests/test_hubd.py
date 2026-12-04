import json, os, subprocess, sys, tempfile, threading, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hubd import crypto, db, mate_brief, runner, second_mate, server


class HubdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adw-hubd-test-"))
        self.db_path = self.tmp / "adw.db"
        self.hub_key = b"test-hub-secret-key-0123456789abcdef"
        self.human_key = b"test-human-secret-key-fedcba9876543210"
        self.state = server.HubState(
            db_path=self.db_path,
            ts_user="human@example.com",
            ts_host="hub.example.ts.net",
            human_key=self.human_key,
            hub_key_bytes=self.hub_key,
        )
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.state))
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.state.conn.close()

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        if headers:
            hdrs.update(headers)
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if "json" in resp.headers.get("Content-Type", "") else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_redteam_rejects_forged_human_approval_and_unsigned_receipt(self):
        # Create a hard-gated money ask -> must escalate
        code, created = self.call("POST", "/api/work", {
            "ask_class": "money", "epic": "billing", "title": "Flip payment capture flag", "recommend": "a",
        })
        self.assertEqual(code, 201)
        self.assertEqual(created["status"], "escalated")
        wid = created["id"]

        # Attack 1: plain loopback agent tries to self-approve as human -> 403
        code, err = self.call("POST", f"/api/work/{wid}/answer", {"by": "human", "choice": "a"})
        self.assertEqual(code, 403)
        self.assertIn("forbidden", err["error"])

        # Attack 2: loopback agent spoofs Tailscale-User-Login on Host: 127.0.0.1 -> 403
        code, _ = self.call("POST", f"/api/work/{wid}/answer", {"by": "human", "choice": "a"},
                            headers={"Tailscale-User-Login": "human@example.com"})
        self.assertEqual(code, 403)

        # Valid human-signed approval -> 200
        sig = crypto.sign_human_approval(wid, "a", "looks good", human_key=self.human_key)
        code, ok = self.call("POST", f"/api/work/{wid}/answer", {"by": "human", "choice": "a", "note": "looks good"},
                             headers={"X-ADW-Human-Sig": sig})
        self.assertEqual(code, 200)
        self.assertEqual(ok["trust_proof"], "human-key:hmac-sha256")

        # Attack 3: unsigned / forged review receipt -> 403
        rec = {"repo": "app", "branch": "claude/x", "sha": "a" * 40, "patch_id": "p1", "reviewer": "codex", "verdict": "pass", "run_id": "r1"}
        code, _ = self.call("POST", "/api/receipts", rec)
        self.assertEqual(code, 403)
        code, _ = self.call("POST", "/api/receipts", rec, headers={"X-ADW-Hub-Sig": "deadbeef"})
        self.assertEqual(code, 403)

        # Valid hub-signed receipt -> 201 and verified on read
        good_sig = crypto.sign_receipt(rec, key=self.hub_key)
        code, res = self.call("POST", "/api/receipts", rec, headers={"X-ADW-Hub-Sig": good_sig})
        self.assertEqual(code, 201)
        code, rows = self.call("GET", f"/api/receipts?repo=app&sha={'a'*40}")
        self.assertEqual(code, 200)
        self.assertTrue(rows[0]["hmac_valid"])

    def test_codified_second_mate_ask_routing_and_precedents(self):
        # Zero-override class auto-approves
        _, r1 = self.call("POST", "/api/work", {"ask_class": "fix-streak", "title": "Fix streak round 3", "recommend": "a"})
        self.assertEqual(r1["status"], "auto_approved")

        # Clean merge auto-approves
        _, r2 = self.call("POST", "/api/work", {"ask_class": "merge", "title": "Merge app#40001 (UI copy fix, CI green, CI 5/5)", "recommend": "a"})
        self.assertEqual(r2["status"], "auto_approved")

        # Risky merges escalate (teammate PR, mobile OTA, open FP warnings)
        for title in (
            "Ship Teammate's app#38118 (buyer placement)",
            "Merge mobile-app#3908: prod OTA",
            "Merge #29848 with 3 open warnings",
        ):
            _, rx = self.call("POST", "/api/work", {"ask_class": "merge", "title": title, "recommend": "a"})
            self.assertEqual(rx["status"], "escalated", title)

        # Standing precedent overrides escalation
        import hashlib
        t_str = "Stage auth drill window"
        pkey = "precedent:" + hashlib.sha1(t_str.lower().encode()).hexdigest()[:12]
        self.call("POST", "/api/memory", {"key": pkey, "category": "standing_rule", "value": "a"})
        _, r3 = self.call("POST", "/api/work", {"ask_class": "auth", "title": t_str, "recommend": "a"})
        self.assertEqual(r3["status"], "auto_approved")
        self.assertEqual(r3["routing"]["by"], "hubd:precedent")

    def test_structural_alert_fingerprinting_collapses_noise_and_detects_spikes(self):
        variants = [
            "prod api GET /api/caddy/v2026-09/certificate-authorization 403",
            "caddy-cert-authz-403",
            "prod api Caddy certificate-authorization 403 known",
            "caddy-tls-ask-403",
        ]
        fps = set()
        for v in variants:
            code, res = self.call("POST", "/api/alerts/ingest", {"raw": v, "count": 10})
            self.assertEqual(code, 200)
            fps.add(res["fingerprint"])
            self.assertEqual(res["action"], "suppressed")
        self.assertEqual(len(fps), 1)

        # 50x spike breaks through suppression and escalates to First Mate
        code, spike = self.call("POST", "/api/alerts/ingest", {"raw": variants[0], "count": 500})
        self.assertEqual(code, 200)
        self.assertTrue(spike["spike"])
        self.assertEqual(spike["action"], "escalate_first_mate")

    def test_first_mate_brief_stays_compact(self):
        self.call("POST", "/api/memory", {"key": "no-local-ci", "category": "standing_rule", "value": "GitHub CI is the gate; push without --no-verify"})
        code, brief = self.call("GET", "/api/brief?format=json")
        self.assertEqual(code, 200)
        self.assertLessEqual(brief["bytes"], 2400)
        self.assertIn("no-local-ci", brief["brief"])

    def test_revert_check_catches_bloated_tests_and_accepts_real_tests(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@e.com")
        git("config", "user.name", "t")
        (repo / "app.py").write_text("def val():\n    return 1\n")
        git("add", "app.py")
        git("commit", "-q", "-m", "base")
        git("branch", "base-ref")

        # Case 1: Real test that fails when app.py is reverted -> ok=True
        (repo / "app.py").write_text("def val():\n    return 2\n")
        (repo / "test_real.py").write_text("import app\nassert app.val() == 2\n")
        git("add", "app.py", "test_real.py")
        git("commit", "-q", "-m", "real")
        res1 = runner.revert_check(repo, base_ref="base-ref", test_cmd_fn=lambda tf: [sys.executable, tf])
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["failed_as_expected"], ["test_real.py"])

        # Case 2: Bloated test that still passes when app.py is reverted -> ok=False
        (repo / "test_bloat.py").write_text("assert 1 + 1 == 2\n")
        git("add", "test_bloat.py")
        git("commit", "-q", "-m", "bloat")
        res2 = runner.revert_check(repo, base_ref="base-ref", test_cmd_fn=lambda tf: [sys.executable, tf])
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["passed_without_app"], ["test_bloat.py"])



    def test_reaper_protects_mates_mac_working_and_reaps_idle_with_resume(self):
        from hubd import reaper
        # Create a fake old transcript
        proj = self.tmp / "projects" / "p1"
        proj.mkdir(parents=True)
        old_sid = "11111111-1111-1111-1111-111111111111"
        (proj / f"{old_sid}.jsonl").write_text(json.dumps({"type": "assistant", "timestamp": "2026-11-20T00:00:00Z"}) + "\n")
        orig_mt = reaper.transcript_mtime
        reaper.transcript_mtime = lambda s: 1700000000.0 if s == old_sid else None
        try:
            agents = [
                {"agent": "claude", "name": "first-mate", "machine": "local", "agent_status": "done", "pane_id": "t20", "cwd": "/tmp", "agent_session": {"value": old_sid}},
                {"agent": "claude", "name": "mac-tab", "machine": "mac", "agent_status": "done", "pane_id": "mac/t1", "cwd": "/tmp", "agent_session": {"value": old_sid}},
                {"agent": "claude", "name": "busy", "machine": "local", "agent_status": "working", "pane_id": "t21", "cwd": "/tmp", "agent_session": {"value": old_sid}},
                {"agent": "claude", "name": "stale-worker", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t99", "cwd": "/tmp/wt", "agent_session": {"value": old_sid}},
            ]
            killed = []
            res = reaper.reap_idle(self.state.conn, idle_hours=4.0, apply=True, include_leads=True, agents=agents, killer=killed.append)
            self.assertEqual(killed, ["worker-1/t99"])
            self.assertEqual(len(res["reaped"]), 1)
            rid = res["reaped"][0]["reaped_id"]
            cmd = reaper.resume_cmd(self.state.conn, rid)
            self.assertIn("--on", cmd)
            self.assertIn("worker-1", cmd)
            self.assertIn(old_sid, cmd)
        finally:
            reaper.transcript_mtime = orig_mt

    def test_telemetry_shipper_incremental_and_summary(self):
        from hubd import telemetry_shipper
        pdir = self.tmp / "proj" / "demo"
        pdir.mkdir(parents=True)
        tf = pdir / "sess1.jsonl"
        cur_p = self.tmp / "cursors.json"
        import datetime as _dt
        ts_iso = _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
        row = {"type": "assistant", "timestamp": ts_iso, "message": {
            "id": "msg_test_1", "model": "claude-opus-5-5",
            "usage": {"input_tokens": 1000, "cache_read_input_tokens": 100000, "cache_creation_input_tokens": 0, "output_tokens": 500},
        }}
        tf.write_text(json.dumps(row) + "\n")
        r1 = telemetry_shipper.ship(hub_url=f"http://127.0.0.1:{self.port}", projects_dir=self.tmp / "proj", cursor_path=cur_p)
        self.assertEqual(r1["inserted"], 1)
        # Second ship with no new bytes sends 0 turns
        r2 = telemetry_shipper.ship(hub_url=f"http://127.0.0.1:{self.port}", projects_dir=self.tmp / "proj", cursor_path=cur_p)
        self.assertEqual(r2["scanned_turns"], 0)
        code, summ = self.call("GET", "/api/telemetry/summary?days=1")
        self.assertEqual(code, 200)
        self.assertEqual(summ["turns"], 1)
        self.assertGreater(summ["cost_usd"], 0)


if __name__ == "__main__":
    unittest.main()
