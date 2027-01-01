"""CLI entry point for ndx100-s1-live (daily / status / reset)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .engine import default_state, load_config, load_state, run_daily_cycle, save_state
from .notifier import render_html_brief, send_all_notifications
from .web_server import export_static_site, start_web_server

ROOT_DIR = Path(__file__).resolve().parent.parent


def _print_console_summary(report: dict) -> None:
    g = report["qqq_guard"]
    pf = report["portfolio"]
    sc = report["schedule"]
    print(f"\n========== 美股TOP4推荐 · 每日早报 ({report['trade_date']}) ==========")
    print(f"大盘防守: {g['status_label']} | QQQ ${g['close']} (MA50 ${g['ma50']}, {g['dist_ma50_pct']:+.1f}%)")
    print(f"$3万实操账本: ${pf['total_equity']:,.2f} ({pf['cum_return_pct']:+.2f}%) | 同期QQQ: {pf['qqq_cum_return_pct']:+.2f}% | 现金: ${pf['total_cash']:,.0f}")
    t1_txt = "今日换仓" if sc["t1_is_rebal"] else f"余{sc['t1_days_left']}天"
    t2_txt = "今日换仓" if sc["t2_is_rebal"] else f"余{sc['t2_days_left']}天"
    print(f"换仓节奏: T1={t1_txt} | T2={t2_txt}")
    if report.get("macro_events"):
        m_str = " | ".join(f"{m['date']} {m['name']}(余{m['days_away']}天)" for m in report["macro_events"][:3])
        print(f"宏观提醒: {m_str}")
    print("\n--- 下一交易日开盘 MOO 操作清单 ---")
    if not report["next_orders"]:
        print("  (无买卖操作)")
    else:
        for o in report["next_orders"]:
            sh_txt = f"{o['shares']:3d}股 (~${o['est_usd']:,.0f})" if o["shares"] > 0 else o["note"]
            print(
                f"  [{o['tranche']}] {o['action']:4s} {o['symbol']:5s} | 昨收 ${o['ref_close']:7.2f} | "
                f"{sh_txt} | {o['reason']}"
            )
    print("\n--- 纳指100 动量前 6 名（已过滤高波与近期财报）---")
    for idx, c in enumerate(report["top10_ranked"][:6], 1):
        e_txt = f"财报:{c['next_earnings']}" if c.get("next_earnings") else "近期无财报"
        print(f"  #{idx} {c['symbol']:5s} | 得分 {c['score']:+6.1f}% (20d:{c['ret20_pct']:+.1f}%, 60d:{c['ret60_pct']:+.1f}%) | HV20:{c['hv20_pct']:4.0f}% | ${c['close']:,.2f} | {e_txt}")
    if report["earnings_blocked"]:
        print("  [财报护栏拦截]:", ", ".join(f"{x['symbol']}({x['next_earnings']})" for x in report["earnings_blocked"]))
    if report["hv_blocked"]:
        print("  [妖股限速拦截]:", ", ".join(f"{x['symbol']}(HV20={x['hv20_pct']:.0f}%)" for x in report["hv_blocked"]))


def cmd_daily(args: argparse.Namespace) -> int:
    cfg = load_config(ROOT_DIR)
    report = run_daily_cycle(
        ROOT_DIR,
        dry_run=args.dry_run,
        refresh_constituents=args.refresh_list,
    )
    _print_console_summary(report)

    # Save HTML brief locally
    reports_dir = ROOT_DIR / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    bot_name = str(cfg["notify"].get("bot_name", "美股TOP4推荐"))
    html_body = render_html_brief(report, bot_name=bot_name)
    latest_html = reports_dir / "latest_morning_brief.html"
    dated_html = reports_dir / f"brief_{report['trade_date']}.html"
    latest_html.write_text(html_body, encoding="utf-8")
    dated_html.write_text(html_body, encoding="utf-8")
    print(f"\nHTML 早报已生成: {latest_html}")

    if args.notify:
        state = load_state(ROOT_DIR, cfg)
        dedupe = bool(cfg["notify"].get("dedupe_by_trade_date", True))
        if dedupe and (not args.force_notify) and state.get("last_notified_trade_date") == report["trade_date"]:
            print(f"[Notify] 跳过推送：{report['trade_date']} 早报已发送过（加 --force-notify 可强制重发）。")
            return 0
        ok, details = send_all_notifications(ROOT_DIR, cfg["notify"], report, html_body)
        for line in details:
            print(f"[Notify] {line}")
        if ok and not args.dry_run:
            state["last_notified_trade_date"] = report["trade_date"]
            save_state(ROOT_DIR, state)
        return 0 if ok else 1
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    cfg = load_config(ROOT_DIR)
    st = load_state(ROOT_DIR, cfg)
    print(json.dumps({
        "last_trade_date": st["last_trade_date"],
        "last_notified_trade_date": st["last_notified_trade_date"],
        "trading_day_count": st["trading_day_count"],
        "T1": st["tranches"]["T1"],
        "T2": st["tranches"]["T2"],
        "pending_orders_count": len(st.get("pending_orders", [])),
        "total_trades": len(st.get("trade_history", [])),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_reset(_: argparse.Namespace) -> int:
    cfg = load_config(ROOT_DIR)
    st = default_state(cfg)
    save_state(ROOT_DIR, st)
    nav = ROOT_DIR / "data" / "nav_history.csv"
    if nav.exists():
        nav.unlink()
    print(f"已重置实操账本至初始状态（${st['initial_usd']:,.0f}）。")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    start_web_server(ROOT_DIR, host=args.host, port=args.port)
    return 0


def cmd_export_site(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT_DIR / out_dir
    dest = export_static_site(ROOT_DIR, out_dir)
    print(f"静态看板站点已导出至: {dest}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="NDX100-S1 每日自动早报与模拟盘工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_daily = sub.add_parser("daily", help="拉取收盘数据、更新模拟盘并生成明日 MOO 清单")
    p_daily.add_argument("--notify", action="store_true", help="通过邮件/PushPlus发送早报")
    p_daily.add_argument("--force-notify", action="store_true", help="忽略交易日去重，强制发送早报")
    p_daily.add_argument("--dry-run", action="store_true", help="仅演练输出，不修改 state.json")
    p_daily.add_argument("--refresh-list", action="store_true", help="强制刷新官方纳指100成分股名单")
    p_daily.set_defaults(func=cmd_daily)

    p_status = sub.add_parser("status", help="查看当前 T1/T2 账本状态")
    p_status.set_defaults(func=cmd_status)

    p_reset = sub.add_parser("reset", help="重置 $30,000 模拟盘账本")
    p_reset.set_defaults(func=cmd_reset)

    p_web = sub.add_parser("web", help="启动本地 Web 看板服务")
    p_web.add_argument("--host", default="127.0.0.1", help="监听地址")
    p_web.add_argument("--port", type=int, default=8766, help="监听端口")
    p_web.set_defaults(func=cmd_web)

    p_exp = sub.add_parser("export-site", help="导出静态看板站点（用于 GitHub Pages 部署）")
    p_exp.add_argument("--out", default="_site", help="输出目录")
    p_exp.set_defaults(func=cmd_export_site)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
