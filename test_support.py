import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from cli import dispatch
from support import Business, Session


class BusinessTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tickets.db"
        self.store = Business(self.path)
        self.session = Session(self.store, "U001")

    def rows(self, tx="T1001"):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT id, status FROM tickets WHERE transaction_id=?", (tx,)
            ).fetchall()

    def prepare(self, session=None):
        session = session or self.session
        session.find(transaction_id="T1001")
        session.report_nonreceipt()
        return session.prepare()["summary"]["token"]

    def test_lookup_create_and_read_after_restart(self):
        s = self.session
        tx = dispatch(s, "查 昨天 500")["transaction"]
        self.assertEqual((tx["id"], tx["status"], tx["debited"]), ("T1001", "处理中", True))
        self.assertEqual(s.report_nonreceipt()["kind"], "eligible")
        summary = s.prepare()["summary"]
        self.assertEqual((summary["transaction_id"], summary["amount_cents"], summary["reason"]),
                         ("T1001", 50000, "收款方反馈未收到"))
        created = s.confirm(summary["token"])
        self.assertEqual(created["kind"], "created")
        ticket = created["ticket"]
        self.assertEqual(self.rows(), [(ticket["id"], "待审核")])
        reopened = Session(Business(self.path), "U001")
        reopened.find(transaction_id="T1001")
        self.assertEqual(reopened.progress()["ticket"], ticket)
        self.assertEqual(reopened.progress(ticket["id"])["ticket"], ticket)

    def test_consult_prepare_and_ambiguous_confirmation_never_write(self):
        s = self.session
        s.find(transaction_id="T1001")
        self.assertEqual(s.prepare()["kind"], "needs_report")
        s.report_nonreceipt()
        self.assertEqual(s.explain()["kind"], "eligible")
        self.assertEqual(s.confirm(None)["kind"], "stale")
        s.prepare()
        self.assertEqual(dispatch(s, "如果明天没到再确认提交")["kind"], "clarify")
        self.assertEqual(s.confirm("wrong-token")["kind"], "stale")
        self.assertEqual(s.progress()["kind"], "no_ticket")
        self.assertEqual(self.rows(), [])

    def test_cancel_and_reapply_requires_fresh_summary(self):
        s = self.session
        old = self.prepare()
        s.cancel()
        self.assertEqual(s.confirm(old)["kind"], "stale")
        fresh = s.prepare()["summary"]["token"]
        self.assertNotEqual(fresh, old)
        self.assertEqual(s.confirm(old)["kind"], "stale")
        self.assertEqual(self.rows(), [])
        self.assertEqual(s.confirm(fresh)["kind"], "created")

    def test_change_to_800_invalidates_previous_confirmation(self):
        s = self.session
        old = self.prepare()
        self.assertEqual(dispatch(s, "查 昨天 800")["transaction"]["id"], "T1002")
        self.assertEqual(s.confirm(old)["kind"], "stale")
        self.assertEqual(dispatch(s, "确认")["kind"], "stale")
        self.assertEqual(s.report_nonreceipt()["kind"], "ineligible")
        self.assertEqual(s.prepare()["kind"], "ineligible")
        self.assertEqual((self.rows(), self.rows("T1002")), ([], []))

    def test_repeated_confirm_and_new_session_return_existing_ticket(self):
        s = self.session
        token = self.prepare()
        ticket = s.confirm(token)["ticket"]
        self.assertEqual(s.confirm(token)["ticket"], ticket)
        self.assertEqual(s.prepare()["ticket"], ticket)
        another = Session(Business(self.path), "U001")
        another.find(transaction_id="T1001")
        again = another.prepare()
        self.assertEqual((again["kind"], again["ticket"]), ("existing", ticket))
        self.assertEqual(self.rows(), [(ticket["id"], "待审核")])

    def test_correcting_nonreceipt_invalidates_summary(self):
        token = self.prepare()
        self.assertEqual(dispatch(self.session, "反馈已到账")["kind"], "ineligible")
        self.assertEqual(self.session.confirm(token)["kind"], "stale")
        self.assertEqual(self.session.prepare()["kind"], "ineligible")
        self.assertEqual(self.rows(), [])

    def test_concurrent_sessions_create_one_ticket(self):
        barrier = Barrier(2)
        def submit():
            session = Session(self.store, "U001")
            token = self.prepare(session)
            barrier.wait(timeout=10)
            return session.confirm(token)
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = [job.result() for job in [workers.submit(submit), workers.submit(submit)]]
        self.assertEqual({first["kind"], second["kind"]}, {"created", "existing"})
        self.assertEqual(first["ticket"], second["ticket"])
        self.assertEqual(len(self.rows()), 1)

    def test_identity_switch_and_foreign_ids(self):
        s = self.session
        token = self.prepare()
        s.switch_user("U002")
        self.assertEqual(s.confirm(token)["kind"], "stale")
        self.assertEqual(s.progress("C2001")["kind"], "no_ticket")
        self.assertEqual(s.find(transaction_id="T1001")["kind"], "not_found")
        self.assertEqual(dispatch(s, "查 昨天 500")["transaction"]["id"], "T2001")
        self.assertEqual(s.report_nonreceipt()["kind"], "eligible")
        self.assertEqual(self.rows(), [])

    def test_ambiguous_selection_no_match_and_handoff(self):
        s = self.session
        token = self.prepare()
        found = dispatch(s, "查 2026-11-28 320")
        self.assertEqual([tx["id"] for tx in found["candidates"]], ["T1003", "T1004"])
        self.assertEqual(s.prepare()["kind"], "need_transaction")
        self.assertEqual(s.confirm(token)["kind"], "stale")
        self.assertEqual(s.select("T2001")["kind"], "invalid_selection")
        self.assertEqual(s.select("T1004")["transaction"]["id"], "T1004")
        self.assertEqual(s.find(transaction_id="T9999")["kind"], "not_found")
        summary = dispatch(s, "人工 昨天转了两笔，无法定位")["handoff"]
        self.assertEqual(summary["request"], "昨天转了两笔，无法定位")
        self.assertEqual(summary["search"], {"transaction_id": "T9999"})
        self.assertIsNone(summary["transaction"])
        self.assertEqual(self.rows(), [])

    def test_conflicting_debit_evidence_goes_to_handoff(self):
        s = self.session
        self.assertEqual(s.find(transaction_id="T1005")["kind"], "handoff")
        s.report_nonreceipt()
        reply = s.prepare()
        self.assertEqual(reply["kind"], "handoff")
        h = reply["handoff"]
        self.assertFalse(h["transaction"]["debited"])
        self.assertEqual(h["evidence"]["ledger_cents"], 6000)
        self.assertTrue(h["todo"])
        self.assertEqual(self.rows("T1005"), [])

    def test_revalidate_transaction_at_confirmation(self):
        token = self.prepare()
        self.store.transactions["T1001"]["status"] = "失败"
        self.assertEqual(self.session.confirm(token)["kind"], "handoff")
        self.assertEqual(self.rows(), [])

    def test_seeded_ticket_uses_live_status(self):
        s = self.session
        s.find(transaction_id="T1003")
        self.assertEqual(s.prepare()["ticket"]["id"], "C2001")
        self.assertEqual(s.progress()["ticket"]["status"], "处理中")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tickets SET status='已完成' WHERE id='C2001'")
        self.assertEqual(s.progress("C2001")["ticket"]["status"], "已完成")
        self.assertEqual(self.rows("T1003"), [("C2001", "已完成")])

    def test_failed_insert_is_reported_and_can_be_retried(self):
        token = self.prepare()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_ticket BEFORE INSERT ON tickets
                          BEGIN SELECT RAISE(ABORT, 'write rejected'); END""")
        self.assertEqual(self.session.confirm(token)["kind"], "write_failed")
        self.assertEqual(self.rows(), [])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TRIGGER reject_ticket")
        self.assertEqual(self.session.confirm(token)["kind"], "created")
        self.assertEqual(len(self.rows()), 1)

    def test_lost_ack_is_resolved_by_readback(self):
        token = self.prepare()
        save = self.store._save_confirmed
        def save_then_disconnect(*args):
            save(*args)
            raise sqlite3.OperationalError("lost acknowledgement")
        with patch.object(self.store, "_save_confirmed", side_effect=save_then_disconnect):
            actual = self.session.confirm(token)
        self.assertEqual(actual["kind"], "existing")
        self.assertEqual(self.rows(), [(actual["ticket"]["id"], "待审核")])

    def test_unverifiable_write_returns_unknown_until_available(self):
        token = self.prepare()
        with patch.object(self.store, "_save_confirmed", side_effect=sqlite3.OperationalError()), \
             patch.object(self.store, "ticket", side_effect=[None, sqlite3.OperationalError()]):
            self.assertEqual(self.session.confirm(token)["kind"], "unknown")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.session.confirm(token)["kind"], "created")


if __name__ == "__main__":
    unittest.main()
