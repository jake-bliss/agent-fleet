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

    def test_reaper_skips_active_jobs_timers_and_notifies_parent(self):
        from hubd import reaper
        import datetime as _dt
        adw_tmp = self.tmp / "adw"
        (adw_tmp / "status").mkdir(parents=True)
        (adw_tmp / "asks").mkdir(parents=True)
        ep_a = adw_tmp / "epics" / "ep-await"
        ep_a.mkdir(parents=True)
        (ep_a / "graph.json").write_text(json.dumps({"segments": [
            {"id": "S1", "status": "awaiting-1209", "pane": "worker-1/t201"},
            {"id": "S2", "status": "building", "note": "worker worker-1/t204"},
        ]}))
        (ep_a / "lead.json").write_text(json.dumps({"pane": "worker-1/t100", "session": "lead-sess"}))
        future = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (adw_tmp / "status" / "sid-timer.log").write_text(f"2026-12-07T00:00:00Z waiting: soak until {future}\n")
        (adw_tmp / "asks" / "d-111111.json").write_text(json.dumps({
            "id": "d-111111", "status": "open", "blocks": "browser check for worker-1/t203"
        }))
        agents = [
            {"agent": "claude", "name": "awaiting-w", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t201", "cwd": "/tmp", "agent_session": {"value": "sid-await"}},
            {"agent": "claude", "name": "timer-w", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t202", "cwd": "/tmp", "agent_session": {"value": "sid-timer"}},
            {"agent": "claude", "name": "ask-w", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t203", "cwd": "/tmp", "agent_session": {"value": "sid-ask"}},
            {"agent": "claude", "name": "busy-child", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t205", "cwd": "/tmp", "agent_session": {"value": "sid-child"}},
            {"agent": "claude", "name": "idle-worker", "machine": "worker-1", "agent_status": "done", "pane_id": "worker-1/t204", "cwd": "/tmp", "agent_session": {"value": "sid-idle"}},
        ]
        orig_mt, orig_adw = reaper.transcript_mtime, reaper.ADW_DIR
        reaper.transcript_mtime = lambda s: 1700000000.0
        reaper.ADW_DIR = adw_tmp
        killed, notices = [], []
        try:
            res = reaper.reap_idle(
                self.state.conn, idle_hours=4.0, apply=True, include_leads=True, agents=agents,
                killer=killed.append, notifier=lambda p, m: notices.append((p, m)),
                pane_inspector=lambda p: {"pid": 555} if p == "worker-1/t205" else {},
                child_checker=lambda m, pid: pid == 555,
            )
            self.assertEqual(killed, ["worker-1/t204"])
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0][0], "worker-1/t100")
            self.assertIn("worker-1/t204", notices[0][1])
            self.assertEqual(res["reaped"][0]["epic"], "ep-await")
        finally:
            reaper.transcript_mtime = orig_mt
            reaper.ADW_DIR = orig_adw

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



    def test_skill_loads_and_cost_per_invocation(self):
        from hubd import telemetry_shipper
        import datetime as _dt
        pdir = self.tmp / "proj_skills" / "d1"
        pdir.mkdir(parents=True)
        now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
        skill_f = self.tmp / "skills" / "sample-skill" / "SKILL.md"
        skill_f.parent.mkdir(parents=True)
        skill_f.write_text("# Sample skill\nSteps and recovery.\n")
        (pdir / "sess1.jsonl").write_text("\n".join([
            json.dumps({
                "type": "assistant", "timestamp": now_iso,
                "message": {
                    "id": "ms1", "model": "claude-sonnet-5-5",
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 0, "output_tokens": 500},
                    "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(skill_f)}}],
                },
            }),
        ]) + "\n")
        res = telemetry_shipper.ship(
            hub_url=f"http://127.0.0.1:{self.port}",
            projects_dir=self.tmp / "proj_skills",
            cursor_path=self.tmp / "sk_cur.json",
            include_remotes=False,
        )
        self.assertGreaterEqual(res["skill_loads_upserted"], 1)
        st, rep = self.call("GET", "/api/skills/report?days=7")
        self.assertEqual(st, 200, rep)
        paths = [s["skill_path"] for s in rep["top_skills"]]
        self.assertTrue(any("sample-skill" in p for p in paths), paths)

    def test_papercuts_log_dedup_search_summary_and_cli(self):
        st1, r1 = self.call("POST", "/api/papercuts", {"tool_or_skill": "rtest", "symptom": "fails outside repo root", "workaround": "cd app first"})
        self.assertEqual(st1, 201, r1)
        st2, r2 = self.call("POST", "/api/papercuts", {"tool_or_skill": "rtest", "symptom": "fails outside repo root"})
        self.assertEqual(st2, 201, r2)
        self.assertEqual(r2["occurrences"], 2)
        env = dict(os.environ, ADW_HUBD_URL=f"http://127.0.0.1:{self.port}")
        p = subprocess.run([str(ROOT / "bin/adw-papercut"), "search", "rtest"], capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("cd app first", p.stdout)

    def test_skill_lint_and_cross_host_drift(self):
        from hubd import skills_obs
        sroot = self.tmp / "lint_skills"
        bad = sroot / "bloated" / "SKILL.md"
        bad.parent.mkdir(parents=True)
        bad.write_text("# Bloated\nSee /home/user/definitely-missing-xyz-path.md\n" + ("plain line\n" * 505))
        rep = skills_obs.skill_lint(
            skill_roots=(sroot,),
            hosts=("hub", "worker-a"),
            host_fetcher=lambda h: {"plan-epic": "aaaaaaaa"} if h == "hub" else {"plan-epic": "bbbbbbbb"},
        )
        self.assertEqual(rep["skills_scanned"], 1)
        codes = {i["code"] for i in rep["findings"][0]["issues"]}
        self.assertEqual(codes, {"body_too_long", "missing_recovery", "stale_paths"})
        self.assertEqual(len(rep["cross_host_drift"]), 1)

    def test_mcp_bloat_audit_detects_unused_inherited_servers(self):
        from hubd import skills_obs
        import datetime as _dt
        adw_d = self.tmp / "adw_cfg"
        adw_d.mkdir()
        (adw_d / "spawned-settings.json").write_text(json.dumps({"enabledPlugins": {"playwright@official": False}}))
        cj = self.tmp / "claude.json"
        cj.write_text(json.dumps({"mcpServers": {"unused-srv": {"type": "http", "url": "https://unused.example/mcp"}, "active-srv": {"type": "http", "url": "https://active.example/mcp"}}}))
        cs = self.tmp / "settings.json"
        cs.write_text(json.dumps({"enabledPlugins": {"unused-plug@official": True}}))
        pdir = self.tmp / "proj_mcp" / "d1"
        pdir.mkdir(parents=True)
        (pdir / "s1.jsonl").write_text(json.dumps({
            "type": "assistant", "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "message": {
                "id": "m1", "model": "claude-sonnet-5-5",
                "usage": {"input_tokens": 500, "cache_read_input_tokens": 68000, "cache_creation_input_tokens": 1500, "output_tokens": 100},
                "content": [{"type": "tool_use", "name": "mcp__active-srv__ping", "input": {}}],
            },
        }) + "\n")
        res = skills_obs.mcp_bloat_audit(adw_dir=adw_d, claude_json=cj, claude_settings=cs, projects_dir=self.tmp / "proj_mcp", days=7)
        self.assertIn("unused-srv", res["unused_inherited_global_mcps"])
        self.assertNotIn("active-srv", res["unused_inherited_global_mcps"])
        self.assertEqual(res["turn1_context_tokens"]["p50"], 70000)

    def test_e1_verification_stamps_dispositions_and_shipper_drain(self):
        from hubd import telemetry_shipper
        st1, r1 = self.call("POST", "/api/verify/stamp", {
            "repo": "app", "branch": "feat-a", "sha": "a" * 40,
            "ci_status": "green", "evidence_present": True,
            "codex_verdict": "pass", "second_verdict": "pass",
            "auto_fix_delta": True, "tamper_mode": "observe", "tamper_flags": [],
        })
        self.assertEqual(st1, 201, r1)
        st2, r2 = self.call("POST", "/api/verify/stamp", {
            "repo": "app", "branch": "feat-b", "sha": "b" * 40,
            "ci_status": "green", "evidence_present": False,
            "codex_verdict": "pass", "second_verdict": "skip",
            "auto_fix_delta": False, "tamper_mode": "observe",
            "tamper_flags": ["rule_file:AGENTS.md"],
        })
        self.assertEqual(st2, 201, r2)
        for disp in ("fixed", "false_positive", "pre_existing"):
            st, r = self.call("POST", "/api/verify/disposition", {
                "repo": "app", "branch": "feat-a", "pr_number": 101,
                "reviewer": "codex", "disposition": disp, "sev": "important",
            })
            self.assertEqual(st, 201, r)
        st_bad, _ = self.call("POST", "/api/verify/disposition", {"repo": "app", "reviewer": "codex", "disposition": "bogus"})
        self.assertEqual(st_bad, 400)
        st_rep, rep = self.call("GET", "/api/verify/report?days=7")
        self.assertEqual(st_rep, 200, rep)
        self.assertEqual(rep["stamps"]["total"], 2)
        self.assertEqual(rep["stamps"]["tamper_flagged"], 1)
        self.assertEqual(rep["stamps"]["auto_fix_delta_used"], 1)
        self.assertAlmostEqual(rep["stamps"]["evidence_pct"], 50.0)
        self.assertAlmostEqual(rep["reviewer_precision"]["codex"]["precision_pct"], 50.0)

        fb = self.tmp / "stamps.jsonl"
        fb.write_text(json.dumps({"repo": "app", "branch": "feat-c", "sha": "c" * 40, "ci_status": "green", "evidence_present": True}) + "\n")
        drained = telemetry_shipper.drain_verification_stamps(hub_url=f"http://127.0.0.1:{self.port}", stamps_path=fb)
        self.assertEqual(drained, 1)
        self.assertEqual(fb.read_text().strip(), "")

    def test_e2_tamper_observe_enforce_and_stamp_fallback(self):
        repo = self.tmp / "e2repo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.STDOUT).strip()
        git("init", "-qb", "main")
        git("config", "user.email", "t@test.local")
        git("config", "user.name", "Test")
        (repo / "AGENTS.md").write_text("# base rubric\n")
        (repo / "lib").mkdir(); (repo / "lib" / "a.rb").write_text("x = 1\n")
        (repo / "spec").mkdir(); (repo / "spec" / "a_spec.rb").write_text("it 'works' do; end\n")
        git("add", "-A"); git("commit", "-qm", "init")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-qb", "feat-tamper")
        (repo / "lib" / "a.rb").write_text("x = 2\n")
        git("add", "-A"); git("commit", "-qm", "base-reviewed")
        base_sha = git("rev-parse", "HEAD")
        (repo / "AGENTS.md").write_text("# weakened rubric\n")
        (repo / "spec" / "a_spec.rb").write_text("xit 'skipped' do; end\n")
        git("add", "-A"); git("commit", "-qm", "tamper")
        head_sha = git("rev-parse", "HEAD")
        gd = Path(git("rev-parse", "--absolute-git-dir"))
        (gd / "adw-receipt.json").write_text(json.dumps({"sha": head_sha, "repo": "e2repo", "ci": {"status": "green"}}))
        (gd / "adw-review-history.json").write_text(json.dumps([
            {"who": "codex", "verdict": "pass", "sha": base_sha},
            {"who": "claude", "verdict": "pass", "sha": base_sha},
        ]))
        gate = str(ROOT / "bin/prepush-gate")
        tier = str(ROOT / "bin/review-tier")
        stamps_fb = self.tmp / "e2_stamps.jsonl"
        env = dict(os.environ, REVIEW_TIER=tier, ADW_HUBD_URL="http://127.0.0.1:1", ADW_STAMPS_JSONL=str(stamps_fb))
        push_in = f"refs/heads/feat-tamper {head_sha} refs/heads/feat-tamper {'0'*40}\n"

        p_obs = subprocess.run(["bash", gate], input=push_in, cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(p_obs.returncode, 0, p_obs.stderr)
        self.assertIn("[tamper-observe]", p_obs.stderr)
        self.assertIn("rule_file:AGENTS.md", p_obs.stderr)
        stamped = json.loads(stamps_fb.read_text().splitlines()[-1])
        self.assertIn("rule_file:AGENTS.md", stamped["tamper_flags"])
        self.assertTrue(stamped["auto_fix_delta"])

        env_enf = dict(env, ADW_TAMPER_GATE="enforce")
        p_blk = subprocess.run(["bash", gate], input=push_in, cwd=str(repo), env=env_enf, capture_output=True, text=True, timeout=15)
        self.assertEqual(p_blk.returncode, 1, p_blk.stderr)
        (repo / ".adw").mkdir(exist_ok=True)
        (repo / ".adw" / "evidence.md").write_text("TAMPER_JUSTIFICATION: intentional rubric update\n")
        p_ok = subprocess.run(["bash", gate], input=push_in, cwd=str(repo), env=env_enf, capture_output=True, text=True, timeout=15)
        self.assertEqual(p_ok.returncode, 0, p_ok.stderr)

    def test_e3_auto_fix_delta_dup_guard_and_three_strike_halt(self):
        repo = self.tmp / "e3repo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.STDOUT).strip()
        git("init", "-qb", "main")
        git("config", "user.email", "t@test.local")
        git("config", "user.name", "Test")
        (repo / "lib").mkdir(); (repo / "lib" / "a.rb").write_text("x = 1\n")
        git("add", "-A"); git("commit", "-qm", "init")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-qb", "feat-e3")
        (repo / "lib" / "a.rb").write_text("x = 2\n")
        git("add", "-A"); git("commit", "-qm", "r1")
        r1 = git("rev-parse", "HEAD")
        (repo / "lib" / "a.rb").write_text("x = 3\n")
        git("add", "-A"); git("commit", "-qm", "tiny-fix")
        r2 = git("rev-parse", "HEAD")
        gd = Path(git("rev-parse", "--absolute-git-dir"))
        (gd / "adw-receipt.json").write_text(json.dumps({"sha": r2, "repo": "e3repo", "ci": {"status": "green"}}))
        (gd / "adw-review-history.json").write_text(json.dumps([
            {"who": "codex", "verdict": "pass", "sha": r1},
            {"who": "neon", "verdict": "pass", "sha": r1},
        ]))
        gate = str(ROOT / "bin/prepush-gate")
        rr = str(ROOT / "bin/review-receipt")
        tier = str(ROOT / "bin/review-tier")
        env = dict(os.environ, HOME=str(self.tmp), ADW_HOME=str(self.tmp / "adw"), REVIEW_TIER=tier, ADW_VERIFY_STAMP="off")
        push_in = f"refs/heads/feat-e3 {r2} refs/heads/feat-e3 {'0'*40}\n"

        p_auto = subprocess.run(["bash", gate], input=push_in, cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(p_auto.returncode, 0, p_auto.stderr)
        self.assertIn("auto-allowed small fix-delta", p_auto.stderr)
        p_off = subprocess.run(["bash", gate], input=push_in, cwd=str(repo), env=dict(env, ADW_AUTO_FIX_DELTA="off"), capture_output=True, text=True, timeout=15)
        self.assertEqual(p_off.returncode, 1, p_off.stderr)

        vf = subprocess.check_output(
            ["bash", rr, "--write-report", "claude", "--mode", "full", "-"],
            input='{"reviewer":"claude","verdict":"pass","findings":[]}',
            cwd=str(repo), env=env, text=True, stderr=subprocess.STDOUT,
        )
        vpath = [ln.split("verdict file: ", 1)[1].strip() for ln in vf.splitlines() if ln.startswith("verdict file: ")][0]
        p_dup = subprocess.run(["bash", rr, "claude", "pass", "dup", "--report", vpath], cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(p_dup.returncode, 3, p_dup.stderr)
        self.assertIn("neon already passed", p_dup.stderr)

        for i, want_rc in [(1, 0), (2, 0), (3, 4)]:
            pf = subprocess.run(["bash", rr, "codex", "fail", f"bug {i}"], cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(pf.returncode, want_rc, f"strike {i}: {pf.stdout} {pf.stderr}")
        pr = subprocess.run(["bash", rr, "--reset-streak", "architectural pivot approved"], cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(pr.returncode, 0, pr.stderr)
        pf_after = subprocess.run(["bash", rr, "codex", "fail", "post-reset 1"], cwd=str(repo), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(pf_after.returncode, 0, pf_after.stderr)

    def test_e5_reliability_checklist_matching_and_cap(self):
        from hubd import checklist
        cl_path = ROOT / "review/reliability-checklist.example.yml"
        mig_diff = (
            "diff --git a/db/migrate/20261207_drop_col.rb b/db/migrate/20261207_drop_col.rb\n"
            "+++ b/db/migrate/20261207_drop_col.rb\n"
            "+remove_column :orders, :legacy_id\n"
        )
        hits = checklist.match_checklist([], diff_text=mig_diff, checklist_path=cl_path, max_items=8)
        self.assertIn("REL-01", [h["id"] for h in hits])
        clean_diff = "diff --git a/README.md b/README.md\n+++ b/README.md\n+Updated docs.\n"
        self.assertEqual(checklist.match_checklist([], diff_text=clean_diff, checklist_path=cl_path), [])

    def test_e4_incident_eval_score_verdict(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("eval_inc", str(ROOT / "evals/eval-review-incidents.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        inc_case = {"kind": "incident", "bug_files": ["app/controllers/sessions_controller.rb"]}
        self.assertTrue(mod.score_verdict(inc_case, {
            "verdict": "fail",
            "findings": [{"file": "app/controllers/sessions_controller.rb", "severity": "important", "confidence": "high"}],
        })["caught"])
        self.assertFalse(mod.score_verdict(inc_case, {"verdict": "pass", "findings": []})["caught"])

    def test_e6_kaizen_phase1_digest_endpoint_and_proposals(self):
        import time
        from hubd import kaizen
        st, body = self.call("GET", "/api/kaizen/digest?days=7")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["mode"], "read_only_phase1")
        adw_d = self.tmp / "kaizen_adw"
        adw_d.mkdir()
        now = int(time.time())
        (adw_d / "review-ledger.jsonl").write_text("\n".join([
            json.dumps({"at": now, "repo": "app", "branch": "b1", "who": "codex", "verdict": "fail"}),
            json.dumps({"at": now, "repo": "app", "branch": "b1", "who": "codex", "verdict": "fail"}),
            json.dumps({"at": now, "repo": "app", "branch": "b1", "who": "codex", "verdict": "fail", "strike_halt": 3}),
            json.dumps({"at": now, "repo": "app", "branch": "b1", "who": "codex", "verdict": "pass"}),
        ]) + "\n")
        (adw_d / "baseline.json").write_text(json.dumps({"runs_per_branch": 6.22, "claude_spend_7d_usd": 5000.0}))
        for disp in ("fixed", "false_positive", "false_positive"):
            self.call("POST", "/api/verify/disposition", {"repo": "app", "reviewer": "codex", "disposition": disp})
        dig = kaizen.build_digest(self.state.conn, days=7.0, adw_dir=adw_d)
        self.assertEqual(dig["pillars"]["3_human_interrupt_load"]["strike_halts"], 1)
        self.assertAlmostEqual(dig["baseline_delta"]["runs_per_branch_delta"], -2.22)
        self.assertLessEqual(len(dig["proposals"]), 2)
        saved = kaizen.save_digest(dig, out_dir=self.tmp / "digests")
        self.assertTrue(Path(saved["json"]).is_file())
        self.assertIn("ADW Kaizen Diagnostic Digest", Path(saved["md"]).read_text())

if __name__ == "__main__":
    unittest.main()
