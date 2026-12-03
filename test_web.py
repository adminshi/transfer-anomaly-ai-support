import io
import json
import os
import sqlite3
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


@unittest.skipUnless(find_spec("streamlit"), "网页验收需要安装 requirements.txt")
class WebTests(unittest.TestCase):
    def setUp(self):
        from streamlit.testing.v1 import AppTest
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "web.sqlite3"
        env = patch.dict(os.environ, {"TRANSFER_SUPPORT_DB": str(self.path), "DEEPSEEK_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)
        self.app = AppTest.from_file(str(Path(__file__).with_name("app.py")), default_timeout=20).run()
        self.assertFalse(self.app.exception)

    def send(self, message):
        self.app.chat_input[0].set_value(message).run()
        self.assertFalse(self.app.exception)
        return self.app.session_state["chat"].turns[-1][1]

    def click(self, label):
        next(b for b in self.app.button if b.label == label).click().run()
        self.assertFalse(self.app.exception)

    def count(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT COUNT(*) FROM tickets WHERE transaction_id='T1001'").fetchone()[0]

    def test_web_multi_turn_with_actual_database(self):
        self.assertEqual(self.send("昨天那笔，对方没收到")["kind"], "select")
        self.click("选择 T1001")
        self.assertEqual(self.send("那现在能怎么办？")["kind"], "eligible")
        self.send("帮我核查刚才那笔")
        self.assertEqual(self.count(), 0)
        self.click("先别提交")
        self.assertEqual(self.send("确认提交")["kind"], "stale")
        self.send("还是申请核查吧")
        self.assertEqual(self.send("换成另一笔800元的")["transaction"]["id"], "T1002")
        self.assertNotIn("确认提交", [b.label for b in self.app.button])
        self.send("确认")
        self.assertEqual(self.count(), 0)
        self.send("查昨天500元那笔，对方还没收到")
        self.send("帮我提交")
        self.click("确认提交")
        actual = self.app.session_state["chat"].turns[-1][1]["ticket"]
        self.assertEqual(self.send("刚才那笔申请到哪了")["ticket"], actual)
        self.assertEqual(self.send("确认提交")["ticket"], actual)
        self.assertEqual(self.count(), 1)
        self.assertIn(actual["id"], [c.value for c in self.app.code])
        self.app.selectbox[0].select("U002").run()
        self.assertFalse(self.app.exception)
        self.assertEqual(len(self.app.chat_message), 0)
        self.assertEqual(self.send(actual["id"] + " 进度呢")["kind"], "no_ticket")

    def test_transaction_entry_and_missing_key(self):
        self.click("询问这笔交易")
        self.assertEqual(self.app.session_state["chat"].session.tx_id, "T1001")
        self.app.radio[0].set_value("DeepSeek").run()
        self.assertTrue(self.app.chat_input[0].disabled)
        self.assertTrue(any(w.label == "DeepSeek API Key" for w in self.app.text_input))
        self.assertEqual(self.count(), 0)

    def test_stop_and_uncertainty_remove_confirmation_without_touching_tickets(self):
        def rows():
            with closing(sqlite3.connect(self.path)) as db:
                return db.execute("SELECT * FROM tickets ORDER BY id").fetchall()

        initial = rows()
        self.send("昨天转了500元，对方没收到")
        for phrase, kind in (("我不想申请核查了", "cancelled"),
                             ("先不办了，我再问下家里人", "cancelled"),
                             ("我再问下家里人", "paused")):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.send("帮我申请核查")["kind"], "pending")
                self.assertIn("确认提交", [b.label for b in self.app.button])
                self.assertEqual(rows(), initial)
                answer = self.send(phrase)
                self.assertEqual(answer["kind"], kind)
                if kind == "paused":
                    self.assertIn("？", answer["message"])
                self.assertNotIn("确认提交", [b.label for b in self.app.button])
                self.assertIsNone(self.app.session_state["chat"].session.pending)
                self.assertEqual(self.send("确认提交")["kind"], "stale")
                self.assertEqual(rows(), initial)

    def test_scope_blocks_amount_search_until_transfer_is_explicit(self):
        answer = self.send("500 元")
        self.assertEqual(answer["kind"], "need_details")
        self.send("昨天转了500元，对方没收到，帮我申请核查")
        self.assertIn("确认提交", [b.label for b in self.app.button])
        for phrase in ("我说的是还信用卡，500 元那笔", "500 元", "那笔还没到账"):
            self.assertEqual(self.send(phrase)["kind"], "out_of_scope")
            chat = self.app.session_state["chat"]
            self.assertIsNone(chat.session.tx_id)
            self.assertEqual(chat.session.lookup, {})
            self.assertNotIn("确认提交", [b.label for b in self.app.button])
        self.assertEqual(self.send("确认提交")["kind"], "stale")
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.send("现在查昨天那笔500元转账")["transaction"]["id"], "T1001")

    def test_deepseek_mode_through_web_with_simulated_api(self):
        self.app.radio[0].set_value("DeepSeek").run()
        self.app.text_input[0].set_value("dummy-for-local-test").run()
        plans = iter([{"action": "lookup", "day": "昨天", "amount": "500", "receipt": "missing"},
                      {"action": "apply"}, {"action": "progress"}])

        def completion(request, timeout):
            self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
            payload = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(next(plans))}}]}
            return io.BytesIO(json.dumps(payload).encode())

        with patch("language.urlopen", side_effect=completion) as api:
            self.assertEqual(self.send("昨天付了五百，对面说没入账")["transaction"]["id"], "T1001")
            self.assertEqual(self.send("替我核查刚聊的这笔")["kind"], "pending")
            self.assertEqual(self.count(), 0)
            self.click("确认提交")
            ticket = self.app.session_state["chat"].turns[-1][1]["ticket"]
            self.assertEqual(self.send("之前那个申请现在怎样了")["ticket"], ticket)
            self.assertEqual(api.call_count, 3)
        self.assertEqual(self.count(), 1)
