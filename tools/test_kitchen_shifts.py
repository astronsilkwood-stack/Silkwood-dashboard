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
            try:
                c.execute("DELETE FROM portal_meta WHERE k=?", ("sales",))
                c.execute("DELETE FROM portal_sales_today")
                c.execute("DELETE FROM portal_blobs WHERE dataset=?", ("product-search",))
            except Exception:
                pass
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

    def test_mid_dim_sim_label_is_neutral(self):
        code, spec = kitchen_shifts.get_checklist(DAY, "mid")
        self.assertEqual(code, 200)
        task = next(t for s in spec["sections"] for t in s["tasks"] if t["id"] == "dim_sims")
        self.assertEqual(task["label"], "Small dim sims — check the hot box")
        self.assertNotIn("look low", task["label"].lower())
        self.assertNotIn("look low", task["detail"].lower())

    def test_mid_look_low_only_when_sold_well_below_usual(self):
        c = server.db()
        try:
            c.execute(
                "INSERT OR REPLACE INTO portal_sales_today(date, as_of, receipts, total_inc, shop_inc, fuel_inc, by_hour, top_items, tenders, received_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (DAY, "2026-12-24T14:00:00+10:00", 10, 100, 80, 20, "[]",
                 json.dumps([{"description": "Small dim sim", "qty": 3}]), "[]", "2026-12-24 14:00:00"),
            )
            c.commit()
        finally:
            c.close()
        code, spec = kitchen_shifts.get_checklist(DAY, "mid")
        self.assertEqual(code, 200)
        task = next(t for s in spec["sections"] for t in s["tasks"] if t["id"] == "dim_sims")
        self.assertEqual(task["label"], "Small dim sims — check the hot box")
        self.assertIn("Look low", task["detail"])
        c = server.db()
        try:
            c.execute(
                "UPDATE portal_sales_today SET top_items=? WHERE date=?",
                (json.dumps([{"description": "Small dim sim", "qty": 30}]), DAY),
            )
            c.commit()
        finally:
            c.close()
        code, spec = kitchen_shifts.get_checklist(DAY, "mid")
        task = next(t for s in spec["sections"] for t in s["tasks"] if t["id"] == "dim_sims")
        self.assertNotIn("Look low", task["detail"])
        self.assertIn("Sold so far today: 30", task["detail"])

    def test_monday_uses_last_four_kitchen_sales_when_present(self):
        sales = json.loads((ROOT / "tools" / "fixtures" / "sales.json").read_text())
        c = server.db()
        try:
            c.execute("INSERT OR REPLACE INTO portal_meta(k,v) VALUES(?,?)", ("sales", json.dumps({"kitchen": sales["kitchen"]})))
            c.commit()
            basis = kitchen_shifts.prep_basis_for(c, "2026-12-21")  # Monday
        finally:
            c.close()
        self.assertEqual(basis["source"]["kind"], "dashboard_daily_plus_sample_windows")
        self.assertEqual(len(basis["source"]["live_days"]), 4)
        self.assertTrue(all(kitchen_shifts.date.fromisoformat(d).weekday() == 0 for d in basis["source"]["live_days"]))
        self.assertFalse(basis["source"]["fallback_weekday"])

    def test_monday_falls_back_without_four_kitchen_days(self):
        c = server.db()
        try:
            c.execute("DELETE FROM portal_meta WHERE k=?", ("sales",))
            c.commit()
            basis = kitchen_shifts.prep_basis_for(c, "2026-12-21")
        finally:
            c.close()
        self.assertEqual(basis["source"]["kind"], "sample_weekday_averages")
        self.assertTrue(basis["source"]["fallback_weekday"])
        self.assertIn("Monday", basis["source"]["note"])
        self.assertIn("Thursday", basis["source"]["note"])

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
