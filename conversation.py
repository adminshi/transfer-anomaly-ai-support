"""多轮会话的服务端状态和网页事件入口。"""
import re
from dataclasses import replace

from cli import display
from language import AMOUNT_ONLY, CONDITIONAL, CONFIRM, REFUND_QUESTION, SWITCH, Intent, ModelError, explicit_scope, stop_action
from support import Session, result


class Conversation:
    def __init__(self, business, user_id):
        self.session = Session(business, user_id)
        self.turns = []
        self.scope = "uncertain"
        self.awaiting_action = None
        self.awaiting_receipt = None
        self.exclude_id = None

    def _clear_followup(self):
        self.awaiting_action = self.awaiting_receipt = self.exclude_id = None

    def _record(self, text, answer):
        self.turns.append((text, answer))
        return answer

    def _context(self):
        s = self.session
        return {"demo_date": s.business.demo_date, "scope": self.scope, "current_transaction": s.tx_id,
                "lookup": s.lookup, "candidates": s.candidates, "reported": s.report,
                "pending_transaction": s.pending["transaction_id"] if s.pending else None,
                "awaiting_action": self.awaiting_action, "awaiting_receipt": self.awaiting_receipt}

    def _history(self):
        messages = []
        for text, answer in self.turns[-8:]:
            messages.append({"role": "user", "content": text})
            messages.append({"role": "assistant", "content": display(answer)})
        return messages

    def open_transaction(self, tx_id):
        self._clear_followup()
        self.scope = "transfer"
        return self._record("询问交易 " + tx_id, self.session.find(transaction_id=tx_id))

    def choose(self, tx_id):
        s = self.session
        if s.tx_id or tx_id not in s.candidates:
            return self._record("选择 " + tx_id, result("stale", "候选交易已更新，请重新选择。"))
        answer = self._execute(Intent(choice=s.candidates.index(tx_id) + 1), "选择 " + tx_id)
        return self._record("选择 " + tx_id, answer)

    def confirm(self, token, text="确认提交"):
        return self._record(text, self.session.confirm(token))

    def cancel(self, text="先别提交"):
        self._clear_followup()
        return self._record(text, self.session.cancel())

    def _pause(self):
        self._clear_followup()
        self.session.cancel()
        return result("paused", "已暂停并撤下确认摘要，未提交工单。你想只了解处理流程，还是稍后重新发起申请？")

    def _resolve_scope(self, local, model):
        if "out_of_scope" in (local, model):
            self.scope = "out_of_scope"
            self._clear_followup()
            self.session.clear_selection()
        elif local == "transfer" or (self.scope == "uncertain" and model == "transfer"):
            self.scope = "transfer"

    def respond(self, text, interpreter):
        text = text.strip()
        s = self.session
        if CONFIRM.fullmatch(text):
            return self.confirm(s.pending["token"] if s.pending else s.last_token, text)
        stop = stop_action(text)
        if stop == "cancel":
            return self.cancel(text)
        if stop == "pause" and (s.pending or self.awaiting_action == "apply"):
            return self._record(text, self._pause())
        switching = bool(SWITCH.search(text))
        scope = explicit_scope(text, self.scope)
        if scope == "out_of_scope":
            self._resolve_scope(scope, "uncertain")
            return self._record(text, self._outside_scope())
        if self.scope == "out_of_scope" and AMOUNT_ONLY.fullmatch(text):
            return self._record(text, self._outside_scope())
        try:
            plan = interpreter.interpret(text, self._context(), self._history())
            # 明确输入的单一编号优先于模型提取值，避免把编号的一位数字看错。
            ids = re.findall(r"(?<![A-Za-z0-9])T\d+(?![A-Za-z0-9])", text, re.I)
            if len(ids) == 1:
                plan = replace(plan, transaction_id=ids[0].upper(), choice=None)
            elif plan.transaction_id and plan.transaction_id not in text.upper():
                plan = replace(plan, transaction_id=None)
            if plan.action in ("apply", "confirm", "cancel") and CONDITIONAL.search(text):
                plan = replace(plan, action="clarify")
            elif plan.action in ("apply", "confirm", "rules", "lookup") and REFUND_QUESTION.search(text):
                plan = replace(plan, action="refund")
            elif plan.action == "apply" and re.search(r"能不能|能否|可以.*[吗么]|能.*[吗么]", text):
                plan = replace(plan, action="rules")
            model_scope = "uncertain" if AMOUNT_ONLY.fullmatch(text) else plan.scope
            self._resolve_scope(scope, model_scope)
            answer = self._execute(plan, text, switching=switching)
        except (ModelError, ValueError) as exc:
            # 无法判定新输入是否改口时，让旧摘要失效。
            self._clear_followup()
            if switching:
                s.clear_selection()
            else:
                s.cancel()
            message = str(exc) if isinstance(exc, ModelError) else "未能识别交易条件，请补充日期或金额。"
            answer = result("interpretation_failed", message + " 本轮没有提交申请。")
        return self._record(text, answer)

    @staticmethod
    def _outside_scope():
        return result("out_of_scope", "这项业务超出转账核查范围。如果要查转账，请说明是哪一笔转账。")

    def _execute(self, plan, text, switching=False):
        s = self.session
        if switching or plan.switch:
            old_id = s.tx_id
            self._clear_followup()
            self.exclude_id = old_id
            s.clear_selection()
        if plan.action == "cancel":
            self._clear_followup()
            return s.cancel()
        if plan.action == "pause":
            return self._pause()
        if self.scope == "out_of_scope":
            return self._outside_scope()
        if plan.action == "progress" and plan.ticket_id:
            answer = s.progress(plan.ticket_id)
            if "ticket" in answer and answer["ticket"]["transaction_id"] != s.tx_id:
                self._clear_followup()
                s.find(transaction_id=answer["ticket"]["transaction_id"])
            return answer
        if plan.action == "handoff":
            self._clear_followup()
            if not (plan.transaction_id or plan.day or plan.amount_cents):
                return s.handoff(description=text)
        if plan.action == "confirm":
            if s.pending or self.awaiting_action == "apply":
                return self._pause()
            return result("clarify", "如要办理，请核对当前摘要，点击确认按钮或单独回复“确认提交”。")
        if plan.action == "help":
            return result("help", "可以告诉我转账日期和金额，或提供交易编号。我可以查交易、解释核查条件和查询工单。")
        if plan.action == "clarify":
            if s.pending or self.awaiting_action == "apply":
                if CONDITIONAL.search(text):
                    return {**self._pause(), "kind": "clarify"}
                return self._pause()
            return result("clarify", "你想查交易状态、申请核查，还是查询已有申请的进度？")
        if self.scope == "uncertain":
            if plan.action == "handoff":
                return s.handoff(description=text)
            question = "请问你要查的是一笔转账，还是信用卡还款等其他业务？"
            if plan.action == "refund":
                question = s.business.rules["explain"]["refund"] + question
            return result("need_details", question)

        action = self.awaiting_action if plan.action == "lookup" and self.awaiting_action else plan.action
        receipt = plan.receipt or self.awaiting_receipt
        filters = {name: value for name, value in (("transaction_id", plan.transaction_id),
                   ("date", plan.day), ("amount_cents", plan.amount_cents)) if value is not None}
        previous_id, previous_report = s.tx_id, s.report
        located = None
        if plan.choice is not None:
            if s.tx_id or not 1 <= plan.choice <= len(s.candidates):
                return result("invalid_selection", "请从当前显示的候选交易中选择。")
            located = s.select(s.candidates[plan.choice - 1])
        elif filters:
            if not s.tx_id and not plan.transaction_id:
                filters = {**{k: v for k, v in s.lookup.items() if k != "transaction_id"}, **filters}
            located = s.find(**filters, exclude_id=self.exclude_id)
        elif not s.tx_id:
            if len(s.candidates) > 1:
                located = result("select", "你指的是哪一笔？", candidates=[
                    s.business.transactions[k] for k in s.candidates])
            else:
                question = "这笔转账是哪天的，或金额是多少？"
                if action == "refund":
                    question = s.business.rules["explain"]["refund"] + question
                located = result("need_details", question)

        if located and located["kind"] != "selected":
            if located["kind"] == "handoff":
                self._clear_followup()
                located["handoff"]["request"] = text
            else:
                self.awaiting_action, self.awaiting_receipt = action, receipt
            return located
        self._clear_followup()
        if previous_id and s.tx_id == previous_id and previous_report and not receipt:
            s.report = previous_report
        if receipt == "missing":
            s.report_nonreceipt()
        elif receipt == "received":
            s.report_received()
        if action == "handoff":
            return s.handoff(description=text)
        if action == "apply":
            answer = s.prepare()
            if answer["kind"] == "needs_report":
                self.awaiting_action = "apply"
        elif action == "progress":
            answer = s.progress()
        elif action == "rules":
            answer = s.explain()
        elif action == "refund":
            eligibility = s.explain()
            if eligibility["kind"] == "handoff":
                return eligibility
            answer = result("refund_rules", s.business.rules["explain"]["refund"] + eligibility["message"])
        else:
            return s.current()

        if located and "transaction" in located:
            answer = {**answer, "transaction": located["transaction"], "evidence": located["evidence"],
                      "next_step": s.explain()["message"]}
        return answer
