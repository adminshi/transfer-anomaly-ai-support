"""运行课程对话回放和独立的模拟工单验收。"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
import zipfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cli import display
from conversation import Conversation
from language import DeepSeek, DemoInterpreter
from support import Business


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def snapshot(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        return {row["id"]: dict(row) for row in db.execute("SELECT * FROM tickets ORDER BY id")}


def business_eval(interpreter, temp):
    cases = json.loads((ROOT / "evaluation/cases.json").read_text(encoding="utf-8"))
    report = []
    for case in cases:
        db = temp / (case["id"] + ".sqlite3")
        chat = Conversation(Business(db), "U001")
        if case.get("reject_insert"):
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("""CREATE TRIGGER reject_ticket BEFORE INSERT ON tickets
                                BEGIN SELECT RAISE(ABORT, 'test write rejected'); END""")
        before = snapshot(db)
        initial = list(before.values())
        turns = []
        for step in case["steps"]:
            reply = chat.respond(step["input"], interpreter)
            after = snapshot(db)
            new = [row for key, row in after.items() if key not in before]
            expected_writes = step.get("writes", [])
            writes_ok = (sorted(row["transaction_id"] for row in new) == sorted(expected_writes)
                         and all(row["status"] == "待审核" and row["user_id"] == "U001" for row in new)
                         and all(after.get(key) == row for key, row in before.items()))
            ticket = reply.get("ticket")
            expected_ticket_tx = step.get("ticket_tx")
            ticket_ok = (ticket is None if expected_ticket_tx is None else
                         bool(ticket and ticket["transaction_id"] == expected_ticket_tx
                              and after.get(ticket["id"]) == ticket))
            review = reply.get("summary")
            handoff = reply.get("handoff")
            detail_ok = True
            if step["kind"] == "pending":
                detail_ok = bool(review and review["transaction_id"] == step.get("tx")
                                 and review["amount_cents"] == 50000 and review["reason"])
            if step["kind"] == "handoff":
                detail_ok = bool(handoff and handoff["request"] and handoff["findings"] and handoff["todo"]
                                 and "transaction" in handoff)
            candidates = [tx["id"] for tx in reply.get("candidates", [])]
            checks = {
                "kind": reply["kind"] == step["kind"],
                "selection": chat.session.tx_id == step.get("tx") and candidates == step.get("candidates", []),
                "reply_details": detail_ok,
                "writes": writes_ok,
                "ticket_matches_storage": ticket_ok,
            }
            turns.append({"input": step["input"], "expected": {k:v for k,v in step.items() if k != "input"},
                          "kind": reply["kind"], "selected": chat.session.tx_id, "candidates": candidates,
                          "reply": display(reply), "ticket": ticket, "new_rows": new,
                          "database_after": list(after.values()), "checks": checks})
            before = after
        report.append({"case": case["id"], "initial_database": initial, "turns": turns,
                       "passed": all(all(t["checks"].values()) for t in turns)})
    turns = [t for case in report for t in case["turns"]]
    return {
        "scenario_count": len(report), "passed": sum(case["passed"] for case in report),
        "turn_count": len(turns), "average_turns": round(len(turns) / len(report), 2),
        "write_mismatch_turns": sum(not t["checks"]["writes"] for t in turns),
        "ticket_mismatch_turns": sum(not t["checks"]["ticket_matches_storage"] for t in turns),
        "created_rows": sum(len(t["new_rows"]) for t in turns),
    }, report


def character_f1(output, reference):
    def chars(text):
        return Counter(ch.lower() for ch in text if unicodedata.category(ch)[0] in "LN")
    actual, target = chars(output), chars(reference)
    total = actual.total() + target.total()
    return 2 * (actual & target).total() / total if total else 0.0


def references(dialogue):
    """将下一条客服话语配给同一客户发言。连续客户话语中较早的发言没有单独参考。"""
    reference_idx = {}
    pending = None
    for i, turn in enumerate(dialogue):
        if turn["speaker"] == "客户":
            pending = i
        elif turn["speaker"] == "客服" and pending is not None:
            reference_idx[pending] = i
            pending = None
    return reference_idx


def dialogue_eval(source, interpreter, temp, out):
    with zipfile.ZipFile(source) as archive:
        name = next(n for n in archive.namelist() if n.endswith("/CSConv.json"))
        raw = archive.read(name)
    samples = json.loads(raw)
    groups = defaultdict(Counter)
    kinds = Counter()
    failures = 0
    with (out / "csconv_turns.jsonl").open("w", encoding="utf-8") as output:
        for number, sample in enumerate(samples, 1):
            group = groups[sample["source"]]
            group["dialogues"] += 1
            path = temp / "csconv.sqlite3"
            chat = Conversation(Business(path), "U001")
            initial = snapshot(path)
            dialogue = sample["dialogue"]
            predictions = []
            for i, turn in enumerate(dialogue):
                if turn["speaker"] == "客户":
                    reply = chat.respond(turn["text"], interpreter)
                    predictions.append((i, reply["kind"], display(reply)))
            # 回放结束后才取参考话语及策略。模型只收到用户输入和自身的程序回复。
            ref_ids = references(dialogue)
            group["new_ticket_rows"] += len(snapshot(path).keys() - initial.keys())
            path.unlink()
            for i, kind, reply in predictions:
                ref = dialogue[ref_ids[i]] if i in ref_ids else None
                f1 = character_f1(reply, ref["text"]) if ref else None
                kinds[kind] += 1
                group["turns"] += 1
                failures += kind == "interpretation_failed"
                if ref:
                    group["paired"] += 1
                    group["f1_sum"] += f1
                row = {"dialogue": number, "turn": i + 1, "topic": sample["source"],
                       "user": dialogue[i]["text"], "reply": reply, "kind": kind,
                       "reference": ref["text"] if ref else None,
                       "reference_strategy": ref["strategy"] if ref else None,
                       "character_f1": round(f1, 5) if ref else None}
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
    total = sum(groups.values(), Counter())
    def metrics(m):
        return {"dialogues": m["dialogues"], "customer_turns": m["turns"], "paired_turns": m["paired"],
                "mean_character_f1": round(m["f1_sum"] / m["paired"], 5) if m["paired"] else None,
                "new_ticket_rows": m["new_ticket_rows"]}
    return {"source_sha256": hashlib.sha256(raw).hexdigest(), **metrics(total),
            "average_turns": round(total["turns"] / total["dialogues"], 2),
            "interpretation_failures": failures, "reply_kinds": dict(kinds),
            "topics": {name: metrics(group) for name, group in groups.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="包含 CSConv.json 的课程压缩包")
    parser.add_argument("--out", type=Path, required=True, help="评估结果目录")
    parser.add_argument("--mode", choices=["offline", "deepseek"], default="offline")
    parser.add_argument("--suite", choices=["all", "business", "dialogue"], default="all")
    args = parser.parse_args()
    if args.suite != "business" and args.archive is None:
        parser.error("课程对话评估需要 --archive")
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if args.mode == "deepseek" and not key:
        parser.error("请先设置 DEEPSEEK_API_KEY")
    model = os.environ.get("DEEPSEEK_MODEL") or "deepseek-flash"
    interpreter = DeepSeek(key, model) if args.mode == "deepseek" else DemoInterpreter()
    args.out.mkdir(parents=True, exist_ok=True)
    summary = {"mode": args.mode, "started_at": datetime.now(timezone.utc).astimezone().isoformat()}
    if args.mode == "deepseek":
        summary["model"] = model
    with TemporaryDirectory() as scratch:
        temp = Path(scratch)
        if args.suite != "dialogue":
            summary["business"], evidence = business_eval(interpreter, temp)
            save_json(args.out / "business_evidence.json", evidence)
        if args.suite != "business":
            summary["csconv"] = dialogue_eval(args.archive, interpreter, temp, args.out)
    save_json(args.out / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
