import io
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from conversation import Conversation
from language import DeepSeek, DemoInterpreter, Intent, ModelError
from support import Business


class ConversationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "test.db"
        self.chat = Conversation(Business(self.db), "U001")
        self.demo = DemoInterpreter()

    def say(self, text):
        return self.chat.respond(text, self.demo)

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT id, transaction_id, status FROM tickets WHERE id!='C2001'").fetchall()

    def pending(self):
        self.say("昨天转了500元，对方没收到")
        return self.say("帮我核查刚才那笔")["summary"]["token"]

    def test_main_dialogue(self):
        answer = self.say("昨天转了500元，对方说没收到")
        self.assertEqual(answer["transaction"]["id"], "T1001")
        self.assertIn("可申请核查", answer["next_step"])
        self.assertEqual(self.say("刚才那笔能不能核查")["kind"], "eligible")
        self.assertIsNone(self.chat.session.pending)
        self.say("帮我提交")
        self.say("先别提交，我再想想")
        self.assertEqual(self.say("确认提交")["kind"], "stale")
        self.assertEqual(self.rows(), [])
        self.say("还是申请核查吧")
        ticket = self.say("我确认提交。")["ticket"]
        self.assertEqual(self.say("刚才那笔的申请到哪了？")["ticket"], ticket)
        self.assertEqual(self.say("确认提交")["ticket"], ticket)
        self.assertEqual(self.rows(), [(ticket["id"], "T1001", "待审核")])

    def test_switch_cancels_and_drops_report(self):
        token = self.pending()
        self.assertEqual(self.say("我问的是另一笔800元的")["transaction"]["id"], "T1002")
        self.assertIsNone(self.chat.session.report)
        self.assertEqual(self.chat.confirm(token)["kind"], "stale")
        self.assertEqual(self.say("确认提交")["kind"], "stale")
        self.assertEqual(self.rows(), [])

    def test_switch_without_details_then_refine(self):
        token = self.pending()
        self.assertEqual(self.say("换成另一笔")["kind"], "need_details")
        self.assertEqual(self.chat.confirm(token)["kind"], "stale")
        self.assertEqual(self.say("昨天那笔")["transaction"]["id"], "T1002")

    def test_remembers_candidate_scope_and_compound_request(self):
        answer = self.say("昨天那笔对方没收到，帮我申请核查")
        self.assertEqual([t["id"] for t in answer["candidates"]], ["T1001", "T1002"])
        self.assertEqual(self.say("是500元那笔")["summary"]["transaction_id"], "T1001")
        self.assertEqual(self.rows(), [])
        self.say("换成另一笔，2026-11-28的320元")
        self.assertEqual(self.say("第二笔")["transaction"]["id"], "T1004")
        self.assertIsNone(self.chat.session.report)

    def test_corrected_receipt_and_direct_ticket_followup(self):
        token = self.pending()
        self.say("对方已经收到了")
        self.assertEqual(self.chat.confirm(token)["kind"], "stale")
        self.assertEqual(self.say("C2001 进度呢")["ticket"]["status"], "处理中")
        self.assertEqual(self.say("刚才那笔交易呢")["transaction"]["id"], "T1003")
        other = Conversation(Business(self.db), "U002")
        self.assertEqual(other.respond("C2001 的进度", self.demo)["kind"], "no_ticket")
        self.assertEqual(other._context()["current_transaction"], None)

    def test_model_cannot_authorize_or_supply_facts(self):
        self.pending()
        model = Mock()
        model.interpret.return_value = Intent("confirm")
        self.assertEqual(self.chat.respond("如果明天还没到，再确认吧", model)["kind"], "clarify")
        self.assertEqual(self.rows(), [])
        self.assertNotIn("token", json.dumps(self.chat._history()))
        model.interpret.side_effect = ModelError("暂时无法连接 DeepSeek。")
        self.assertEqual(self.chat.respond("换成另一笔", model)["kind"], "interpretation_failed")
        self.assertEqual(self.say("确认提交")["kind"], "stale")
        self.assertEqual(self.rows(), [])

    def test_deepseek_request_carries_history_and_live_context(self):
        requests = []
        def respond(request, timeout):
            requests.append(json.loads(request.data))
            plan = ({"action": "lookup", "day": "昨天", "amount": "500", "receipt": "missing"}
                    if len(requests) == 1 else {"action": "apply"})
            return io.BytesIO(json.dumps({"choices": [{"finish_reason": "stop",
                              "message": {"content": json.dumps(plan)}}]}).encode())
        model = DeepSeek("dummy-test-key")
        with patch("language.urlopen", side_effect=respond):
            self.chat.respond("我昨天划了五百，对方说没见着", model)
            answer = self.chat.respond("就刚才那笔，替我申请吧", model)
        self.assertEqual(answer["summary"]["transaction_id"], "T1001")
        messages = requests[1]["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
        self.assertIn("T1001", messages[2]["content"])
        self.assertEqual(json.loads(messages[-1]["content"])["应用上下文"]["current_transaction"], "T1001")
        self.assertEqual(requests[1]["response_format"], {"type": "json_object"})
        self.assertEqual(self.rows(), [])

    def test_invalid_model_response_does_not_execute(self):
        for content in ("", '{"action":"create_ticket"}', '{"action":"progress","status":"已完成"}'):
            with self.subTest(content=content):
                self.pending()
                payload = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
                with patch("language.urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                    reply = self.chat.respond("这笔怎么办", DeepSeek("dummy"))
                self.assertEqual(reply["kind"], "interpretation_failed")
                self.assertIsNone(self.chat.session.pending)
        self.assertEqual(self.rows(), [])

    def test_literal_transaction_wins_over_wrong_model_id(self):
        model = Mock()
        model.interpret.return_value = Intent(transaction_id="T1002")
        answer = self.chat.respond("请查 T1001", model)
        self.assertEqual(answer["transaction"]["id"], "T1001")
        self.assertEqual(self.chat.respond("刚才那笔", model)["transaction"]["id"], "T1001")

    def test_refund_question_stays_read_only_even_if_model_proposes_apply(self):
        self.assertEqual(self.say("能退吗？")["kind"], "need_details")
        self.say("昨天500元那笔，对方说没收到。")
        model = Mock()
        model.interpret.return_value = Intent(action="apply")
        answer = self.chat.respond("能退吗？", model)
        self.assertEqual(answer["kind"], "refund_rules")
        self.assertIn("退款需由人工", answer["message"])
        self.assertIsNone(self.chat.session.pending)
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
