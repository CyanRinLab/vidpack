"""Desktop GUI: a pywebview window around app.Session. Only a shell, like the terminal menu.

The page (gui_assets/) is read from disk and handed to the window as one HTML string:
no web server, no network, nothing loaded from outside. The page calls the methods of
`Api` (window.pywebview.api.*); the engine's events come back through `vp.on(kind, data)`.

    py -3 -m vidpack.gui          (vidpack-gui.cmd starts this; the terminal menu is vidpack.cmd)
Needs pywebview (see requirements.txt).
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import __version__, options
from .app import ORIGIN, Prepared, Session
from .core.config import ConfigError
from .core.events import (ST_CHECK, ST_FAILED, ST_LARGER, ST_OK, ST_SKIPPED, FileFinished, FileProgress, FileStarted,
                          LogEvent)
from .core.tools import ToolNotFound

ASSETS = Path(__file__).with_name("gui_assets")
PROGRESS_INTERVAL = 0.25          # seconds between progress updates sent to the page
PUSH_BATCH_DELAY = 0.05           # collect events this long before sending them to the page in one call


def page_html() -> str:
    """index.html with app.css and app.js inlined (the window loads nothing else)."""
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    css = (ASSETS / "app.css").read_text(encoding="utf-8")
    js = (ASSETS / "app.js").read_text(encoding="utf-8")
    return (html.replace('<link rel="stylesheet" href="app.css">', f"<style>\n{css}\n</style>")
                .replace('<script src="app.js"></script>', f"<script>\n{js}\n</script>"))


def _mb(n: int) -> str:
    return f"{n / 2**20:,.1f} MiB"


class Api:
    """Methods the page can call. Every return value is plain JSON data; errors come back as {"error": text}."""

    def __init__(self):
        self._window = None
        self._s: Optional[Session] = None
        self._state: Dict[str, Any] = {}
        self._prep: Optional[Prepared] = None
        self._thread: Optional[threading.Thread] = None
        self._last_progress = 0.0
        # Messages to the page go through a queue and their own thread: evaluate_js waits for the UI
        # thread, and the engine thread must never wait on (or get an exception from) the window.
        self._outbox: "queue.Queue[Optional[tuple]]" = queue.Queue()
        self._pump_thread = threading.Thread(target=self._pump, name="vidpack-gui-push", daemon=True)
        self._pump_thread.start()

    # ---------------------------------------------------------------- helpers (not exposed: leading _)
    def _push(self, kind: str, data: Any):
        """Queue a message for the page. Never blocks, never raises."""
        self._outbox.put((kind, data))

    def _pump(self):
        while True:
            item = self._outbox.get()
            if item is None:
                return
            time.sleep(PUSH_BATCH_DELAY)
            batch, stop = [item], False
            while True:
                try:
                    nxt = self._outbox.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    stop = True
                    break
                batch.append(nxt)
            last_progress = max((i for i, b in enumerate(batch) if b[0] == "progress"), default=-1)
            batch = [b for i, b in enumerate(batch) if b[0] != "progress" or i == last_progress]
            if self._window is not None:
                try:
                    payload = json.dumps(batch, ensure_ascii=False, default=str)
                    self._window.evaluate_js(f"vp.batch({payload})")
                except BaseException as e:          # noqa: BLE001 - a window problem must not stop anything
                    if isinstance(e, SystemExit):
                        raise
                    print(f"vidpack gui: could not update the window: {e!r}", file=sys.stderr)
            if stop:
                return

    def _view(self) -> Dict[str, Any]:
        s, st = self._s, self._state
        in_dir, out_dir = s.dirs(st)
        return {"state": st, "schema": s.schema(st), "input_count": s.input_count(st),
                "in_dir": str(in_dir), "out_dir": str(out_dir), "running": self._running()}

    def _running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _save(self):
        try:
            self._s.save_state(self._state)
        except (OSError, ConfigError) as e:
            self._push("toast", {"level": "warning", "text": f"没能保存设置：{e}"})

    # ---------------------------------------------------------------- start-up
    def init(self) -> Dict[str, Any]:
        try:
            self._s = Session()
            self._state, notices = self._s.load_state()
            view = self._view()          # runs the encoder check once (a second or two)
        except (ConfigError, ToolNotFound, OSError) as e:
            return {"error": str(e)}
        return {"version": __version__, "notices": notices, "view": view}

    # ---------------------------------------------------------------- settings
    def set_option(self, key: str, value: Any) -> Dict[str, Any]:
        opt = options.BY_KEY.get(key)
        if not opt or not opt.get("menu", True):
            return {"error": f"没有这个设置：{key}"}
        if self._running():
            return {"error": "压缩进行中，结束后再改设置"}
        v = options.coerce(opt, value)
        if opt["type"] == "dir" and v:
            p = Path(str(v).strip().strip('"'))
            if opt.get("must_exist", True) and not p.is_dir():
                return {"error": f"找不到这个文件夹：{p}"}
            if p.exists() and not p.is_dir():
                return {"error": f"这不是文件夹：{p}"}
            v = str(p.resolve())
        if not options.valid(opt, v):
            return {"error": f"{opt['label']}：这个值不能用（{value}）"}
        if opt.get("check") == "encoder":
            reason = self._s.disabled_reason(key, v, self._state)
            if reason:
                return {"error": reason}
        self._state[key] = v
        if key == "mode":
            self._s.fix_codec(self._state)
        self._save()
        return self._view()

    def set_custom(self, key: str, numbers: list) -> Dict[str, Any]:
        """A custom number (in the option's display unit; a qrel option takes the absolute CQ / CRF)."""
        opt = options.BY_KEY.get(key)
        c = (opt or {}).get("custom")
        if not c:
            return {"error": f"{key} 没有自定义值"}
        try:
            vals = [float(x) for x in numbers]
        except (TypeError, ValueError):
            return {"error": "请输入数字"}
        if not all(c["min"] <= x <= c["max"] for x in vals):
            return {"error": f"数字要在 {c['min']:g}～{c['max']:g} 之间"}
        if not vals:
            return {"error": "请输入数字"}
        if (opt["type"] == "qrel" or opt.get("int")) and vals[0] != int(vals[0]):
            return {"error": "请输入整数"}
        if opt["type"] == "qrel":
            return self.set_option(key, int(vals[0]) - self._s.context(self._state)["base"])
        return self.set_option(key, vals[0] * c.get("scale", 1))

    def reset(self) -> Dict[str, Any]:
        if self._running():
            return {"error": "压缩进行中，结束后再改设置"}
        self._state = self._s.defaults()
        self._save()
        return self._view()

    def pick_folder(self, key: str) -> Dict[str, Any]:
        import webview
        cur = self._state.get(key) or str(self._s.dirs(self._state)[0 if key == "input" else 1])
        start = cur if Path(cur).is_dir() else ""
        picked = self._window.create_file_dialog(webview.FOLDER_DIALOG, directory=start)
        if not picked:
            return self._view()
        return self.set_option(key, picked[0] if isinstance(picked, (list, tuple)) else picked)

    def _on_drop(self, e: Dict[str, Any]):
        """A folder dropped on the window (DOM drop event; the full path comes from pywebview)."""
        files = (e.get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if not paths:
            return
        target = self._window.evaluate_js("vp.dropTarget || 'input'")
        target = target if target in ("input", "output") else "input"
        p = Path(paths[0])
        if not p.is_dir():
            self._push("toast", {"level": "warning", "text": "请拖入文件夹（不是单个文件）"})
            return
        r = self.set_option(target, str(p))
        if "error" in r:
            self._push("toast", {"level": "error", "text": r["error"]})
        else:
            label = options.BY_KEY[target]["label"]
            self._push("toast", {"level": "success", "text": f"{label}：{p}"})
            self._push("view", r)

    # ---------------------------------------------------------------- preview and run
    def prepare(self, kind: str) -> Dict[str, Any]:
        if self._running():
            return {"error": "上一批还在压缩"}
        if kind not in ORIGIN:
            return {"error": f"未知的开始方式：{kind}"}
        state = self._s.run_state(kind if kind != "custom" else "last", self._state)     # predict: see run_state
        try:
            self._prep = self._s.prepare(state, ORIGIN[kind])
        except (FileNotFoundError, ValueError, RuntimeError, ConfigError, OSError) as e:
            self._prep = None
            return {"error": str(e)}
        return self._prep.preview

    def start(self) -> Dict[str, Any]:
        prep = self._prep
        if prep is None:
            return {"error": "请先预览"}
        if self._running():
            return {"error": "已经在压缩"}
        self._thread = threading.Thread(target=self._run, args=(prep,), daemon=True)
        self._thread.start()
        return {"started": True}

    def stop(self) -> Dict[str, Any]:
        if self._prep is not None and self._running():
            self._prep.cancel.cancel()
            return {"stopping": True}
        return {"stopping": False}

    def _run(self, prep: Prepared):
        summary, error = None, ""
        try:
            summary = self._s.run(prep, self._on_event)
        except KeyboardInterrupt:
            error = ""
        except Exception as e:              # noqa: BLE001 - the page waits for "done", whatever happened
            error = str(e) or type(e).__name__
        self._prep = None
        self._push("done", self._summary(summary, prep, error))

    def _on_event(self, ev):
        if isinstance(ev, FileProgress):
            now = time.monotonic()
            if now - self._last_progress < PROGRESS_INTERVAL and ev.fraction < 1:
                return
            self._last_progress = now
            self._push("progress", {"index": ev.index, "fraction": ev.fraction, "speed": ev.speed,
                                    "fps": ev.fps, "eta": ev.eta_seconds})
        elif isinstance(ev, LogEvent):
            if ev.level != "debug":
                self._push("log", {"level": ev.level, "text": ev.message})
        elif isinstance(ev, FileStarted):
            self._push("file", {"index": ev.index, "total": ev.total, "source": ev.source.name,
                                "output": ev.output.name, "description": ev.description})
        elif isinstance(ev, FileFinished):
            self._push("finished", self._result(ev.result, ev.index))

    @staticmethod
    def _result(r, index: Optional[int] = None) -> Dict[str, Any]:
        q = f"{r.quality}" if r.quality is not None else ""
        return {"index": index, "source": r.rel_source, "output": r.out_name, "status": r.status,
                "in": _mb(r.in_size) if r.in_size else "", "out": _mb(r.out_size) if r.out_size else "",
                "ratio": f"{r.ratio:.0%}" if r.ratio else "", "quality": q, "q_note": r.q_note,
                "seconds": round(r.seconds, 1), "notes": r.notes}

    def _summary(self, s, prep: Prepared, error: str) -> Dict[str, Any]:
        if s is None:
            return {"error": error, "cancelled": not error, "output_dir": str(prep.plan.out_dir), "results": [],
                    "predict": prep.preview["predict"]}
        if s.predict:
            heads, rows = s.table or ([], [])
            return {"error": error, "cancelled": s.cancelled, "predict": True, "results": [],
                    "counts": {"ok": s.count(ST_OK), "skipped": s.count(ST_SKIPPED), "failed": s.count(ST_FAILED)},
                    "heads": heads, "rows": rows, "report": str(s.report or ""),
                    "output_dir": str(s.report.parent) if s.report else ""}
        done = [r for r in s.results if r.status in (ST_OK, ST_LARGER) and r.out_size]
        tin, tout = sum(r.in_size for r in done), sum(r.out_size for r in done)
        n, all_in, all_out = s.totals
        return {"error": error, "cancelled": s.cancelled, "output_dir": str(s.output_dir),
                "counts": {"ok": s.count(ST_OK), "larger": s.count(ST_LARGER), "skipped": s.count(ST_SKIPPED),
                           "failed": s.count(ST_FAILED), "check": s.count(ST_CHECK)},
                "this_run": {"in": _mb(tin), "out": _mb(tout), "saved": _mb(tin - tout),
                             "pct": f"{(1 - tout / tin):.0%}" if tin else ""},
                "all": {"files": n, "in": _mb(all_in), "out": _mb(all_out),
                        "pct": f"{(1 - all_out / all_in):.0%}" if all_in else ""},
                "history_csv": str(s.history_csv or ""), "test": s.test_mode,
                "results": [self._result(r) for r in s.results]}

    # ---------------------------------------------------------------- other pages
    def stats(self) -> Dict[str, Any]:
        return self._s.stats_table()

    def history(self, kind: str = "all") -> Dict[str, Any]:
        return self._s.history_table(100, kind)

    def open_folder(self, path: str) -> Dict[str, Any]:
        p = Path(path)
        if not p.is_dir():
            return {"error": f"文件夹不存在：{p}"}
        if os.name == "nt":
            os.startfile(str(p))          # noqa: S606 (opens Explorer)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(p)])
        return {}

    # ---------------------------------------------------------------- window life cycle
    def _closing(self):
        """Window closed during a run: stop it (FFmpeg is killed, the unfinished file removed)."""
        if self._running() and self._prep is not None:
            self._prep.cancel.cancel()
            self._thread.join(timeout=10)
        self._outbox.put(None)


def main() -> int:
    try:
        import webview
        from webview.dom import DOMEventHandler
    except ImportError:
        _message_box("vidpack", "窗口需要 Python 包 pywebview，请运行：\n  py -3 -m pip install -r app\\requirements.txt\n"
                                "\n不装也可以双击 vidpack.cmd 用终端菜单。")
        return 3
    api = Api()
    window = webview.create_window("vidpack", html=page_html(), js_api=api, width=1180, height=820,
                                   min_size=(920, 640), background_color="#f5f6f8", text_select=True)
    api._window = window
    window.events.closing += api._closing

    def on_start(w):
        w.dom.document.events.drop += DOMEventHandler(api._on_drop, True, True)

    try:
        webview.start(on_start, window, private_mode=True)
    except Exception as e:                      # e.g. no WebView2 runtime
        _message_box("vidpack 无法打开窗口",
                     f"{e}\n\n可以改用终端菜单：双击 vidpack.cmd")
        return 2
    return 0


def _message_box(title: str, text: str):
    """Started with pyw (no console): show errors in a Windows message box."""
    print(f"{title}: {text}", file=sys.stderr)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
        except (OSError, AttributeError):
            pass


if __name__ == "__main__":
    sys.exit(main())
