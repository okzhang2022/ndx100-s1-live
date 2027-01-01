"""Market data, official Nasdaq-100 constituent list, and earnings calendar fetcher."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
from typing import Any
import urllib.request

import numpy as np
import pandas as pd
import yfinance as yf

NASDAQ100_API_URL = "https://api.nasdaq.com/api/quote/list-type/nasdaq100"


def fetch_ndx100_constituents(cache_path: Path, max_cache_age_days: int = 7) -> list[dict[str, str]]:
    """Fetch official live Nasdaq-100 constituents (cached weekly, auto-fallback to cache)."""
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(cached.get("fetched_at", "2000-01-01T00:00:00+00:00"))
            age_days = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 86400.0
            if age_days < max_cache_age_days and len(cached.get("constituents", [])) >= 90:
                return cached["constituents"]
        except Exception:
            pass

    try:
        req = urllib.request.Request(
            NASDAQ100_API_URL,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                "Accept": "application/json",
            },
        )
        raw = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
        rows = raw["data"]["data"]["rows"]
        items: list[dict[str, str]] = []
        seen: set[str] = set()
        for r in rows:
            sym = str(r.get("symbol", "")).strip().replace(".", "-")
            if not re.match(r"^[A-Z]{1,5}(-[A-Z])?$", sym) or sym in seen:
                continue
            seen.add(sym)
            items.append({
                "symbol": sym,
                "name": str(r.get("companyName", sym)).strip(),
            })
        # Avoid holding both Alphabet share classes simultaneously
        if "GOOG" in seen and "GOOGL" in seen:
            items = [x for x in items if x["symbol"] != "GOOG"]
        items.sort(key=lambda x: x["symbol"])
        if len(items) >= 90:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "fetched_at": datetime.now(timezone.utc).isoformat(),
                        "count": len(items),
                        "constituents": items,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            return items
    except Exception as exc:
        if cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("constituents"):
                return cached["constituents"]
        raise RuntimeError(f"Failed to fetch Nasdaq-100 list and no cache exists: {exc}") from exc

    raise RuntimeError("Unexpected empty Nasdaq-100 list")


def download_recent_ohlcv(symbols: list[str], lookback_days: int = 160) -> dict[str, pd.DataFrame]:
    """Batch-download adjusted daily OHLCV for QQQ, SGOV, and all Nasdaq-100 symbols."""
    uniq = sorted(set(symbols))
    end_dt = date.today() + timedelta(days=2)
    start_dt = date.today() - timedelta(days=lookback_days)
    frames: dict[str, pd.DataFrame] = {}

    batch_size = 40
    for i in range(0, len(uniq), batch_size):
        batch = uniq[i : i + batch_size]
        raw = yf.download(
            batch,
            start=start_dt.isoformat(),
            end=end_dt.isoformat(),
            group_by="ticker",
            progress=False,
            auto_adjust=True,
            threads=True,
        )
        if raw is None or raw.empty:
            continue
        for sym in batch:
            try:
                if len(batch) == 1:
                    sub = raw.copy()
                    if isinstance(sub.columns, pd.MultiIndex):
                        sub.columns = [c[0] for c in sub.columns]
                else:
                    if sym not in raw.columns.get_level_values(0):
                        continue
                    sub = raw[sym].copy()
                keep = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in sub.columns]
                sub = sub[keep].dropna(subset=["Open", "High", "Low", "Close"])
                sub.index = pd.to_datetime(sub.index).tz_localize(None)
                sub = sub[~sub.index.duplicated(keep="last")].sort_index()
                if len(sub) >= 20:
                    frames[sym] = sub
            except Exception:
                continue
    return frames


def fetch_next_earnings_date(symbol: str, ref_date: date) -> tuple[str | None, int | None]:
    """Return (next_earnings_iso, calendar_days_away) for a single candidate stock, gracefully handling gaps."""
    try:
        tk = yf.Ticker(symbol)
        cal = tk.calendar
        candidates: list[date] = []
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, list):
                for item in ed:
                    if isinstance(item, datetime):
                        candidates.append(item.date())
                    elif isinstance(item, date):
                        candidates.append(item)
            elif isinstance(ed, datetime):
                candidates.append(ed.date())
            elif isinstance(ed, date):
                candidates.append(ed)
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            for val in cal.values.ravel():
                if isinstance(val, (pd.Timestamp, datetime)):
                    candidates.append(val.date())
                elif isinstance(val, date):
                    candidates.append(val)

        future = sorted(d for d in candidates if d >= ref_date)
        if future:
            nxt = future[0]
            return nxt.isoformat(), (nxt - ref_date).days
    except Exception:
        pass
    return None, None


def compute_stock_snapshot(symbol: str, df: pd.DataFrame, name: str = "") -> dict[str, Any] | None:
    """Compute deterministic EOD technical snapshot for one stock."""
    if df is None or len(df) < 62:
        return None
    close = df["Close"].astype(float)
    open_ = df["Open"].astype(float)
    vol = df["Volume"].astype(float) if "Volume" in df.columns else pd.Series(np.nan, index=df.index)

    c_last = float(close.iloc[-1])
    c_prev = float(close.iloc[-2])
    o_last = float(open_.iloc[-1])
    daily_chg_pct = (c_last / c_prev - 1.0) * 100.0 if c_prev > 0 else 0.0

    ma20_s = close.rolling(20).mean()
    ma50_s = close.rolling(50).mean()
    ma20 = float(ma20_s.iloc[-1])
    ma50 = float(ma50_s.iloc[-1])
    ret20 = (c_last / float(close.iloc[-21]) - 1.0) * 100.0
    ret60 = (c_last / float(close.iloc[-61]) - 1.0) * 100.0
    hv20 = float(close.pct_change().rolling(20).std().iloc[-1] * math.sqrt(252) * 100.0)
    dvol20 = float((close * vol).rolling(20).mean().iloc[-1])

    # Consecutive closes below MA20
    below20 = (close < ma20_s).fillna(False).tolist()
    streak_below_ma20 = 0
    for b in reversed(below20):
        if b:
            streak_below_ma20 += 1
        else:
            break

    dist_ma20_pct = (c_last / ma20 - 1.0) * 100.0 if ma20 > 0 else 0.0
    dist_ma50_pct = (c_last / ma50 - 1.0) * 100.0 if ma50 > 0 else 0.0
    score = 0.5 * ret20 + 0.5 * ret60

    return {
        "symbol": symbol,
        "name": name or symbol,
        "as_of": df.index[-1].strftime("%Y-%m-%d"),
        "open": round(o_last, 4),
        "close": round(c_last, 4),
        "daily_chg_pct": round(daily_chg_pct, 2),
        "ma20": round(ma20, 4),
        "ma50": round(ma50, 4),
        "dist_ma20_pct": round(dist_ma20_pct, 2),
        "dist_ma50_pct": round(dist_ma50_pct, 2),
        "ret20_pct": round(ret20, 2),
        "ret60_pct": round(ret60, 2),
        "score": round(score, 2),
        "hv20_pct": round(hv20, 2) if not math.isnan(hv20) else None,
        "dvol20_usd": round(dvol20, 0) if not math.isnan(dvol20) else None,
        "streak_below_ma20": streak_below_ma20,
    }


def compute_qqq_guard(qqq_df: pd.DataFrame, ma_window: int = 50, confirm_days: int = 2) -> dict[str, Any]:
    """2-day hysteresis state machine on QQQ vs MA50."""
    close = qqq_df["Close"].astype(float)
    ma = close.rolling(ma_window).mean()
    below = (close < ma).fillna(False).tolist()
    above = (close >= ma).fillna(False).tolist()

    is_bull = True
    b_cnt = 0
    a_cnt = 0
    for i in range(len(close)):
        if pd.isna(ma.iloc[i]):
            continue
        b_cnt = b_cnt + 1 if below[i] else 0
        a_cnt = a_cnt + 1 if above[i] else 0
        if is_bull and b_cnt >= confirm_days:
            is_bull = False
        elif (not is_bull) and a_cnt >= confirm_days:
            is_bull = True

    c_last = float(close.iloc[-1])
    c_prev = float(close.iloc[-2]) if len(close) >= 2 else c_last
    ma_last = float(ma.iloc[-1])
    if is_bull:
        status_label = (
            f"🟡 顺风预警（破50日线第{b_cnt}天·连破{confirm_days}日才清仓）"
            if b_cnt > 0
            else "🟢 顺风做多（站稳50日线）"
        )
    else:
        status_label = (
            f"🟠 防守观察（站回50日线第{a_cnt}天·连站{confirm_days}日才恢复）"
            if a_cnt > 0
            else "🔴 防守空仓（连续跌破50日线·转SGOV）"
        )
    return {
        "as_of": qqq_df.index[-1].strftime("%Y-%m-%d"),
        "close": round(c_last, 2),
        "daily_chg_pct": round((c_last / c_prev - 1.0) * 100.0, 2) if c_prev > 0 else 0.0,
        "ma50": round(ma_last, 2),
        "dist_ma50_pct": round((c_last / ma_last - 1.0) * 100.0, 2) if ma_last > 0 else 0.0,
        "below_ma50_streak": b_cnt,
        "above_ma50_streak": a_cnt,
        "is_bull": is_bull,
        "status_label": status_label,
    }
