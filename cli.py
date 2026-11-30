"""运行 python cli.py --demo，或 python cli.py 进入可持久化的交互会话。"""

import argparse
import re
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from support import Business, Session, result


HELP = """查 昨天 500          按日期和金额查当前用户的交易，也可用 YYYY-MM-DD
查 T1001             从交易详情进入
选 T1003             多笔匹配时选择一笔
反馈未到账           记录收款方未收到的反馈并解释规则
反馈已到账           更正反馈并撤回待确认申请
规则 / 申请 / 取消   咨询、生成待确认摘要或撤回
确认提交             确认当前展示的摘要
进度 / 进度 C2001    查当前交易或按工单编号查进度
用户 U002            切换模拟身份
人工 [用户描述]      生成人工交接摘要
帮助 / 退出"""


def yuan(cents):
    return f"{cents // 100}.{cents % 100:02d} 元"


def describe(tx):
    debit = "已扣款" if tx["debited"] else "无扣款标记"
    return f'{tx["id"]} ｜ {tx["date"]} ｜ {yuan(tx["amount_cents"])} ｜ {tx["status"]} ｜ {debit}'


def display(answer):
    lines = [answer["message"]]
    if "transaction" in answer:
        lines.append(describe(answer["transaction"]))
        ledger = answer["evidence"]
        lines.append(f'查到 {ledger["ledger_entries"]} 条扣款流水，本用户合计 {yuan(ledger["ledger_cents"])}。')
        lines.append(answer["next_step"])
    for tx in answer.get("candidates", []):
        lines.append(describe(tx))
    if "summary" in answer:
        s = answer["summary"]
        lines.append(f'{s["transaction_id"]} ｜ {yuan(s["amount_cents"])} ｜ {s["reason"]}')
    if "ticket" in answer:
        t = answer["ticket"]
        lines.append(f'{t["id"]} ｜ {t["transaction_id"]} ｜ {t["status"]} ｜ {t["created_at"]}')
    if "handoff" in answer:
        h = answer["handoff"]
        transaction = describe(h["transaction"]) if h["transaction"] else "未定位"
        lines.extend([f'模拟用户：{h["user_id"]}　诉求：{h["request"]}', "交易：" + transaction,
                      f'检索条件：{h["search"]}　匹配：{", ".join(h["matched_ids"]) or "无"}',
                      "已查结果：" + h["findings"], "待核查：" + h["todo"]])
        if h["evidence"]:
            lines.append(f'扣款流水：{h["evidence"]["ledger_entries"]} 条，'
                         f'本用户合计 {yuan(h["evidence"]["ledger_cents"])}。')
    return "\n".join(lines)


def parse_amount(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", value):
        raise ValueError("金额须为正数，最多保留两位小数。")
    whole, _, fraction = value.partition(".")
    cents = int(whole) * 100 + int(fraction.ljust(2, "0"))
    if cents == 0:
        raise ValueError("金额须大于零。")
    return cents


def dispatch(session, line):
    parts = line.strip().split()
    if not parts:
        return result("help", HELP)
    command, *args = parts
    if command == "查":
        session.clear_selection()  # 即使新条件有误，旧摘要也随之失效。
        if len(args) == 1:
            return session.find(transaction_id=args[0])
        if len(args) == 2:
            anchor = date.fromisoformat(session.business.demo_date)
            day = (anchor - timedelta(days=1)) if args[0] == "昨天" else date.fromisoformat(args[0])
            return session.find(date=day.isoformat(), amount_cents=parse_amount(args[1]))
        return result("need_details", "请输入「查 交易编号」或「查 日期 金额」。")
    if command == "选" and len(args) == 1:
        return session.select(args[0])
    if command == "用户" and len(args) == 1:
        session.switch_user(args[0])
        return result("user", "当前模拟用户：" + session.user_id)
    if command == "进度" and len(args) <= 1:
        return session.progress(args[0] if args else None)
    if command == "人工":
        return session.handoff(description=" ".join(args))
    if not args:
        actions = {"规则": session.explain, "反馈未到账": session.report_nonreceipt,
                   "反馈已到账": session.report_received,
                   "申请": session.prepare, "取消": session.cancel, "先别提交": session.cancel,
                   "我再想想": session.cancel}
        if command in actions:
            return actions[command]()
        if command in ("确认提交", "确认"):
            token = session.pending["token"] if session.pending else session.last_token
            return session.confirm(token)
        if command == "帮助":
            return result("help", HELP)
    return result("clarify", "请明确选择操作。要提交当前摘要，请输入「确认提交」，撤回请输入「取消」。")


def demo():
    with TemporaryDirectory() as temp:
        path = Path(temp) / "demo.sqlite3"
        session = Session(Business(path), "U001")
        for cmd in ("查 昨天 500", "反馈未到账", "规则", "进度", "申请", "取消", "确认提交", "进度",
                    "申请", "查 昨天 800", "确认提交", "规则", "查 T1001", "进度",
                    "反馈未到账", "申请", "确认提交", "确认提交", "进度"):
            print(f"\n> {cmd}\n{display(dispatch(session, cmd))}")
        reopened = Session(Business(path), "U001")
        reopened.find(transaction_id="T1001")
        print("\n重新打开数据库后查进度\n" + display(reopened.progress()))


def main():
    parser = argparse.ArgumentParser(description="转账异常 AI 客服 · 模拟业务控制台")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--demo", action="store_true", help="在临时数据库中演示完整流程")
    group.add_argument("--db", type=Path, help="交互模式使用的 SQLite 文件")
    parser.add_argument("--user", choices=("U001", "U002"), default="U001", help="交互模式的模拟用户")
    args = parser.parse_args()
    if args.demo:
        demo()
        return
    path = args.db or Path(__file__).resolve().parent / ".local" / "support.sqlite3"
    session = Session(Business(path), args.user)
    print(f"当前用户 {session.user_id}，演示基准日 {session.business.demo_date}。\n{HELP}")
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if line == "退出":
            break
        try:
            print(display(dispatch(session, line)))
        except ValueError as exc:
            print("输入有误。", exc)


if __name__ == "__main__":
    main()
