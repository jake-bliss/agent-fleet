import importlib.machinery
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load_feeder():
    p = ROOT / "bin/adw-work-feeder"
    loader = importlib.machinery.SourceFileLoader("adw_work_feeder_mod", str(p))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestWorkFeeder(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "epics").mkdir()
        (self.tmp / "asks").mkdir()
        self.feeder = load_feeder()

    def _mk_epic(self, name, segments, lead_pane="worker-1/t10", mp=1):
        ed = self.tmp / "epics" / name
        ed.mkdir(parents=True)
        (ed / "graph.json").write_text(json.dumps({"max_parallel": mp, "segments": segments}))
        (ed / "lead.json").write_text(json.dumps({"pane": lead_pane}))

    def test_open_ask_does_not_suppress_independent_segments_or_non_blocking_asks(self):
        self._mk_epic("ep1", [
            {"id": "S1", "status": "pr-open", "pr": 101, "hold_merge": "d-aaa111"},
            {"id": "S2", "status": "pr-open", "pr": 102},
        ], lead_pane="worker-1/t10")
        self._mk_epic("ep2", [
            {"id": "S1", "status": "pr-open", "pr": 201, "hold_merge": "d-bbb222"},
        ], lead_pane="worker-1/t11")
        (self.tmp / "asks" / "d-aaa111.json").write_text(json.dumps({
            "id": "d-aaa111", "epic": "ep1", "status": "open", "class": "merge", "gated_reason": "class merge is gated",
        }))
        (self.tmp / "asks" / "d-bbb222.json").write_text(json.dumps({
            "id": "d-bbb222", "epic": "ep2", "status": "open", "class": "merge", "gated_reason": "class merge is gated",
        }))
        terms = [
            {"address": "worker-1/t10", "name": "ep1", "state": "live", "status": "done"},
            {"address": "worker-1/t11", "name": "ep2", "state": "live", "status": "done"},
        ]
        with mock.patch.object(self.feeder, "ADW", self.tmp):
            to_poke, _ = self.feeder.scan_epics(terms)
        self.assertEqual([e["epic"] for e in to_poke], ["ep1"])
        self.assertEqual(to_poke[0]["ready"], ["1-pr-open-check"])

    def test_dead_building_worker_flagged_to_parent_lead(self):
        self._mk_epic("ep-dead", [
            {"id": "S4", "status": "building", "note": "s4-eval worker-1/t113 running"},
        ], lead_pane="worker-1/t104", mp=1)
        terms = [{"address": "worker-1/t104", "name": "ep-dead", "state": "live", "status": "done"}]
        with mock.patch.object(self.feeder, "ADW", self.tmp):
            to_poke, _ = self.feeder.scan_epics(terms)
        self.assertEqual(len(to_poke), 1)
        self.assertEqual(to_poke[0]["dead_building"], ["S4(worker-1/t113)"])

    def test_scan_stuck_launches_detects_unsent_first_message(self):
        t_now = 1796700000.0
        terms = [
            {"address": "worker-1/t117", "agent": "claude-code", "name": "stuck-coder", "status": "idle", "turn": 0},
            {"address": "worker-1/t118", "agent": "claude-code", "name": "fresh-coder", "status": "idle", "turn": 0},
            {"address": "worker-1/t119", "agent": "claude-code", "name": "ok-coder", "status": "idle", "turn": 0},
        ]
        fake_info = {
            "worker-1/t117": {"created_ms": int((t_now - 600) * 1000), "first_message": {"sent": False, "reason": "blocked (permission)"}},
            "worker-1/t118": {"created_ms": int((t_now - 30) * 1000), "first_message": {"sent": False, "reason": "starting"}},
            "worker-1/t119": {"created_ms": int((t_now - 600) * 1000), "first_message": {"sent": True}},
        }
        stuck = self.feeder.scan_stuck_launches(terms, t_now, inspector=lambda a: fake_info[a])
        self.assertEqual([s["pane"] for s in stuck], ["worker-1/t117"])


if __name__ == "__main__":
    unittest.main()
