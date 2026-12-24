"""Kitchen Opening / Mid / Closing tiles, prompts, and checklist saves."""
import json, os, sys, tempfile, unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["DATABASE_URL"] = ""
os.environ["DATABASE_URL_UNPOOLED"] = ""
os.environ["STAFF_PIN"] = ""
os.environ["SILKWOOD_DB"] = str(Path(tempfile.mkdtemp()) / "silkwood.db")
sys.path.insert(0, str(ROOT))
import server
import kitchen_shifts

TZ = server.TZ
DAY = "2026-12-24"  # Thursday


def at(h, m):
    return datetime(2026, 12, 24, h, m, tzinfo=TZ)


class KitchenShiftTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.init()

    def setUp(self):
        c = server.db()
        try:
            kitchen_shifts.ensure_schema(c)
            c.execute("DELETE FROM kitchen_shift_checks")
            c.commit()
        finally:
            c.close()

    def board(self, when):
        c = server.db()
        try:
            return kitchen_shifts.day_board(c, DAY, when, DAY)
        finally:
            c.close()

    def statuses(self, board):
        return {t["shift"]: t["status"] for t in board["tiles"]}

    def test_morning_opening_due_mid_and_closing_upcoming(self):
        b = self.board(at(5, 2))
        self.assertEqual(self.statuses(b), {"opening": "due", "mid": "upcoming", "closing": "upcoming"})
        self.assertEqual(b["done"], 0)
        self.assertEqual(b["prompt"]["shift"], "opening")

    def test_before_opening_all_upcoming(self):
        b = self.board(at(4, 50))
        self.assertEqual(self.statuses(b), {"opening": "upcoming", "mid": "upcoming", "closing": "upcoming"})
        self.assertIsNone(b["prompt"])

    def test_afternoon_mid_due_opening_overdue_if_missed(self):
        b = self.board(at(14, 1))
        self.assertEqual(self.statuses(b), {"opening": "overdue", "mid": "due", "closing": "upcoming"})
        self.assertEqual(b["prompt"]["shift"], "opening")

    def test_afternoon_after_opening_submitted(self):
        code, res = kitchen_shifts.submit_checklist(self.payload("opening"))
        self.assertEqual(code, 200, res)
        b = self.board(at(14, 1))
        self.assertEqual(self.statuses(b), {"opening": "done", "mid": "due", "closing": "upcoming"})
        self.assertEqual(b["done"], 1)
        self.assertEqual(b["prompt"]["shift"], "mid")

    def test_evening_closing_due(self):
        kitchen_shifts.submit_checklist(self.payload("opening"))
        kitchen_shifts.submit_checklist(self.payload("mid"))
        b = self.board(at(17, 31))
        self.assertEqual(self.statuses(b), {"opening": "done", "mid": "done", "closing": "due"})
        self.assertEqual(b["done"], 2)
        self.assertEqual(b["prompt"]["shift"], "closing")

    def test_prompt_stops_after_submit(self):
        kitchen_shifts.submit_checklist(self.payload("opening"))
        b = self.board(at(5, 2))
        self.assertEqual(self.statuses(b)["opening"], "done")
        self.assertIsNone(b["prompt"])

    def test_submit_saves_staff_and_time(self):
        code, res = kitchen_shifts.submit_checklist(self.payload("opening", staff="Ash"))
        self.assertEqual(code, 200, res)
        self.assertEqual(res["staff"], "Ash")
        self.assertTrue(res["at"])
        c = server.db()
        try:
            row = c.execute("SELECT staff, at, payload FROM kitchen_shift_checks WHERE date=? AND shift=?", (DAY, "opening")).fetchone()
        finally:
            c.close()
        self.assertEqual(row["staff"], "Ash")
        payload = json.loads(row["payload"])
        self.assertEqual(payload["tasks"]["bacon"], "done")
        self.assertEqual(len(payload["tasks"]), 13)

    def test_checklist_task_counts_and_gap_note(self):
        for shift, n in (("opening", 13), ("mid", 11), ("closing", 16)):
            code, spec = kitchen_shifts.get_checklist(DAY, shift)
            self.assertEqual(code, 200, spec)
            self.assertEqual(len(spec["taskIds"]), n)
            blob = json.dumps(spec)
            self.assertIn("gap", blob.lower())
            self.assertNotIn("SAMPLE ONLY", blob)
            self.assertNotIn("Christmas", blob)
            self.assertNotIn("sold by 2 PM today", blob)
            self.assertNotIn("United", blob)

    def test_thursday_opening_uses_sample_day_averages(self):
        code, spec = kitchen_shifts.get_checklist(DAY, "opening")
        self.assertEqual(code, 200)
        bacon = next(t for s in spec["sections"] for t in s["tasks"] if t["id"] == "bacon")
        self.assertIn("34", bacon["detail"])
        self.assertEqual(spec["source"]["kind"], "sample_weekday_averages")

    def payload(self, shift, staff="Ash"):
        ids = kitchen_shifts.TASK_IDS[shift]
        return {
            "checklistDate": DAY,
            "shift": shift,
            "staffName": staff,
            "staffPin": "",
            "tasks": {k: "done" for k in ids},
            "taskComments": {},
            "dayComments": "TEST shift note",
        }


if __name__ == "__main__":
    unittest.main()
