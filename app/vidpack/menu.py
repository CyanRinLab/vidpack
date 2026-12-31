"""Interactive terminal menu: arrow keys to move, Enter to confirm, Esc to go back.

Only a shell. Rows, choices, texts and conditions all come from vidpack/options.py
(shared with the command line and the GUI); every choice becomes the same command-line
arguments as `py -3 -m vidpack ...`, parsed by cli.build_parser() and handed to the engine.
The last choices are remembered in settings.local.json ("menu" section).

Needs questionary (used by this file alone):
    py -3 -m pip install -r requirements.txt
"""
from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, cli, options
from .app import ORIGIN, Session, check_encoders, resolve_dirs  # noqa: F401  (re-exported for tests)
from .core.config import APP_DIR, ConfigError, load_presets, load_settings, logs_dir, update_local_settings
from .core.events import ERROR, WARNING, LogEvent
from .core.tools import ToolNotFound, find_tools

REQUIREMENTS = APP_DIR / "requirements.txt"
TEST_SECONDS = options.QUICK_TEST_SECONDS
BACK = "__back__"            # returned by any prompt when Esc is pressed
CUSTOM = "__custom__"


# ---------------------------------------------------------------------- pure helpers (unit-tested)
def load_state(settings: Dict[str, Any]) -> Dict[str, Any]:
    return options.load_state(settings)


def build_argv(state: Dict[str, Any], presets: Optional[Dict[str, Any]] = None) -> List[str]:
    """Menu state -> the same arguments `py -3 -m vidpack` takes."""
    return options.to_argv(state, presets or {})


command_line = options.command_line


def text_width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - text_width(s))


def print_table(heads, rows, indent: str = "  "):
    ws = [max(text_width(h), *(text_width(r[i]) for r in rows)) for i, h in enumerate(heads)]
    print(indent + "  ".join(pad(h, ws[i]) for i, h in enumerate(heads)))
    for r in rows:
        print(indent + "  ".join(pad(c, ws[j]) for j, c in enumerate(r)))


# ---------------------------------------------------------------------- prompts
class Ui:
    """questionary wrappers that return BACK on Esc. `io` (input/output) is only set by tests."""

    def __init__(self, questionary_module, **io):
        self.q = questionary_module
        self.io = io
        self.interactive = not io and sys.stdout.isatty()

    def _esc(self, question):
        from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
        kb = KeyBindings()

        @kb.add("escape", eager=True)
        def _(event):
            event.app.exit(result=BACK)
        app = question.application
        app.key_bindings = merge_key_bindings([app.key_bindings, kb])
        return question

    def select(self, message: str, choices: list, default=None, esc_hint: str = "返回"):
        values = [c.value for c in choices if isinstance(c, self.q.Choice) and not c.disabled]
        q = self.q.select(message, choices=choices, default=default if default in values else None,
                          qmark="", instruction=f"（↑↓ 选择，回车确认，Esc {esc_hint}）", **self.io)
        return self._esc(q).unsafe_ask()

    def path(self, message: str, default: str = "", must_exist: bool = True):
        def validate(text: str):
            if not text.strip():
                return True
            p = Path(text.strip().strip('"'))
            if must_exist and not p.is_dir():
                return "找不到这个文件夹"
            if p.exists() and not p.is_dir():
                return "这不是文件夹"
            return True
        q = self.q.path(message, default=default, only_directories=True, validate=validate, qmark="",
                        **self.io)
        r = self._esc(q).unsafe_ask()
        return r if r == BACK else r.strip().strip('"')

    def numbers(self, message: str, default: str, count: int, lo: float, hi: float, whole: bool = False):
        """Ask for `count` numbers separated by spaces, each within lo..hi. Returns a list or BACK."""
        def parse(text):
            return [float(x) for x in text.replace(",", " ").replace("～", " ").replace("~", " ").split()]

        def validate(text):
            try:
                vals = parse(text)
            except ValueError:
                return "请输入数字" + ("，用空格分开" if count > 1 else "")
            if len(vals) != count:
                return f"请输入 {count} 个数字"
            if whole and any(v != int(v) for v in vals):
                return "请输入整数"
            return True if all(lo <= v <= hi for v in vals) else f"数字要在 {lo:g}～{hi:g} 之间"
        q = self.q.text(message, default=default, validate=validate, qmark="", **self.io)
        r = self._esc(q).unsafe_ask()
        return BACK if r in (BACK, None) else parse(r)

    def clear(self):
        if self.interactive:
            os.system("cls" if os.name == "nt" else "clear")

    def pause(self):
        if self.interactive:
            wait_for_key()


class Menu:
    def __init__(self, ui: Ui, settings, presets, tools, encoders, save=update_local_settings):
        self.ui = ui
        self.s = Session(settings, presets, tools, encoders, save=self._guarded(save))
        self.settings, self.presets = self.s.settings, self.s.presets
        self.color = ui.interactive
        self.state, self.notices = self.s.load_state()   # notices: shown once above the top menu

    @staticmethod
    def _guarded(save):
        def wrapped(patch):
            try:
                save(patch)
            except (OSError, ConfigError) as e:
                print(f"（没能保存设置：{e}）")
        return wrapped

    def save(self):
        self.s.save_state(self.state)

    def usable(self, mode: str, codec: str) -> bool:
        return self.s.usable(mode, codec)

    def _fix_codec(self, state=None):
        self.s.fix_codec(self.state if state is None else state)

    def ctx(self, state=None) -> Dict[str, Any]:
        return self.s.context(self.state if state is None else state)

    def summary(self, state=None) -> str:
        return self.s.summary(self.state if state is None else state)

    def _header(self):
        print(f"vidpack {__version__}  ·  输入文件夹里：{self.s.input_count(self.state)}\n")

    # ---- top level
    def run(self) -> int:
        last = "quick"
        while True:
            self.ui.clear()
            self._header()
            for n in self.notices:
                print(self._c(WARNING, "注意：" + n))
            if self.notices:
                print()
                self.notices = []
            Choice = self.ui.q.Choice
            choices = [
                Choice("▶ 快速开始 — 默认设置，预览后开始", value="quick"),
                Choice(f"▶ 按上次设置开始 — {self.summary()}", value="last"),
                Choice(f"  快速测试 — 每个文件只压前 {TEST_SECONDS} 秒；AQ 和自动寻找不用", value="test"),
                Choice("  预测 CQ（不压缩）— 只找出每个视频该用的 CQ，估算压完多大", value="predict"),
                Choice("  定制 — 编码、质量、AQ、CQ 模式、高级", value="custom"),
                Choice("  查看各类素材统计", value="stats"),
                Choice("  处理记录", value="history"),
                Choice("  退出", value="exit")]
            pick = self.ui.select("vidpack", choices, default=last, esc_hint="退出")
            if pick in (BACK, "exit", None):
                return 0
            last = pick
            if pick in ("quick", "last", "test"):
                if self.start(self.run_state(pick), ORIGIN[pick]) == "exit":
                    return 0
            elif pick == "custom":
                if self.custom() == "exit":
                    return 0
            elif pick == "predict":
                if self.predict_menu() == "exit":
                    return 0
            elif pick == "stats":
                self.show_stats()
            else:
                self.show_history()

    def run_state(self, kind: str) -> Dict[str, Any]:
        return self.s.run_state(kind, self.state)

    # ---- 定制
    def custom(self) -> Optional[str]:
        last = "start"
        while True:
            self.ui.clear()
            self._header()
            print(f"当前：{self.summary()}\n")
            ctx = self.ctx()
            rows = []
            for g in options.GROUPS:
                if g.get("own_page"):
                    continue
                if g.get("submenu"):
                    rows.append((f"group:{g['key']}", g["label"] + " ▸", options.text(g.get("summary", ""), self.state, ctx)))
                else:
                    rows += [(f"opt:{o['key']}", o["label"], options.value_text(o, self.state, ctx))
                             for o in options.menu_options(g["key"], self.state)]
            w = max(text_width(r[1]) for r in rows) + 2
            Choice, Sep = self.ui.q.Choice, self.ui.q.Separator
            choices = [Choice("▶ 开始压缩", value="start")]
            choices += [Choice(pad(t, w) + v, value=k) for k, t, v in rows]
            choices += [Sep(" "), Choice("  恢复默认", value="reset"), Choice("  返回", value="back")]
            pick = self.ui.select("定制", choices, default=last, esc_hint="返回")
            if pick in (BACK, "back", None):
                return None
            last = pick
            if pick == "start":
                if self.start(dict(self.state, test_seconds=0), ORIGIN["custom"]) == "exit":
                    return "exit"
            elif pick == "reset":
                self.reset()
            elif pick.startswith("group:"):
                self.group_menu(pick[6:])
            else:
                self.edit(options.BY_KEY[pick[4:]])

    def group_menu(self, key: str):
        g = next(x for x in options.GROUPS if x["key"] == key)
        last = None
        while True:
            self.ui.clear()
            ctx = self.ctx()
            print(f"{g['label']}\n")
            hint = options.text(g.get("help", ""), self.state, ctx)
            if hint:
                print(hint + "\n")
            opts = options.menu_options(key, self.state)
            w = max(text_width(o["label"]) for o in opts) + 2
            Choice = self.ui.q.Choice
            choices = [Choice(pad(o["label"], w) + options.value_text(o, self.state, ctx), value=o["key"])
                       for o in opts] + [Choice("返回", value="back")]
            pick = self.ui.select(g["label"], choices, default=last or opts[0]["key"])
            if pick in (BACK, "back", None):
                return
            last = pick
            self.edit(options.BY_KEY[pick])

    # ---- 预测 CQ
    def predict_menu(self) -> Optional[str]:
        """Input folder + the prediction switches, then preview and run."""
        g = next(x for x in options.GROUPS if x["key"] == "predict")
        last = "start"
        while True:
            self.ui.clear()
            self._header()
            state = self.run_state("predict")
            ctx = self.ctx(state)
            print(f"{g['label']}\n\n{options.text(g['help'], state, ctx)}\n")
            opts = [options.BY_KEY["input"]] + options.menu_options("predict", state)
            w = max(text_width(o["label"]) for o in opts) + 2
            Choice = self.ui.q.Choice
            choices = [Choice("▶ 开始预测", value="start")]
            choices += [Choice(pad(o["label"], w) + options.value_text(o, state, ctx), value=o["key"]) for o in opts]
            choices.append(Choice("  返回", value="back"))
            pick = self.ui.select(g["label"], choices, default=last)
            if pick in (BACK, "back", None):
                return None
            last = pick
            if pick == "start":
                if self.start(state, ORIGIN["predict"]) == "exit":
                    return "exit"
            else:
                self.edit(options.BY_KEY[pick])

    def reset(self):
        Choice = self.ui.q.Choice
        pick = self.ui.select("把定制里的所有设置恢复成默认值？",
                              [Choice("恢复默认", value="yes"), Choice("取消", value="no")], default="no")
        if pick == "yes":
            self.state = self.s.defaults()
            self.save()

    # ---- one generic editor for every option
    def edit(self, opt: Dict[str, Any]):
        ctx, st = self.ctx(), self.state
        title = opt["label"]
        hint = options.text(opt.get("help", ""), st, ctx)
        if opt["type"] == "dir":
            return self._edit_dir(opt, ctx)
        Choice = self.ui.q.Choice
        choices = []
        for c in options.choices_for(opt, st, ctx):
            label = c["label"] + (f" — {c['help']}" if c["help"] else "")
            choices.append(Choice(label, value=c["value"], disabled=self._disabled(opt, c["value"])))
        if choices and opt.get("custom"):
            choices.append(Choice("自定义……", value=CUSTOM))
        cur = st[opt["key"]]
        known = [c.value for c in choices]
        if choices:
            pick = self.ui.select(title + (f"（{hint}）" if hint else ""), choices,
                                  default=cur if cur in known else (CUSTOM if opt.get("custom") else None))
        else:                               # nothing to pick from: ask for the number right away
            pick = CUSTOM
            if hint:
                print(hint + "\n")
        if pick == CUSTOM:
            pick = self._ask_custom(opt, ctx)
        if pick in (BACK, None):
            return
        st[opt["key"]] = pick
        if opt["key"] == "mode":
            self._fix_codec()
        self.save()
        if opt["key"] == "cq_mode" and pick == "manual":
            self.edit(options.BY_KEY["manual_cq"])

    def _disabled(self, opt: Dict[str, Any], value) -> Optional[str]:
        return self.s.disabled_reason(opt["key"], value, self.state)

    def _ask_custom(self, opt: Dict[str, Any], ctx):
        c, st = opt["custom"], self.state
        whole = opt["type"] == "qrel" or opt.get("int")
        base = ctx["base"] if opt["type"] == "qrel" else 0
        scale = c.get("scale", 1)
        unit = c.get("unit", "")
        now = st[opt["key"]]
        r = self.ui.numbers(f"输入{opt['label']}（{c['min']:g}～{c['max']:g}{unit}{'，整数' if whole else ''}）：",
                            "" if now is None else f"{base + now / scale:g}", 1, c["min"], c["max"], whole)
        if r == BACK:
            return BACK
        return int(r[0]) - base if whole else float(r[0] * scale)

    def _edit_dir(self, opt: Dict[str, Any], ctx):
        Choice, key = self.ui.q.Choice, opt["key"]
        default_label = "默认：" + options.text(opt.get("empty_label", ""), dict(self.state, **{key: ""}), ctx)
        choices = [Choice(default_label, value="default"), Choice("输入其他路径……", value="custom")]
        pick = self.ui.select(opt["label"], choices, default="custom" if self.state[key] else "default")
        if pick == "default":
            self.state[key] = ""
            self.save()
        elif pick == "custom":
            p = self.ui.path(f"{opt['label']}（可以粘贴路径，Tab 补全，Esc 返回）：", default=self.state[key],
                             must_exist=opt.get("must_exist", True))
            if p not in (BACK, None):
                self.state[key] = str(Path(p).resolve()) if p else ""
                self.save()

    # ---- statistics and history (tables built by app.Session)
    def show_stats(self):
        self.ui.clear()
        t = self.s.stats_table()
        print(t["title"] + "\n")
        if not t["rows"]:
            print("  " + t["empty"])
        else:
            print_table(t["heads"], t["rows"])
            print()
            if t["suggestions"]:
                print(t["suggestions_title"])
                for line in t["suggestions"]:
                    print("  " + line)
            else:
                print(t["no_suggestions"])
        self.ui.select("", [self.ui.q.Choice("返回", value="back")])

    def show_history(self, limit: int = 30):
        Choice, kind = self.ui.q.Choice, "all"
        while True:
            self.ui.clear()
            t = self.s.history_table(limit, kind)
            print(f"{t['title']}；完整记录：{t['csv']}\n")
            if t["rows"]:
                print_table(t["heads"], t["rows"])
            else:
                print("  " + t["empty"])
            pick = self.ui.select("", [Choice("返回", value="back")] +
                                  [Choice(f"只看：{k['label']}" if k["key"] != "all" else "看全部", value=k["key"])
                                   for k in t["kinds"] if k["key"] != kind])
            if pick in (BACK, "back", None):
                return
            kind = pick

    # ---- preview -> run -> after
    def start(self, state=None, origin: str = "") -> Optional[str]:
        state = self.state if state is None else state
        self.ui.clear()
        print("正在读取视频信息……", flush=True)
        try:
            prep = self.s.prepare(state, origin)
        except (OSError, ValueError, RuntimeError, ConfigError) as e:
            print(self._c(ERROR, f"\n{e}"))
            self.ui.select("", [self.ui.q.Choice("返回主菜单", value="back")])
            return None
        self.ui.clear()
        self.show_preview(prep.preview)
        n = prep.preview["to_encode"]
        Choice = self.ui.q.Choice
        predict = prep.preview["predict"]
        verb = "预测" if predict else "压缩"
        choices = ([Choice(f"▶ 开始{verb}（{n} 个文件）", value="go")] if n else []) + \
                  [Choice("返回" if predict else "返回主菜单", value="back")]
        msg = "确认开始？" if n else f"没有需要{verb}的文件。"
        if self.ui.select(msg, choices, default="go" if n else "back") != "go":
            return None

        renderer = cli.ConsoleRenderer(color=self.color)
        print()
        try:
            summary = self.s.run(prep, renderer)
        except KeyboardInterrupt:
            renderer(LogEvent(WARNING, "已停止。" if predict else "已停止。未完成的文件已删除，下次从这里继续。"))
            summary = None
        except (FileNotFoundError, ValueError, RuntimeError, ConfigError, OSError) as e:
            renderer(LogEvent(ERROR, str(e)))
            summary = None
        if predict:
            return self.after(logs_dir(self.settings) / "predictions", "打开汇总表文件夹")
        out_dir = summary.output_dir if summary else prep.plan.out_dir
        return self.after(out_dir)

    def after(self, out_dir: Path, open_label: str = "打开输出文件夹") -> Optional[str]:
        Choice = self.ui.q.Choice
        while True:
            print()
            choices = [Choice(open_label, value="open"), Choice("回主菜单", value="menu"),
                       Choice("退出", value="exit")]
            pick = self.ui.select("接下来？", choices, default="menu")
            if pick == "open":
                open_folder(out_dir)
                continue
            return "exit" if pick == "exit" else None

    def _c(self, level: str, text: str) -> str:
        return f"{cli.COLORS.get(level, '')}{text}{cli.RESET}" if self.color else text

    def show_preview(self, pv: Dict[str, Any]):
        """Print the preview data built by app.Session.preview."""
        verb = "预测" if pv["predict"] else "压缩"
        print(f"预览（还没有开始{verb}）\n")
        if pv["origin"]:
            print(f"  设置  {pv['origin']}")
        print(f"  输入  {pv['in_dir']}")
        print(f"  输出  {pv['out_dir']}")
        extra = ("   AQ 开" if pv["aq"] else "") + (f"   {pv['test']}" if pv["test"] else "")
        print(f"  编码  {pv['encoder']}   {pv['quality']}{extra}")
        if pv["predict"]:
            print(f"  视频  共 {pv['total']} 个", end="")
        else:
            print(f"  处理  {pv['handling']}")
            print(f"  视频  共 {pv['total']} 个：要压 {pv['to_encode']} 个，跳过 {pv['skipped_count']} 个", end="")
        print(""
              + (f"，无法读取 {pv['failed_count']} 个" if pv["failed_count"] else ""))
        for m in pv["messages"]:
            print("  " + self._c(m["level"], m["text"]))
        rows, heads = pv["rows"], pv["heads"]
        if rows:
            ws = [max(text_width(h), *(text_width(r[i]) for r in rows)) for i, h in enumerate(heads)]
            try:
                cols = os.get_terminal_size().columns
            except OSError:
                cols = 120
            print()
            if sum(ws) + 16 <= cols:
                print("   " + "  ".join(pad(h, ws[i]) for i, h in enumerate(heads)))
                for i, r in enumerate(rows, 1):
                    print(f"{i:>2} " + "  ".join(pad(c, ws[j]) for j, c in enumerate(r)))
            else:
                for i, r in enumerate(rows, 1):
                    print(f"{i:>2} {r[0]}\n     → " + "   ".join(r[1:]))
        sk = pv["skipped"]
        if sk:
            print("\n  跳过（之前已完成）：" + "、".join(sk[:8]) + (f" 等 {len(sk)} 个" if len(sk) > 8 else ""))
        for f in pv["failed"]:
            print("  " + self._c(ERROR, f"无法读取：{f['rel']}（{f['reason']}）"))
        print("\n  等效命令（在 app 文件夹里）：" + pv["command"] + "\n")


def wait_for_key():
    """Keep the double-clicked window open so a message can be read. Skipped without a console."""
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        return
    print("\n按任意键关闭窗口……", end="", flush=True)
    try:
        import msvcrt
        msvcrt.getch()
    except ImportError:
        input()
    print()


def open_folder(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))          # noqa: S606 (opens Explorer)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _missing_questionary() -> int:
    print("菜单需要 Python 包 questionary，还没有安装。请在命令行里运行：\n")
    print(f'    py -3 -m pip install -r "{REQUIREMENTS}"\n')
    print("装好后再双击 vidpack.cmd。不装也可以在 app 文件夹里直接用命令行：py -3 -m vidpack --help")
    wait_for_key()
    return 3


def main(argv=None, **io) -> int:
    cli._prepare_console()
    try:
        import questionary
    except ImportError:
        return _missing_questionary()
    ui = Ui(questionary, **io)
    try:
        settings, presets = load_settings(), load_presets()
        tools = find_tools(settings)
    except (ConfigError, ToolNotFound) as e:
        print(f"{cli.COLORS[ERROR]}{e}{cli.RESET}")
        ui.pause()
        return 2
    print("正在检测编码器……", flush=True)
    encoders = check_encoders(tools, presets)
    try:
        return Menu(ui, settings, presets, tools, encoders).run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
