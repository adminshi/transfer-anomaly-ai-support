"""启动方式：python -m streamlit run app.py"""
import os
import sqlite3
from pathlib import Path

import streamlit as st

from cli import describe, yuan
from conversation import Conversation
from language import DeepSeek, DemoInterpreter
from support import Business


st.set_page_config(page_title="转账异常客服", page_icon="💬", layout="centered")
DB = os.environ.get("TRANSFER_SUPPORT_DB") or Path(__file__).parent / ".local" / "support.sqlite3"
if "business" not in st.session_state:
    try:
        st.session_state.business = Business(DB)
    except (OSError, sqlite3.Error):
        st.error("无法打开模拟工单数据库，请检查数据目录的读写权限后刷新。")
        st.stop()
business = st.session_state.business


def card(answer, pending_token):
    summary = answer.get("summary")
    closed = bool(summary and summary["token"] != pending_token)
    message = f'此前为 {summary["transaction_id"]} 生成的确认摘要已关闭。' if closed else answer["message"]
    st.write(message)
    if "transaction" in answer:
        tx, ledger = answer["transaction"], answer["evidence"]
        with st.container(border=True):
            st.caption("交易详情　·　" + tx["id"])
            left, right = st.columns(2)
            left.metric("转账金额", yuan(tx["amount_cents"]))
            right.metric("平台状态", tx["status"])
            st.caption(f'{tx["date"]}　｜　扣款流水 {ledger["ledger_entries"]} 条，共 {yuan(ledger["ledger_cents"])}')
        if answer["next_step"] != answer["message"]:
            st.write(answer["next_step"])
    for tx in answer.get("candidates", []):
        st.text(describe(tx))
    if summary and not closed:
        with st.container(border=True):
            st.caption("核查申请摘要")
            st.write(f'{summary["transaction_id"]}　·　{yuan(summary["amount_cents"])}')
            st.write(summary["reason"])
    if "ticket" in answer:
        ticket = answer["ticket"]
        with st.container(border=True):
            st.caption("核查工单　·　" + ticket["status"])
            st.code(ticket["id"], language=None)
            st.caption("关联交易 " + ticket["transaction_id"] + "　｜　" + ticket["created_at"])
    if "handoff" in answer:
        h = answer["handoff"]
        with st.container(border=True):
            st.markdown("**人工交接摘要**")
            st.text("用户诉求　" + h["request"])
            st.write("关联交易　" + (describe(h["transaction"]) if h["transaction"] else "待定位"))
            st.write("已查结果　" + h["findings"])
            if h["matched_ids"]:
                st.write("匹配记录　" + "、".join(h["matched_ids"]))
            if h["evidence"]:
                st.write("已查扣款　" + yuan(h["evidence"]["ledger_cents"]))
            st.write("待核查　" + h["todo"])


with st.sidebar:
    st.header("模拟金融 App")
    user = st.selectbox("当前用户", business.users)
    if "chat" not in st.session_state or st.session_state.chat.session.user_id != user:
        if "chat" in st.session_state:
            st.session_state.chat.session.clear_selection()
        st.session_state.chat = Conversation(business, user)
    chat = st.session_state.chat
    st.caption("演示日期　" + business.demo_date)
    st.divider()
    st.subheader("从交易详情进入")
    options = [t["id"] for t in business.transactions.values() if t["user_id"] == user]
    selected = st.selectbox("选择交易", options, key="detail_" + user,
                            format_func=lambda k: f'{k} · {yuan(business.transactions[k]["amount_cents"])}')
    st.button("询问这笔交易", on_click=chat.open_transaction, args=(selected,))
    st.divider()
    st.subheader("对话设置")
    env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    mode = st.radio("识别方式", ["DeepSeek", "离线演示"], index=0 if env_key else 1, horizontal=True)
    ready = True
    if mode == "DeepSeek":
        key = env_key or st.text_input("DeepSeek API Key", type="password", key="deepseek_key").strip()
        ready = bool(key)
        model = os.environ.get("DEEPSEEK_MODEL") or "deepseek-flash"
        interpreter = DeepSeek(key, model)
        st.caption("模型　" + model)
        if not ready:
            st.info("输入密钥后即可对话，也可选择离线演示。")
    else:
        interpreter = DemoInterpreter()
        st.caption("使用本地示例表达，无需 API Key。")


st.title("转账异常客服")
st.caption(f"{user} 的客服会话　·　{mode}")
if not chat.turns:
    st.subheader("想查询哪笔转账？")
    st.write("告诉我转账日期和金额，也可以从左侧选择一笔交易。")
    for example in ("昨天转了 500 元，对方说没收到。", "昨天那笔转账怎么样了？"):
        if st.button(example, disabled=not ready):
            with st.spinner("正在查询…"):
                chat.respond(example, interpreter)
            st.rerun()

session = chat.session
pending_token = session.pending["token"] if session.pending else None
for text, answer in chat.turns:
    with st.chat_message("user"):
        st.text(text)
    with st.chat_message("assistant"):
        card(answer, pending_token)

if not session.tx_id and len(session.candidates) > 1:
    for tx_id in session.candidates:
        st.button("选择 " + tx_id, key="choose_" + tx_id, on_click=chat.choose, args=(tx_id,))
if session.pending:
    summary = session.pending
    st.caption(f'待确认　{summary["transaction_id"]}　·　{yuan(summary["amount_cents"])}　·　{summary["reason"]}')
    yes, no = st.columns(2)
    yes.button("确认提交", type="primary", key="confirm_" + summary["token"],
               on_click=chat.confirm, args=(summary["token"],))
    no.button("先别提交", on_click=chat.cancel, key="cancel_" + summary["token"])

if prompt := st.chat_input("输入转账问题，例如「刚才那笔能核查吗？」", disabled=not ready, max_chars=2000):
    with st.spinner("正在处理…"):
        chat.respond(prompt, interpreter)
    st.rerun()
