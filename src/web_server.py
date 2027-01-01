"""Zero-dependency local Web server for 美股TOP4推荐 (NDX100-S1)."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import shutil
import threading
from typing import Any
from urllib.parse import urlparse

import pandas as pd

from .engine import default_state, load_config, load_state, run_daily_cycle, save_state
from .notifier import render_html_brief, send_all_notifications

_RUN_LOCK = threading.Lock()


def build_dashboard_payload(root_dir: Path) -> dict[str, Any]:
    cfg = load_config(root_dir)
    state = load_state(root_dir, cfg)
    latest_path = root_dir / "data" / "latest_report.json"
    if latest_path.exists():
        report = json.loads(latest_path.read_text(encoding="utf-8"))
    else:
        report = run_daily_cycle(root_dir, dry_run=False)

    nav_path = root_dir / "data" / "nav_history.csv"
    nav_rows: list[dict[str, Any]] = []
    if nav_path.exists():
        try:
            df = pd.read_csv(nav_path)
            nav_rows = df.to_dict(orient="records")
        except Exception:
            nav_rows = []

    return {
        "bot_name": cfg["notify"].get("bot_name", "美股TOP4推荐"),
        "exported_at_bj": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M 北京时间"),
        "report": report,
        "nav_history": nav_rows,
        "trade_history": list(reversed(state.get("trade_history", []))),
        "config": {
            "initial_usd": cfg["portfolio"]["initial_usd"],
            "top_n": cfg["strategy"]["top_n"],
            "rebalance_interval_days": cfg["strategy"]["rebalance_interval_days"],
            "stagger_offset_days": cfg["strategy"]["stagger_offset_days"],
            "max_hv20_pct": cfg["strategy"]["max_hv20_pct"],
            "earnings_blackout_days": cfg["strategy"]["earnings_blackout_days"],
        },
    }


def export_static_site(root_dir: Path, out_dir: Path) -> Path:
    """Export a self-contained static site for GitHub Pages."""
    payload = build_dashboard_payload(root_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "static").mkdir(parents=True, exist_ok=True)
    (out_dir / "data").mkdir(parents=True, exist_ok=True)

    shutil.copy2(root_dir / "static" / "index.html", out_dir / "index.html")
    shutil.copy2(root_dir / "static" / "echarts.min.js", out_dir / "static" / "echarts.min.js")
    (out_dir / "data" / "dashboard.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return out_dir


def start_web_server(root_dir: Path, host: str = "127.0.0.1", port: int = 8766) -> None:
    static_dir = root_dir / "static"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not found")
                return
            mime, _ = mimetypes.guess_type(str(path))
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", (mime or "application/octet-stream") + ("; charset=utf-8" if path.suffix in (".html", ".js", ".css") else ""))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            if p == "/" or p == "/index.html":
                self._send_file(static_dir / "index.html")
                return
            if p.startswith("/static/"):
                rel = p[len("/static/"):]
                target = (static_dir / rel).resolve()
                if str(target).startswith(str(static_dir.resolve())):
                    self._send_file(target)
                else:
                    self.send_error(HTTPStatus.FORBIDDEN)
                return
            if p == "/api/dashboard":
                try:
                    self._send_json(build_dashboard_payload(root_dir))
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            if p == "/api/health":
                self._send_json({"ok": True})
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path
            if p == "/api/refresh":
                if not _RUN_LOCK.acquire(blocking=False):
                    self._send_json({"ok": False, "message": "正在刷新中，请稍候几秒"}, status=HTTPStatus.CONFLICT)
                    return
                try:
                    cfg = load_config(root_dir)
                    report = run_daily_cycle(root_dir, dry_run=False)
                    html_body = render_html_brief(report, bot_name=str(cfg["notify"].get("bot_name", "美股TOP4推荐")))
                    (root_dir / "reports").mkdir(parents=True, exist_ok=True)
                    (root_dir / "reports" / "latest_morning_brief.html").write_text(html_body, encoding="utf-8")
                    self._send_json({"ok": True, "data": build_dashboard_payload(root_dir)})
                except Exception as exc:
                    self._send_json({"ok": False, "message": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                finally:
                    _RUN_LOCK.release()
                return

            if p == "/api/notify":
                if not _RUN_LOCK.acquire(blocking=False):
                    self._send_json({"ok": False, "message": "任务正在执行，请稍候"}, status=HTTPStatus.CONFLICT)
                    return
                try:
                    cfg = load_config(root_dir)
                    latest_path = root_dir / "data" / "latest_report.json"
                    report = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else run_daily_cycle(root_dir, dry_run=False)
                    html_body = render_html_brief(report, bot_name=str(cfg["notify"].get("bot_name", "美股TOP4推荐")))
                    ok, details = send_all_notifications(root_dir, cfg["notify"], report, html_body)
                    self._send_json({"ok": ok, "details": details})
                except Exception as exc:
                    self._send_json({"ok": False, "message": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                finally:
                    _RUN_LOCK.release()
                return

            if p == "/api/reset":
                if not _RUN_LOCK.acquire(blocking=False):
                    self._send_json({"ok": False, "message": "任务正在执行，请稍候"}, status=HTTPStatus.CONFLICT)
                    return
                try:
                    cfg = load_config(root_dir)
                    st = default_state(cfg)
                    save_state(root_dir, st)
                    nav = root_dir / "data" / "nav_history.csv"
                    if nav.exists():
                        nav.unlink()
                    run_daily_cycle(root_dir, dry_run=False)
                    self._send_json({"ok": True, "data": build_dashboard_payload(root_dir)})
                except Exception as exc:
                    self._send_json({"ok": False, "message": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                finally:
                    _RUN_LOCK.release()
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"美股TOP4推荐 Web 看板已启动: http://{host}:{port}", flush=True)
    server.serve_forever()
