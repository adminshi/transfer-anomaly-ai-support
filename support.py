"""转账核查业务。金额以分存储，每个 Session 只代表一个模拟会话。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


DATA_DIR = Path(__file__).resolve().parent / "data"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def result(kind, message, **data):
    return {"kind": kind, "message": message, **data}


class Business:
    def __init__(self, db_path, data_dir=DATA_DIR):
        catalog = read_json(data_dir / "transactions.json")
        self.demo_date = catalog["demo_date"]
        self.users = catalog["users"]
        self.transactions = {tx["id"]: tx for tx in catalog["transactions"]}
        self.debits = read_json(data_dir / "debits.json")
        self.rules = read_json(data_dir / "rules.json")
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            initialized = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickets'"
            ).fetchone()
            if not initialized:
                db.execute("""
                    CREATE TABLE tickets (
                        id TEXT PRIMARY KEY NOT NULL,
                        user_id TEXT NOT NULL,
                        transaction_id TEXT NOT NULL UNIQUE,
                        reason TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                """)
                db.executemany("""
                    INSERT INTO tickets (id, user_id, transaction_id, reason, status, created_at)
                    VALUES (:id, :user_id, :transaction_id, :reason, :status, :created_at)
                """, read_json(data_dir / "tickets.json"))

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def evidence(self, tx):
        entries = [d for d in self.debits if d["transaction_id"] == tx["id"]]
        return {
            "ledger_entries": len(entries),
            "ledger_cents": sum(d["amount_cents"] for d in entries if d["user_id"] == tx["user_id"]),
            "consistent": (
                len(entries) == int(tx["debited"])
                and all(d["user_id"] == tx["user_id"] and d["amount_cents"] == tx["amount_cents"]
                        for d in entries)
            ),
        }

    def policy(self, tx, report):
        rules = self.rules
        failed = tx["status"] == rules["explain"]["failed_status"]
        evidence = self.evidence(tx)
        if not evidence["consistent"] or (failed and tx["debited"]):
            return "conflict", rules["handoff"]["message"]
        if failed:
            return "ineligible", rules["explain"]["failed_without_debit"]
        if tx["status"] not in rules["review"]["statuses"]:
            return "conflict", rules["handoff"]["message"]
        if not tx["debited"]:
            return "ineligible", rules["explain"]["no_debit"]
        if report == rules["explain"]["received_reason"]:
            return "ineligible", rules["explain"]["received"]
        if report != rules["review"]["reason"]:
            return "needs_report", rules["explain"]["needs_report"]
        return "eligible", rules["review"]["message"]

    def ticket(self, user_id, *, transaction_id=None, ticket_id=None):
        if ticket_id is not None:
            query = "SELECT * FROM tickets WHERE user_id=? AND id=?"
            key = ticket_id
        else:
            query = "SELECT * FROM tickets WHERE user_id=? AND transaction_id=?"
            key = transaction_id
        with closing(self.connect()) as db:
            row = db.execute(query, (user_id, key)).fetchone()
        return dict(row) if row else None

    def _save_confirmed(self, user_id, tx_id, reason):
        ticket_id = "C" + uuid4().hex
        with closing(self.connect()) as db, db:
            cursor = db.execute("""
                INSERT INTO tickets (id, user_id, transaction_id, reason, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(transaction_id) DO NOTHING
            """, (ticket_id, user_id, tx_id, reason, self.rules["review"]["initial_ticket_status"],
                  datetime.now(timezone.utc).isoformat(timespec="seconds")))
            created = cursor.rowcount == 1
            row = db.execute(
                "SELECT * FROM tickets WHERE user_id=? AND transaction_id=?", (user_id, tx_id)
            ).fetchone()
            if row is None:
                raise sqlite3.IntegrityError("工单归属异常")
        # 上下文已提交事务，才向调用方报告成功。
        return result("created" if created else "existing",
                      "已提交核查申请。" if created else "已有核查工单。", ticket=dict(row))


class Session:
    def __init__(self, business, user_id):
        self.business = business
        self.switch_user(user_id)

    def switch_user(self, user_id):
        if user_id not in self.business.users:
            raise ValueError("未知模拟用户")
        self.user_id = user_id
        self.clear_selection()

    def clear_selection(self):
        self.tx_id = None
        self.candidates = []
        self.report = None
        self.pending = None
        self.last_token = None
        self.lookup = {}

    def _transaction(self):
        tx = self.business.transactions.get(self.tx_id)
        return tx if tx and tx["user_id"] == self.user_id else None

    def find(self, *, transaction_id=None, date=None, amount_cents=None, exclude_id=None):
        self.clear_selection()
        self.lookup = {k: v for k, v in (("transaction_id", transaction_id), ("date", date),
                                        ("amount_cents", amount_cents)) if v is not None}
        if not self.lookup:
            return result("need_details", "请提供交易编号或交易日期。")
        matches = [t for t in self.business.transactions.values()
                   if t["user_id"] == self.user_id
                   and t["id"] != exclude_id
                   and (transaction_id is None or t["id"] == transaction_id)
                   and (date is None or t["date"] == date)
                   and (amount_cents is None or t["amount_cents"] == amount_cents)]
        self.candidates = [t["id"] for t in matches]
        if not matches:
            question = "能提供交易编号吗？" if date else "这笔交易发生在哪一天？"
            return result("not_found", "当前用户没有匹配的交易。" + question)
        if len(matches) > 1:
            return result("select", "找到多笔交易，请选择交易编号。", candidates=matches)
        return self.select(matches[0]["id"])

    def select(self, tx_id):
        if tx_id not in self.candidates:
            self.tx_id = self.report = self.pending = self.last_token = None
            return result("invalid_selection", "请选择候选列表中的交易。")
        self.tx_id = tx_id
        self.candidates = [tx_id]
        self.pending = self.last_token = self.report = None
        return self.current()

    def current(self):
        tx = self._transaction()
        if tx is None:
            return result("need_transaction", "请先定位一笔交易。")
        rule = self.explain()
        if rule["kind"] == "handoff":
            return rule
        return result("selected", "已定位交易。", transaction=tx,
                      evidence=self.business.evidence(tx), next_step=rule["message"])

    def report_nonreceipt(self):
        if self._transaction() is None:
            return result("need_transaction", "请先定位一笔交易。")
        self.report = self.business.rules["review"]["reason"]
        return self.explain()

    def report_received(self):
        self.cancel()
        if self._transaction() is None:
            return result("need_transaction", "请先定位一笔交易。")
        self.report = self.business.rules["explain"]["received_reason"]
        return self.explain()

    def explain(self):
        tx = self._transaction()
        if tx is None:
            return result("need_transaction", "请先定位一笔交易。")
        kind, message = self.business.policy(tx, self.report)
        if kind == "conflict":
            return self.handoff(self.business.rules["handoff"]["todo"], message)
        return result(kind, message)

    def handoff(self, todo="请人工核对用户描述并继续处理。", finding="", description=""):
        self.cancel()
        tx = self._transaction()
        return result("handoff", "已生成交接摘要。", handoff={
            "user_id": self.user_id, "request": description or self.report or "请求人工协助核对转账",
            "transaction": tx, "search": self.lookup, "matched_ids": list(self.candidates),
            "findings": finding or ("已定位当前交易" if tx else "尚未定位唯一交易"),
            "evidence": self.business.evidence(tx) if tx else None, "todo": todo,
        })

    def progress(self, ticket_id=None):
        if ticket_id is None and self._transaction() is None:
            return result("need_transaction", "请提供工单编号或先定位交易。")
        try:
            ticket = self.business.ticket(self.user_id, transaction_id=self.tx_id, ticket_id=ticket_id)
        except sqlite3.Error:
            return result("unavailable", "暂时无法查询工单，请稍后再查。")
        if ticket is None:
            return result("no_ticket", "未查到匹配的核查工单。")
        return result("existing", "已查到核查工单。", ticket=ticket)

    def prepare(self):
        self.pending = self.last_token = None
        if self._transaction() is None:
            return result("need_transaction", "请先定位一笔交易。")
        existing = self.progress()
        if existing["kind"] != "no_ticket":
            return existing
        rule = self.explain()
        if rule["kind"] != "eligible":
            return rule
        self.pending = {
            "token": uuid4().hex, "user_id": self.user_id, "transaction_id": self.tx_id,
            "amount_cents": self._transaction()["amount_cents"], "reason": self.report,
        }
        return result("pending", "请核对摘要并明确确认提交。", summary=self.pending.copy())

    def cancel(self):
        self.pending = self.last_token = None
        return result("cancelled", "已取消本次待确认操作。")

    def confirm(self, token):
        if token and token == self.last_token:
            return self.progress()
        summary = self.pending
        if not summary or token != summary["token"]:
            return result("stale", "没有与本次确认对应的有效摘要。")
        tx = self._transaction()
        if (tx is None or self.user_id != summary["user_id"] or self.tx_id != summary["transaction_id"]
                or tx["amount_cents"] != summary["amount_cents"] or self.report != summary["reason"]):
            self.cancel()
            return result("stale", "交易或申请信息已变更，请重新发起。")
        rule = self.explain()
        if rule["kind"] != "eligible":
            self.cancel()
            return rule
        observed = self.progress()
        if observed["kind"] == "existing":
            self.last_token, self.pending = token, None
            return observed
        if observed["kind"] != "no_ticket":
            return result("unknown", "暂时无法核实是否已有工单，请稍后再查。")
        try:
            outcome = self.business._save_confirmed(
                summary["user_id"], summary["transaction_id"], summary["reason"]
            )
        except sqlite3.Error:
            # 连接异常时先回查。保留摘要，以便用同一交易的唯一键安全重试。
            observed = self.progress()
            if observed["kind"] == "existing":
                outcome = observed
            elif observed["kind"] == "no_ticket":
                return result("write_failed", "提交失败，回查未发现工单。可重新确认。")
            else:
                return result("unknown", "提交结果待核实，请先查询工单进度。")
        self.last_token, self.pending = token, None
        return outcome
