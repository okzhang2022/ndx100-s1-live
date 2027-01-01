"""NDX_T4_QQQ Daily Live Signal Engine + Persistent $100,000 Paper Ledger + Live Reference Sizer."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from .data_feed import (
    compute_qqq_guard,
    compute_stock_snapshot,
    download_recent_ohlcv,
    fetch_ndx100_constituents,
    fetch_next_earnings_date,
)
from .macro_calendar import get_upcoming_macro_events


def load_config(root_dir: Path) -> dict[str, Any]:
    return yaml.safe_load((root_dir / "config.yaml").read_text(encoding="utf-8"))


def default_state(cfg: dict[str, Any]) -> dict[str, Any]:
    init_usd = float(cfg["portfolio"]["initial_usd"])
    strat_ratio = float(cfg["portfolio"]["strategy_ratio"])
    strat_usd = init_usd * strat_ratio
    reserve_usd = init_usd - strat_usd
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "initial_usd": init_usd,
        "strategy_ratio": strat_ratio,
        "reserve_cash": round(reserve_usd, 2),
        "qqq_start_close": None,
        "last_trade_date": None,
        "last_notified_trade_date": None,
        "trading_day_count": 0,  # Increments by 1 each new US trading day processed
        "tranches": {
            "T1": {"cash": round(strat_usd / 2.0, 2), "positions": {}},
            "T2": {"cash": round(strat_usd / 2.0, 2), "positions": {}},
        },
        # Orders generated at Close[t] to be executed at Open[t+1]
        "pending_orders": [],
        "trade_history": [],
    }


def load_state(root_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    p = root_dir / "data" / "state.json"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        st = default_state(cfg)
        p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        return st
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(root_dir: Path, state: dict[str, Any]) -> None:
    p = root_dir / "data" / "state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _append_nav_row(root_dir: Path, row: dict[str, Any]) -> None:
    nav_path = root_dir / "data" / "nav_history.csv"
    nav_path.parent.mkdir(parents=True, exist_ok=True)
    if nav_path.exists():
        df = pd.read_csv(nav_path)
        df = df[df["trade_date"] != row["trade_date"]]
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    else:
        df = pd.DataFrame([row])
    df = df.sort_values("trade_date")
    df.to_csv(nav_path, index=False)


def _tranche_equity(tranche: dict[str, Any], snaps: dict[str, dict[str, Any]], use_open: bool = False) -> float:
    mv = 0.0
    for sym, pos in tranche["positions"].items():
        snap = snaps.get(sym)
        px = snap["open" if use_open else "close"] if snap else pos["avg_cost"]
        mv += pos["shares"] * px
    return float(tranche["cash"]) + mv


def _settle_pending_orders_on_open(
    state: dict[str, Any],
    snaps: dict[str, dict[str, Any]],
    trade_date: str,
    fee_bps: float,
) -> list[dict[str, Any]]:
    """Execute yesterday's pending MOO orders at today's real Open price in the paper ledger."""
    pending = state.get("pending_orders", [])
    if not pending:
        return []

    fee_rate = fee_bps / 10_000.0
    settled: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []

    # Sells first, then buys (matches exact backtest execution order)
    sells = [o for o in pending if o["action"] == "SELL"]
    buys = [o for o in pending if o["action"] == "BUY"]

    for o in sells:
        tr = state["tranches"][o["tranche"]]
        sym = o["symbol"]
        if sym not in tr["positions"]:
            continue
        snap = snaps.get(sym)
        if not snap or snap["open"] <= 0:
            remaining.append(o)
            continue
        pos = tr["positions"].pop(sym)
        exec_px = float(snap["open"])
        gross = pos["shares"] * exec_px
        exit_fee = gross * fee_rate
        tr["cash"] = round(tr["cash"] + gross - exit_fee, 2)
        net_pnl = (exec_px - pos["avg_cost"]) * pos["shares"] - pos["entry_fee"] - exit_fee
        cost_basis = pos["shares"] * pos["avg_cost"] + pos["entry_fee"]
        net_pct = (net_pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
        rec = {
            "trade_date": trade_date,
            "tranche": o["tranche"],
            "action": "SELL",
            "symbol": sym,
            "shares": pos["shares"],
            "price": round(exec_px, 4),
            "fee_usd": round(exit_fee, 2),
            "net_pnl_usd": round(net_pnl, 2),
            "net_pnl_pct": round(net_pct, 2),
            "reason": o["reason"],
        }
        settled.append(rec)
        state["trade_history"].append(rec)

    for o in buys:
        tr = state["tranches"][o["tranche"]]
        sym = o["symbol"]
        if sym in tr["positions"]:
            continue
        snap = snaps.get(sym)
        if not snap or snap["open"] <= 0:
            continue
        tr_eq = _tranche_equity(tr, snaps, use_open=True)
        target_usd = min(tr_eq * float(o["weight"]), tr["cash"])
        exec_px = float(snap["open"])
        if target_usd < tr_eq * 0.05:
            continue
        qty = int(math.floor(target_usd / (exec_px * (1.0 + fee_rate))))
        if qty <= 0:
            continue
        gross = qty * exec_px
        entry_fee = gross * fee_rate
        tr["cash"] = round(tr["cash"] - gross - entry_fee, 2)
        tr["positions"][sym] = {
            "symbol": sym,
            "shares": qty,
            "avg_cost": round(exec_px, 4),
            "entry_date": trade_date,
            "entry_fee": round(entry_fee, 2),
        }
        rec = {
            "trade_date": trade_date,
            "tranche": o["tranche"],
            "action": "BUY",
            "symbol": sym,
            "shares": qty,
            "price": round(exec_px, 4),
            "fee_usd": round(entry_fee, 2),
            "net_pnl_usd": None,
            "net_pnl_pct": None,
            "reason": o["reason"],
        }
        settled.append(rec)
        state["trade_history"].append(rec)

    state["pending_orders"] = remaining
    return settled


def run_daily_cycle(
    root_dir: Path,
    *,
    dry_run: bool = False,
    refresh_constituents: bool = False,
) -> dict[str, Any]:
    """Run one complete post-close NDX_T4_QQQ evaluation and generate next-morning MOO action plan."""
    cfg = load_config(root_dir)
    state = load_state(root_dir, cfg)
    s_cfg = cfg["strategy"]
    p_cfg = cfg["portfolio"]

    cache_path = root_dir / "data" / "ndx100_cache.json"
    constituents = fetch_ndx100_constituents(cache_path, max_cache_age_days=0 if refresh_constituents else 7)
    name_map = {x["symbol"]: x["name"] for x in constituents}
    universe = [x["symbol"] for x in constituents]

    # Always include currently held symbols (even if recently removed from NDX-100) + QQQ + SGOV
    held_syms = set()
    for tr in state["tranches"].values():
        held_syms.update(tr["positions"].keys())
    all_syms = sorted(set(universe) | held_syms | {s_cfg["market_guard_symbol"], p_cfg["sgov_symbol"]})

    frames = download_recent_ohlcv(all_syms, lookback_days=165)
    qqq_sym = s_cfg["market_guard_symbol"]
    if qqq_sym not in frames or frames[qqq_sym].empty:
        raise RuntimeError(f"Failed to download {qqq_sym} market data")

    qqq_guard = compute_qqq_guard(
        frames[qqq_sym],
        ma_window=int(s_cfg["market_guard_ma"]),
        confirm_days=int(s_cfg["market_guard_confirm_days"]),
    )
    latest_trade_date = qqq_guard["as_of"]
    ref_date = date.fromisoformat(latest_trade_date)

    snaps: dict[str, dict[str, Any]] = {}
    for sym in all_syms:
        if sym in frames:
            snap = compute_stock_snapshot(sym, frames[sym], name=name_map.get(sym, sym))
            if snap:
                snaps[sym] = snap

    is_new_trade_day = state["last_trade_date"] != latest_trade_date
    settled_today: list[dict[str, Any]] = []

    if is_new_trade_day:
        if state["qqq_start_close"] is None:
            state["qqq_start_close"] = qqq_guard["close"]
        settled_today = _settle_pending_orders_on_open(
            state, snaps, latest_trade_date, float(p_cfg["fee_bps"])
        )
        day_index = int(state["trading_day_count"])  # 0 on first day -> T1 enters immediately!
    else:
        day_index = max(0, int(state["trading_day_count"]) - 1)

    # === Rank all eligible NDX-100 candidates ===
    min_dvol = float(s_cfg["min_dollar_vol_20d"])
    max_hv = float(s_cfg["max_hv20_pct"])
    blackout_days = int(s_cfg["earnings_blackout_days"])

    raw_eligible: list[dict[str, Any]] = []
    filtered_out_hv: list[dict[str, Any]] = []

    for sym in universe:
        snap = snaps.get(sym)
        if not snap or snap["as_of"] != latest_trade_date:
            continue
        if snap["dvol20_usd"] is None or snap["dvol20_usd"] < min_dvol:
            continue
        if snap["close"] > snap["ma50"] and snap["close"] > snap["ma20"] and snap["ret20_pct"] > 0:
            if snap["hv20_pct"] is None or snap["hv20_pct"] > max_hv:
                filtered_out_hv.append(snap)
            else:
                raw_eligible.append(snap)

    raw_eligible.sort(key=lambda x: x["score"], reverse=True)
    filtered_out_hv.sort(key=lambda x: x["score"], reverse=True)

    # Check upcoming earnings ONLY for top 15 candidates (fast, ~2 seconds total)
    ranked_candidates: list[dict[str, Any]] = []
    earnings_blocked: list[dict[str, Any]] = []
    for cand in raw_eligible[:15]:
        c_copy = dict(cand)
        e_date, e_days = fetch_next_earnings_date(cand["symbol"], ref_date)
        c_copy["next_earnings"] = e_date
        c_copy["days_to_earnings"] = e_days
        if e_days is not None and 0 <= e_days <= blackout_days:
            c_copy["earnings_blocked"] = True
            earnings_blocked.append(c_copy)
        else:
            c_copy["earnings_blocked"] = False
            ranked_candidates.append(c_copy)
    # Include rest without API call if ever needed
    for cand in raw_eligible[15:]:
        c_copy = dict(cand)
        c_copy["next_earnings"] = None
        c_copy["days_to_earnings"] = None
        c_copy["earnings_blocked"] = False
        ranked_candidates.append(c_copy)

    # === Determine T1 / T2 rebalance schedule ===
    interval = int(s_cfg["rebalance_interval_days"])
    offset = int(s_cfg["stagger_offset_days"])
    top_n = int(s_cfg["top_n"])
    stop_confirm = int(s_cfg["stock_stop_confirm_days"])

    t1_is_rebal = (day_index % interval == 0)
    t2_is_rebal = (day_index >= offset) and ((day_index - offset) % interval == 0)
    t1_days_left = (interval - (day_index % interval)) % interval
    if day_index < offset:
        t2_days_left = offset - day_index
    else:
        t2_days_left = (interval - ((day_index - offset) % interval)) % interval

    top_target_syms = [c["symbol"] for c in ranked_candidates[:top_n]]

    # === Generate next-day MOO orders for T1 and T2 ===
    next_orders: list[dict[str, Any]] = []
    is_bull = qqq_guard["is_bull"]

    for tr_name, is_rebal in [("T1", t1_is_rebal), ("T2", t2_is_rebal)]:
        tr = state["tranches"][tr_name]
        tr_eq = _tranche_equity(tr, snaps, use_open=False)
        to_sell: dict[str, str] = {}

        if not is_bull:
            for sym in tr["positions"]:
                to_sell[sym] = "QQQ 连续2日跌破50日线·清仓转SGOV防守"
        else:
            for sym in tr["positions"]:
                snap = snaps.get(sym)
                if snap and snap["streak_below_ma20"] >= stop_confirm:
                    to_sell[sym] = f"连续{stop_confirm}日跌破20日线止损"
            if is_rebal:
                for sym in tr["positions"]:
                    if sym not in top_target_syms and sym not in to_sell:
                        to_sell[sym] = f"{tr_name} 双周轮动换出（跌出前{top_n}名）"

        for sym, reason in to_sell.items():
            pos = tr["positions"][sym]
            snap = snaps.get(sym)
            ref_px = snap["close"] if snap else pos["avg_cost"]
            next_orders.append({
                "tranche": tr_name,
                "action": "SELL",
                "symbol": sym,
                "name": name_map.get(sym, sym),
                "shares": pos["shares"],
                "ref_close": round(ref_px, 2),
                "est_usd": round(pos["shares"] * ref_px, 2),
                "note": "卖出全部持仓",
                "weight": 0.0,
                "reason": reason,
            })

        if is_rebal and is_bull:
            weight = 0.98 / top_n
            for rank_i, sym in enumerate(top_target_syms, 1):
                if sym in tr["positions"] or sym in to_sell:
                    continue
                snap = snaps[sym]
                ref_px = float(snap["close"])
                est_budget = tr_eq * weight
                est_sh = int(math.floor(est_budget / (ref_px * 1.0008)))
                note = f"需长桥碎股约${est_budget:,.0f}或跳过" if est_sh <= 0 else ""
                next_orders.append({
                    "tranche": tr_name,
                    "action": "BUY",
                    "symbol": sym,
                    "name": name_map.get(sym, sym),
                    "shares": est_sh,
                    "ref_close": round(ref_px, 2),
                    "est_usd": round(est_sh * ref_px, 2) if est_sh > 0 else round(est_budget, 2),
                    "note": note,
                    "weight": round(weight, 4),
                    "reason": f"{tr_name} 双周换仓 · 纳指100动量第{rank_i}名 (得分 {snap['score']:+.1f}%)",
                })

    # === Portfolio Equity & Holdings Snapshot ===
    t1_eq = _tranche_equity(state["tranches"]["T1"], snaps, use_open=False)
    t2_eq = _tranche_equity(state["tranches"]["T2"], snaps, use_open=False)
    total_eq = round(t1_eq + t2_eq + float(state["reserve_cash"]), 2)
    total_cash = round(state["tranches"]["T1"]["cash"] + state["tranches"]["T2"]["cash"] + float(state["reserve_cash"]), 2)
    cum_ret_pct = round((total_eq / float(state["initial_usd"]) - 1.0) * 100.0, 2)
    qqq_bench_eq = round(
        float(state["initial_usd"]) * (qqq_guard["close"] / float(state["qqq_start_close"] or qqq_guard["close"])),
        2,
    )
    qqq_cum_ret_pct = round((qqq_bench_eq / float(state["initial_usd"]) - 1.0) * 100.0, 2)

    holdings_view: list[dict[str, Any]] = []
    for tr_name in ("T1", "T2"):
        for sym, pos in sorted(state["tranches"][tr_name]["positions"].items()):
            snap = snaps.get(sym)
            cur_px = snap["close"] if snap else pos["avg_cost"]
            unrl_pct = (cur_px / pos["avg_cost"] - 1.0) * 100.0
            unrl_usd = (cur_px - pos["avg_cost"]) * pos["shares"] - pos["entry_fee"]
            holdings_view.append({
                "tranche": tr_name,
                "symbol": sym,
                "name": name_map.get(sym, sym),
                "shares": pos["shares"],
                "avg_cost": round(pos["avg_cost"], 2),
                "close": round(cur_px, 2),
                "market_value": round(pos["shares"] * cur_px, 2),
                "unrl_usd": round(unrl_usd, 2),
                "unrl_pct": round(unrl_pct, 2),
                "ma20": round(snap["ma20"], 2) if snap else None,
                "dist_ma20_pct": snap["dist_ma20_pct"] if snap else None,
                "streak_below_ma20": snap["streak_below_ma20"] if snap else 0,
                "entry_date": pos["entry_date"],
            })

    # Compute running paper performance stats (max drawdown, closed trades, win rate, realized PnL)
    nav_path = root_dir / "data" / "nav_history.csv"
    hist_equities: list[float] = []
    if nav_path.exists():
        try:
            ndf = pd.read_csv(nav_path)
            hist_equities = [float(x) for x in ndf.loc[ndf["trade_date"] != latest_trade_date, "total_equity"].tolist()]
        except Exception:
            pass
    hist_equities.append(total_eq)
    peak_eq = max(hist_equities) if hist_equities else total_eq
    cur_dd_pct = round((total_eq / peak_eq - 1.0) * 100.0, 2) if peak_eq > 0 else 0.0
    max_dd_pct = 0.0
    run_peak = float(state["initial_usd"])
    for eq_v in hist_equities:
        run_peak = max(run_peak, eq_v)
        max_dd_pct = min(max_dd_pct, (eq_v / run_peak - 1.0) * 100.0)
    max_dd_pct = round(max_dd_pct, 2)

    closed_sells = [t for t in state.get("trade_history", []) if t.get("action") == "SELL" and t.get("net_pnl_usd") is not None]
    closed_wins = [t for t in closed_sells if float(t["net_pnl_usd"]) > 0]
    closed_count = len(closed_sells)
    win_rate_pct = round(len(closed_wins) / closed_count * 100.0, 1) if closed_count > 0 else 0.0
    realized_pnl_usd = round(sum(float(t["net_pnl_usd"]) for t in closed_sells), 2)
    alpha_vs_qqq_pct = round(cum_ret_pct - qqq_cum_ret_pct, 2)

    if is_new_trade_day and not dry_run:
        state["last_trade_date"] = latest_trade_date
        state["trading_day_count"] = day_index + 1
        state["pending_orders"] = next_orders
        save_state(root_dir, state)
        _append_nav_row(
            root_dir,
            {
                "trade_date": latest_trade_date,
                "total_equity": total_eq,
                "t1_equity": round(t1_eq, 2),
                "t2_equity": round(t2_eq, 2),
                "cash": total_cash,
                "cum_return_pct": cum_ret_pct,
                "qqq_close": qqq_guard["close"],
                "qqq_bench_equity": qqq_bench_eq,
                "qqq_cum_return_pct": qqq_cum_ret_pct,
                "is_bull": is_bull,
                "positions_count": len(holdings_view),
            },
        )

    report_obj = {
        "trade_date": latest_trade_date,
        "is_new_trade_day": is_new_trade_day,
        "dry_run": dry_run,
        "day_index": day_index,
        "constituents_count": len(universe),
        "qqq_guard": qqq_guard,
        "schedule": {
            "t1_is_rebal": t1_is_rebal,
            "t2_is_rebal": t2_is_rebal,
            "t1_days_left": t1_days_left,
            "t2_days_left": t2_days_left,
        },
        "portfolio": {
            "initial_usd": float(state["initial_usd"]),
            "total_equity": total_eq,
            "t1_equity": round(t1_eq, 2),
            "t2_equity": round(t2_eq, 2),
            "total_cash": total_cash,
            "cum_return_pct": cum_ret_pct,
            "qqq_bench_equity": qqq_bench_eq,
            "qqq_cum_return_pct": qqq_cum_ret_pct,
            "alpha_vs_qqq_pct": alpha_vs_qqq_pct,
            "cur_drawdown_pct": cur_dd_pct,
            "max_drawdown_pct": max_dd_pct,
            "closed_trades": closed_count,
            "win_rate_pct": win_rate_pct,
            "realized_pnl_usd": realized_pnl_usd,
        },
        "settled_today": settled_today,
        "next_orders": next_orders,
        "holdings": holdings_view,
        "top10_ranked": ranked_candidates[:10],
        "earnings_blocked": earnings_blocked[:5],
        "hv_blocked": filtered_out_hv[:5],
        "macro_events": get_upcoming_macro_events(date.today(), horizon_days=14),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if not dry_run:
        latest_json = root_dir / "data" / "latest_report.json"
        latest_json.parent.mkdir(parents=True, exist_ok=True)
        latest_json.write_text(json.dumps(report_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return report_obj
