"""Morning brief renderer & multi-channel notifier (Feishu Interactive Card + SMTP Email + PushPlus)."""

from __future__ import annotations

import base64
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import smtplib
import ssl
import time
from typing import Any
import urllib.request


def _parse_env(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not path.exists():
        return vals
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            vals[k] = v
    return vals


def load_notify_creds(root_dir: Path, fallback_rel: str) -> dict[str, str]:
    local_env = _parse_env(root_dir / ".env.notify")
    fb_env = _parse_env((root_dir / fallback_rel).resolve()) if fallback_rel else {}

    def _get(key: str, default: str = "") -> str:
        return os.environ.get(key, "").strip() or local_env.get(key, "").strip() or fb_env.get(key, "").strip() or default

    return {
        "channels": _get("NOTIFY_CHANNELS", ""),
        "legacy_channel": _get("NOTIFY_CHANNEL", "auto").lower(),
        "smtp_host": _get("SMTP_HOST", "smtp.163.com"),
        "smtp_port": _get("SMTP_PORT", "465"),
        "smtp_user": _get("SMTP_USER"),
        "smtp_auth_code": _get("SMTP_AUTH_CODE"),
        "mail_to": _get("MAIL_TO") or _get("SMTP_USER"),
        "pushplus_token": _get("PUSHPLUS_TOKEN"),
        "pushplus_topic": _get("PUSHPLUS_TOPIC"),
        "feishu_webhook": _get("FEISHU_WEBHOOK_URL"),
        "feishu_secret": _get("FEISHU_SECRET"),
        "feishu_app_id": _get("FEISHU_APP_ID"),
        "feishu_app_secret": _get("FEISHU_APP_SECRET"),
        "feishu_receive_id": _get("FEISHU_RECEIVE_ID"),
        "feishu_receive_id_type": _get("FEISHU_RECEIVE_ID_TYPE", "open_id"),
    }


def resolve_active_channels(creds: dict[str, str], cfg_notify: dict[str, Any]) -> list[str]:
    """Resolve active push channels (supports simultaneous feishu + email)."""
    explicit = creds["channels"] or str(cfg_notify.get("channels", "")).strip()
    if explicit:
        return [c.strip().lower() for c in explicit.split(",") if c.strip()]

    active: list[str] = []
    if creds["feishu_webhook"] or (creds["feishu_app_id"] and creds["feishu_app_secret"] and creds["feishu_receive_id"]):
        active.append("feishu")
    if creds["smtp_user"] and creds["smtp_auth_code"]:
        active.append("email")
    elif creds["pushplus_token"]:
        active.append("pushplus")
    return active


def build_subject(report: dict[str, Any], bot_name: str = "美股TOP4推荐") -> str:
    dt = report["trade_date"]
    orders = report["next_orders"]
    guard = report["qqq_guard"]
    pf = report["portfolio"]
    buys = [o for o in orders if o["action"] == "BUY"]
    sells = [o for o in orders if o["action"] == "SELL"]
    if orders:
        parts = []
        if sells:
            parts.append(f"卖{len(sells)}笔")
        if buys:
            parts.append(f"买{len(buys)}笔")
        act = f"🔔有操作({'/'.join(parts)})"
    else:
        act = "🟢今日无操作" if guard["is_bull"] else "🛡️空仓防守(SGOV)"
    return f"[{bot_name} · {dt}] {act} | 账本 ${pf['total_equity']:,.0f} ({pf['cum_return_pct']:+.2f}%)"


def build_feishu_card(report: dict[str, Any], bot_name: str = "美股TOP4推荐") -> dict[str, Any]:
    """Build a clean, readable Feishu Interactive Card payload."""
    dt = report["trade_date"]
    guard = report["qqq_guard"]
    pf = report["portfolio"]
    sched = report["schedule"]
    orders = report["next_orders"]
    holdings = report["holdings"]
    top10 = report["top10_ranked"]
    e_blk = report["earnings_blocked"]
    hv_blk = report["hv_blocked"]
    settled = report["settled_today"]
    macros = report.get("macro_events", [])

    sells = [o for o in orders if o["action"] == "SELL"]
    buys = [o for o in orders if o["action"] == "BUY"]

    if not guard["is_bull"] or sells:
        template = "red"
    elif buys or guard["below_ma50_streak"] > 0:
        template = "orange"
    else:
        template = "green"

    if orders:
        parts = []
        if sells:
            parts.append(f"卖{len(sells)}笔")
        if buys:
            parts.append(f"买{len(buys)}笔")
        header_tag = f"有操作（{' / '.join(parts)}）"
    else:
        header_tag = "今日无操作·安心持有" if guard["is_bull"] else "空仓防守期（停泊SGOV）"

    t1_txt = "**今日换仓**" if sched["t1_is_rebal"] else f"余 {sched['t1_days_left']} 交易日"
    t2_txt = "**今日换仓**" if sched["t2_is_rebal"] else f"余 {sched['t2_days_left']} 交易日"

    macro_line = ""
    if macros:
        m_items = " ｜ ".join(
            f"{'⚠️' if m['severity']=='high' else '📅'}{m['date']} {m['name']}(余{m['days_away']}天)"
            for m in macros[:3]
        )
        macro_line = f"\n**宏观日程提醒**：{m_items}"

    perf_line = (
        f"**$3万自动模拟仓**：`${pf['total_equity']:,.2f}` ({pf['cum_return_pct']:+.2f}%) ｜ "
        f"同期 QQQ {pf['qqq_cum_return_pct']:+.2f}%（超额 `{pf.get('alpha_vs_qqq_pct', 0.0):+.2f}%`）\n"
        f"**模拟仓体检**：最大回撤 `{pf.get('max_drawdown_pct', 0.0):.1f}%` ｜ 已平仓 `{pf.get('closed_trades', 0)}笔`"
        + (f"（胜率 `{pf.get('win_rate_pct', 0.0):.0f}%` · 已实现 `${pf.get('realized_pnl_usd', 0.0):+,.0f}`）" if pf.get("closed_trades", 0) > 0 else "（刚起跑待结算）")
    )

    overview_md = (
        f"**大盘防守**：{guard['status_label']}\n"
        f"QQQ `${guard['close']:,.2f}` ({guard['daily_chg_pct']:+.2f}%) · MA50 `${guard['ma50']:,.2f}` ({guard['dist_ma50_pct']:+.1f}%)\n"
        f"{perf_line}\n"
        f"**换仓节奏**：T1 {t1_txt} ｜ T2 {t2_txt}{macro_line}"
    )

    if orders:
        lines = ["**📋 下一交易日开盘 MOO 操作清单**"]
        for o in orders:
            tag = "🟢 **买入**" if o["action"] == "BUY" else "🔴 **卖出**"
            sh_txt = f"`{o['shares']}股` (约 `${o['est_usd']:,.0f}`)" if o["shares"] > 0 else f"⚠️ {o['note']}"
            lines.append(
                f"• `[{o['tranche']}]` {tag} **{o['symbol']}** {sh_txt} · 昨收 `${o['ref_close']:,.2f}`\n"
                f"  理由：{o['reason']}"
            )
        orders_md = "\n".join(lines)
    else:
        orders_md = (
            "**📋 下一交易日开盘操作**\n今日无止损且非换仓日，**明日开盘无需操作**，安心持有即可。"
            if guard["is_bull"]
            else "**📋 下一交易日开盘操作**\n大盘处于 QQQ 50日线防守空仓期，**不开新仓**，闲钱停泊 `SGOV` 吃息。"
        )

    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": overview_md}},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": orders_md}},
    ]

    if settled:
        s_lines = ["**✅ 昨日开盘已按计划成交**"]
        for s in settled:
            pnl_s = f" · 净盈亏 `${s['net_pnl_usd']:+,.0f}` ({s['net_pnl_pct']:+.1f}%)" if s["net_pnl_usd"] is not None else ""
            s_lines.append(f"• `[{s['tranche']}]` {s['action']} **{s['symbol']}** {s['shares']}股 @ `${s['price']:,.2f}`{pnl_s}")
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(s_lines)}})

    if holdings:
        h_lines = ["**💼 当前持仓 & 20日止损线距离**"]
        for h in holdings:
            warn = f" ⚠️破线第{h['streak_below_ma20']}天" if h["streak_below_ma20"] > 0 else ""
            h_lines.append(
                f"• `[{h['tranche']}]` **{h['symbol']}** {h['shares']}股 · 浮盈 `{h['unrl_pct']:+.1f}%` · 距MA20 `{h['dist_ma20_pct']:+.1f}%`{warn}"
            )
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(h_lines)}})

    t_lines = ["**🏆 纳指100 动量 Top 6（已过成交额 & 波动率≤100% 过滤）**"]
    for idx, c in enumerate(top10[:6], 1):
        star = " ⭐" if idx <= 4 else ""
        e_txt = f" · 财报 {c['next_earnings']}" if c.get("next_earnings") else ""
        t_lines.append(
            f"{idx}. **{c['symbol']}**{star} · 得分 `{c['score']:+.1f}%` (20d {c['ret20_pct']:+.1f}% / 60d {c['ret60_pct']:+.1f}%) · HV20 `{c['hv20_pct']:.0f}%` · `${c['close']:,.2f}`{e_txt}"
        )
    if e_blk:
        t_lines.append("⚠️ 财报拦截：" + "、".join(f"{x['symbol']}({x['next_earnings']})" for x in e_blk))
    if hv_blk:
        t_lines.append("⚠️ 妖股限速拦截：" + "、".join(f"{x['symbol']}(HV={x['hv20_pct']:.0f}%)" for x in hv_blk))

    elements.append({"tag": "hr"})
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(t_lines)}})
    elements.append({
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": "🌐 [打开 24h 在线 Web 看板（净值曲线 & 动量图）](https://okzhang2022.github.io/ndx100-s1-live/)",
        },
    })
    elements.append({
        "tag": "note",
        "elements": [{
            "tag": "plain_text",
            "content": f"基准收盘日 {dt} · 全1倍正股零杠杆 · 优先开盘集合竞价单(MOO) · 仅供个人研究与对照",
        }],
    })

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {
                    "tag": "plain_text",
                    "content": f"{bot_name} · {header_tag} ({dt})",
                },
            },
            "elements": elements,
        },
    }


def send_feishu_app_card(
    app_id: str,
    app_secret: str,
    receive_id: str,
    receive_id_type: str,
    card_payload: dict[str, Any],
) -> tuple[bool, str]:
    """Send interactive card directly as Feishu Self-Built App Bot (open_id DM or chat_id)."""
    tok_req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    tok_resp = json.loads(urllib.request.urlopen(tok_req, timeout=20).read().decode("utf-8"))
    if tok_resp.get("code") != 0:
        return False, f"Feishu token error: {tok_resp}"
    access_token = tok_resp["tenant_access_token"]

    msg_body = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(card_payload["card"], ensure_ascii=False),
    }
    msg_req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={receive_id_type}",
        data=json.dumps(msg_body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {access_token}",
        },
    )
    msg_resp = json.loads(urllib.request.urlopen(msg_req, timeout=20).read().decode("utf-8"))
    if msg_resp.get("code") == 0:
        return True, "Feishu bot card sent"
    return False, f"Feishu message error: {msg_resp}"


def send_feishu_card(webhook_url: str, card_payload: dict[str, Any], secret: str = "") -> tuple[bool, str]:
    body = dict(card_payload)
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}".encode("utf-8")
        hmac_code = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
        body["timestamp"] = ts
        body["sign"] = base64.b64encode(hmac_code).decode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    resp = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
    code = resp.get("code", resp.get("StatusCode", -1))
    if code == 0:
        return True, "Feishu card sent"
    return False, f"Feishu error: {resp}"


def render_html_brief(report: dict[str, Any], bot_name: str = "美股TOP4推荐") -> str:
    dt = report["trade_date"]
    guard = report["qqq_guard"]
    pf = report["portfolio"]
    sched = report["schedule"]
    orders = report["next_orders"]
    holdings = report["holdings"]
    top10 = report["top10_ranked"]
    e_blk = report["earnings_blocked"]
    hv_blk = report["hv_blocked"]
    settled = report["settled_today"]
    macros = report.get("macro_events", [])
    macro_banner = ""
    if macros:
        m_txt = " ｜ ".join(
            f"<b>{m['date']} {html.escape(m['name'])}</b>（余{m['days_away']}天，{m['time_hint']}）"
            for m in macros[:3]
        )
        macro_banner = (
            f'<div style="margin-bottom:16px;padding:10px 14px;background:#eff6ff;border:1px solid #bfdbfe;'
            f'border-radius:10px;font-size:13px;color:#1e40af;">📅 <b>未来两周美国宏观提醒</b>（纯提示、不改变策略规则）：{m_txt}</div>'
        )

    if orders:
        order_rows = []
        for o in orders:
            act_badge = (
                '<span style="background:#dcfce7;color:#166534;padding:2px 7px;border-radius:99px;font-weight:700;">买入 MOO</span>'
                if o["action"] == "BUY"
                else '<span style="background:#fee2e2;color:#991b1b;padding:2px 7px;border-radius:99px;font-weight:700;">卖出 MOO</span>'
            )
            sh_cell = f"<b>{o['shares']} 股</b>" if o["shares"] > 0 else f"<span style='color:#d97706;'>{html.escape(o['note'])}</span>"
            order_rows.append(
                f"""
                <tr>
                  <td style="padding:8px;border-bottom:1px solid #e2e8f0;"><b>{o['tranche']}</b> {act_badge}</td>
                  <td style="padding:8px;border-bottom:1px solid #e2e8f0;"><b>{o['symbol']}</b><br><span style="font-size:12px;color:#64748b;">{html.escape(o['name'][:28])}</span></td>
                  <td style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right;">${o['ref_close']:,.2f}</td>
                  <td style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right;">{sh_cell}<br><span style="font-size:12px;color:#64748b;">约 ${o['est_usd']:,.0f}</span></td>
                  <td style="padding:8px;border-bottom:1px solid #e2e8f0;font-size:12.5px;color:#334155;">{html.escape(o['reason'])}</td>
                </tr>
                """
            )
        orders_block = f"""
        <table style="width:100%;border-collapse:collapse;font-size:13.5px;">
          <thead>
            <tr style="background:#f1f5f9;color:#334155;">
              <th style="padding:8px;text-align:left;">梯队/动作</th>
              <th style="padding:8px;text-align:left;">股票</th>
              <th style="padding:8px;text-align:right;">昨收参考</th>
              <th style="padding:8px;text-align:right;">建议股数(约金额)</th>
              <th style="padding:8px;text-align:left;">触发理由</th>
            </tr>
          </thead>
          <tbody>{''.join(order_rows)}</tbody>
        </table>
        """
    else:
        idle_msg = (
            "今日无止损且非换仓日，<b>明日开盘无需任何操作</b>，安心持有即可。"
            if guard["is_bull"]
            else "大盘处于 <b>QQQ 50日线防守空仓期</b>，严禁开新仓；防守现金可停泊在 <b>SGOV</b> 吃利息。"
        )
        orders_block = f'<div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;padding:12px 14px;font-size:14px;color:#166534;">{idle_msg}</div>'

    if holdings:
        h_rows = []
        for h in holdings:
            col = "#059669" if h["unrl_pct"] >= 0 else "#dc2626"
            warn = f' <span style="color:#dc2626;font-weight:700;">(破20日线第{h["streak_below_ma20"]}天!)</span>' if h["streak_below_ma20"] > 0 else ""
            h_rows.append(
                f"""
                <tr>
                  <td style="padding:7px;border-bottom:1px solid #e2e8f0;"><b>{h['tranche']}</b> · <b>{h['symbol']}</b></td>
                  <td style="padding:7px;border-bottom:1px solid #e2e8f0;text-align:right;">{h['shares']} 股</td>
                  <td style="padding:7px;border-bottom:1px solid #e2e8f0;text-align:right;">${h['avg_cost']:,.2f} / ${h['close']:,.2f}</td>
                  <td style="padding:7px;border-bottom:1px solid #e2e8f0;text-align:right;color:{col};"><b>{h['unrl_pct']:+.2f}%</b> (${h['unrl_usd']:+,.0f})</td>
                  <td style="padding:7px;border-bottom:1px solid #e2e8f0;text-align:right;">${h['ma20']:,.2f} ({h['dist_ma20_pct']:+.1f}%){warn}</td>
                </tr>
                """
            )
        holdings_block = f"""
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <thead>
            <tr style="background:#f1f5f9;">
              <th style="padding:7px;text-align:left;">梯队/持仓</th>
              <th style="padding:7px;text-align:right;">股数</th>
              <th style="padding:7px;text-align:right;">成本 / 现价</th>
              <th style="padding:7px;text-align:right;">浮盈亏</th>
              <th style="padding:7px;text-align:right;">20日止损线(距离)</th>
            </tr>
          </thead>
          <tbody>{''.join(h_rows)}</tbody>
        </table>
        """
    else:
        holdings_block = '<p style="color:#64748b;font-size:13.5px;margin:6px 0;">当前模拟盘空仓（现金 100% 待命）。</p>'

    t10_rows = []
    for idx, c in enumerate(top10, 1):
        star = " ⭐" if idx <= 4 else ""
        earn_txt = f"{c['next_earnings']} ({c['days_to_earnings']}天)" if c.get("next_earnings") else "暂无近期"
        t10_rows.append(
            f"""
            <tr style="{'background:#f0fdf4;' if idx <= 4 else ''}">
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;"><b>#{idx} {c['symbol']}{star}</b></td>
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;">${c['close']:,.2f} ({c['daily_chg_pct']:+.1f}%)</td>
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;color:#059669;"><b>{c['score']:+.1f}%</b></td>
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;">{c['ret20_pct']:+.1f}% / {c['ret60_pct']:+.1f}%</td>
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;">{c['hv20_pct']:.0f}%</td>
              <td style="padding:6px 8px;border-bottom:1px solid #e2e8f0;text-align:right;font-size:12px;color:#475569;">{earn_txt}</td>
            </tr>
            """
        )

    blocked_notes = []
    if e_blk:
        txt = "、".join(f"{x['symbol']}({x['next_earnings']})" for x in e_blk)
        blocked_notes.append(f"<b>财报护栏跳过（未来3天内发财报）：</b>{txt}")
    if hv_blk:
        txt = "、".join(f"{x['symbol']}(HV20={x['hv20_pct']:.0f}%)" for x in hv_blk)
        blocked_notes.append(f"<b>妖股限速拦截（波动率&gt;100%）：</b>{txt}")
    blocked_html = (
        '<div style="margin-top:10px;padding:10px 12px;background:#fffbeb;border:1px solid #fde68a;border-radius:8px;font-size:12.5px;color:#92400e;">'
        + "<br>".join(blocked_notes)
        + "</div>"
        if blocked_notes
        else ""
    )

    settled_html = ""
    if settled:
        s_lines = []
        for s in settled:
            pnl_part = f" · 净盈亏 ${s['net_pnl_usd']:+,.0f} ({s['net_pnl_pct']:+.1f}%)" if s["net_pnl_usd"] is not None else ""
            s_lines.append(f"<li>[{s['tranche']}] {s['action']} <b>{s['symbol']}</b> {s['shares']}股 @ ${s['price']:,.2f}{pnl_part}（{html.escape(s['reason'])}）</li>")
        settled_html = f'<div style="margin-bottom:16px;padding:12px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;"><h3 style="margin:0 0 6px;font-size:15px;">昨日模拟盘开盘已自动成交</h3><ul style="margin:0;padding-left:18px;font-size:13px;">{"".join(s_lines)}</ul></div>'

    t1_rebal_str = "<b>今日触发换仓</b>" if sched["t1_is_rebal"] else f"距下次换仓 {sched['t1_days_left']} 个交易日"
    t2_rebal_str = "<b>今日触发换仓</b>" if sched["t2_is_rebal"] else f"距下次换仓 {sched['t2_days_left']} 个交易日"
    rebal_status = f"T1：{t1_rebal_str} ｜ T2：{t2_rebal_str}"

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>{html.escape(bot_name)} 每日早报 ({dt})</title></head>
<body style="margin:0;padding:18px;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;color:#0f172a;line-height:1.6;">
  <div style="max-width:860px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:22px 24px;">
    <h1 style="margin:0 0 6px;font-size:21px;">{html.escape(bot_name)} · 纳指 100 纯错峰 S1 每日早报</h1>
    <p style="margin:0 0 16px;font-size:13px;color:#64748b;">
      美股收盘基准日：<b>{dt}</b> · 官方成分股池 {report['constituents_count']} 只 · 全 1 倍正股零杠杆 · {rebal_status}
    </p>

    <div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
      <div style="flex:1;min-width:210px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;">
        <div style="font-size:12px;color:#64748b;">大盘防守雷达（QQQ 50日线·2日确认）</div>
        <div style="font-size:16px;font-weight:700;margin:4px 0;">{guard['status_label']}</div>
        <div style="font-size:12px;color:#475569;">QQQ ${guard['close']:,.2f} ({guard['daily_chg_pct']:+.2f}%) · MA50 ${guard['ma50']:,.2f} ({guard['dist_ma50_pct']:+.1f}%)</div>
      </div>
      <div style="flex:1;min-width:240px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;">
        <div style="font-size:12px;color:#64748b;">$30,000 自动模拟仓（T1 $15k + T2 $15k）</div>
        <div style="font-size:18px;font-weight:700;margin:4px 0;color:{'#059669' if pf['cum_return_pct']>=0 else '#dc2626'};">${pf['total_equity']:,.2f} ({pf['cum_return_pct']:+.2f}%)</div>
        <div style="font-size:12px;color:#475569;">同期 QQQ {pf['qqq_cum_return_pct']:+.2f}%（超额 {pf.get('alpha_vs_qqq_pct',0.0):+.2f}%）· 最大回撤 {pf.get('max_drawdown_pct',0.0):.1f}% · 已平仓 {pf.get('closed_trades',0)} 笔</div>
      </div>
    </div>

    {macro_banner}

    <h2 style="margin:0 0 10px;font-size:16px;border-left:4px solid #059669;padding-left:8px;">一、下一交易日开盘 MOO 操作清单</h2>
    {orders_block}

    {settled_html}

    <h2 style="margin:20px 0 10px;font-size:16px;border-left:4px solid #2563eb;padding-left:8px;">二、当前持仓与 20 日止损线距离</h2>
    {holdings_block}

    <h2 style="margin:20px 0 10px;font-size:16px;border-left:4px solid #7c3aed;padding-left:8px;">三、当前纳指 100 动量前 10 排行榜（已过成交额 &amp; 波动率≤100% 过滤）</h2>
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead>
        <tr style="background:#f1f5f9;">
          <th style="padding:6px 8px;text-align:left;">排名/代码</th>
          <th style="padding:6px 8px;text-align:right;">收盘(日涨跌)</th>
          <th style="padding:6px 8px;text-align:right;">综合动量</th>
          <th style="padding:6px 8px;text-align:right;">20日 / 60日</th>
          <th style="padding:6px 8px;text-align:right;">HV20</th>
          <th style="padding:6px 8px;text-align:right;">下次财报</th>
        </tr>
      </thead>
      <tbody>{''.join(t10_rows)}</tbody>
    </table>
    {blocked_html}

    <p style="margin-top:18px;font-size:12px;color:#94a3b8;text-align:center;">
      🌐 <a href="https://okzhang2022.github.io/ndx100-s1-live/" style="color:#2563eb;text-decoration:none;font-weight:600;">打开 24h 在线 Web 看板（净值曲线 &amp; 动量图）</a><br>
      纪律提醒：全 1 倍正股零杠杆 · 严禁盘中临时加单 · 优先挂开盘集合竞价单 (MOO) 控滑点 · 仅供个人研究与对照记录
    </p>
  </div>
</body>
</html>
"""


def send_all_notifications(
    root_dir: Path,
    cfg_notify: dict[str, Any],
    report: dict[str, Any],
    html_body: str,
) -> tuple[bool, list[str]]:
    creds = load_notify_creds(root_dir, cfg_notify.get("fallback_env_file", ""))
    bot_name = str(cfg_notify.get("bot_name", "美股TOP4推荐"))
    subject = build_subject(report, bot_name=bot_name)
    channels = resolve_active_channels(creds, cfg_notify)

    if not channels:
        return False, ["No notification channels configured"]

    results: list[str] = []
    any_ok = False

    for ch in channels:
        try:
            if ch == "feishu":
                card = build_feishu_card(report, bot_name=bot_name)
                if creds["feishu_app_id"] and creds["feishu_app_secret"] and creds["feishu_receive_id"]:
                    ok, detail = send_feishu_app_card(
                        creds["feishu_app_id"],
                        creds["feishu_app_secret"],
                        creds["feishu_receive_id"],
                        creds["feishu_receive_id_type"],
                        card,
                    )
                    results.append(f"feishu(app): {'OK' if ok else 'FAIL'} - {detail}")
                    any_ok = any_ok or ok
                elif creds["feishu_webhook"]:
                    ok, detail = send_feishu_card(creds["feishu_webhook"], card, creds["feishu_secret"])
                    results.append(f"feishu(webhook): {'OK' if ok else 'FAIL'} - {detail}")
                    any_ok = any_ok or ok
                else:
                    results.append("feishu: skipped (no Feishu credentials configured)")
                    continue

            elif ch == "email":
                if not creds["smtp_user"] or not creds["smtp_auth_code"] or not creds["mail_to"]:
                    results.append("email: skipped (SMTP credentials missing)")
                    continue
                msg = MIMEMultipart("alternative")
                msg["Subject"] = Header(subject, "utf-8")
                msg["From"] = creds["smtp_user"]
                msg["To"] = creds["mail_to"]
                msg["Date"] = formatdate(localtime=True)
                msg["Message-ID"] = make_msgid()
                msg.attach(MIMEText(html_body, "html", "utf-8"))
                ctx = ssl.create_default_context()
                port = int(creds["smtp_port"])
                with smtplib.SMTP_SSL(creds["smtp_host"], port, context=ctx, timeout=20) as srv:
                    srv.login(creds["smtp_user"], creds["smtp_auth_code"])
                    srv.sendmail(creds["smtp_user"], [creds["mail_to"]], msg.as_string())
                results.append("email: OK - sent")
                any_ok = True

            elif ch == "pushplus":
                if not creds["pushplus_token"]:
                    results.append("pushplus: skipped (PUSHPLUS_TOKEN missing)")
                    continue
                payload: dict[str, Any] = {
                    "token": creds["pushplus_token"],
                    "title": subject,
                    "content": html_body,
                    "template": "html",
                }
                if creds["pushplus_topic"]:
                    payload["topic"] = creds["pushplus_topic"]
                req = urllib.request.Request(
                    "https://www.pushplus.plus/send",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                resp = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
                ok = resp.get("code") == 200
                results.append(f"pushplus: {'OK' if ok else 'FAIL'} - {resp}")
                any_ok = any_ok or ok
        except Exception as exc:
            results.append(f"{ch}: ERROR - {exc}")

    return any_ok, results
