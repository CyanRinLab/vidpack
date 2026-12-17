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
from .core import backends
from .core.config import (APP_DIR, ConfigError, default_paths, load_presets, load_settings, logs_dir,
                          update_local_settings)
from .core.events import ERROR, WARNING, LogEvent, Reporter
from .core.history import MIN_CLASS_SAMPLES, History
from .core.pipeline import BatchRunner, default_output_dir, scan
from .core.tools import ToolNotFound, find_tools

REQUIREMENTS = APP_DIR / "requirements.txt"
TEST_SECONDS = options.QUICK_TEST_SECONDS
BACK = "__back__"            # returned by any prompt when Esc is pressed
CUSTOM = "__custom__"
ORIGIN = {
    "quick": "默认设置（快速开始）",
    "last": "上次的设置（定制里保存的）",
    "test": f"上次的设置（定制里保存的），每个文件只压前 {options.QUICK_TEST_SECONDS} 秒，固定用预设参数：AQ 和自动寻找不用",
    "custom": "定制里的当前设置",
}
TYPE_LABEL = {"SDR": "SDR", "HDR": "HDR10", "HLG": "HLG", "DV": "杜比视界", "LOG": "LOG"}


# ---------------------------------------------------------------------- pure helpers (unit-tested)
def load_state(settings: Dict[str, Any]) -> Dict[str, Any]:
    return options.load_state(settings)


def build_argv(state: Dict[str, Any], presets: Optional[Dict[str, Any]] = None) -> List[str]:
    """Menu state -> the same arguments `py -3 -m vidpack` takes."""
    return options.to_argv(state, presets or {})


command_line = options.command_line


def resolve_dirs(state: Dict[str, Any], settings: Dict[str, Any]) -> "tuple[Path, Path]":
    """Where input / output would go, same rules as the engine."""
    def_in, def_out = default_paths(settings)
    if state["input"]:
        in_dir = Path(state["input"])
        out_dir = Path(state["output"]) if state["output"] else default_output_dir(in_dir, settings)
    else:
        in_dir = def_in
        out_dir = Path(state["output"]) if state["output"] else def_out
    return in_dir, out_dir


def text_width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, width: int) -> str:
    return s + " " * max(0, width - text_width(s))


def print_table(heads, rows, indent: str = "  "):
    ws = [max(text_width(h), *(text_width(r[i]) for r in rows)) for i, h in enumerate(heads)]
    print(indent + "  ".join(pad(h, ws[i]) for i, h in enumerate(heads)))
    for r in rows:
        print(indent + "  ".join(pad(c, ws[j]) for j, c in enumerate(r)))


def check_encoders(tools, presets) -> Dict[tuple, Optional[str]]:
    """{(mode, codec): None if usable, else the reason}. GPU entries run a 1-second test encode."""
    out: Dict[tuple, Optional[str]] = {}
    for codec in ("hevc", "av1"):
        reasons = []
        for b in backends.GPU_BACKENDS:
            if f"{codec}-{b.key}" not in presets["presets"]:
                reasons.append(f"presets.json 里没有 {codec}-{b.key}")
                continue
            err = b.check(tools, codec)
            if err is None:
                reasons = []
                break
            reasons.append(err)
        out[("gpu", codec)] = "；".join(reasons) if reasons else None
        out[("cpu", codec)] = backends.CPU_BACKEND.check(tools, codec)
    return out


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

    def numbers(self, message: str, default: str, count: int, lo: float, hi: float):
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
        self.ui, self.settings, self.presets, self.tools = ui, settings, presets, tools
        self.encoders = encoders
        self.notices: List[str] = []           # shown once above the top menu
        self.state = options.load_state(settings, self.notices)
        self._save_fn = save
        self.color = ui.interactive
        before = (self.state["mode"], self.state["codec"])
        self._fix_codec()
        if (self.state["mode"], self.state["codec"]) != before:
            self.notices.append(f"上次的编码方式 / 格式（{'/'.join(before)}）这台电脑用不了，"
                                f"已改为 {self.state['mode']}/{self.state['codec']}")
        if self.notices:
            self.save()

    def save(self):
        try:
            self._save_fn({"menu": options.remembered(self.state)})
        except (OSError, ConfigError) as e:
            print(f"（没能保存设置：{e}）")

    def usable(self, mode: str, codec: str) -> bool:
        return self.encoders.get((mode, codec)) is None

    def _fix_codec(self, state=None):
        """Keep mode/codec on something this computer can run."""
        st = self.state if state is None else state
        if not self.usable(st["mode"], st["codec"]):
            for mode, codec in ((st["mode"], "hevc"), (st["mode"], "av1"),
                                ("gpu", "hevc"), ("cpu", "hevc"), ("cpu", "av1")):
                if self.usable(mode, codec):
                    st["mode"], st["codec"] = mode, codec
                    return

    def ctx(self, state=None) -> Dict[str, Any]:
        st = self.state if state is None else state
        return options.context(st, self.presets, resolve_dirs(st, self.settings))

    def summary(self, state=None) -> str:
        st = self.state if state is None else state
        return options.text(options.SUMMARY, st, self.ctx(st))

    def _header(self):
        in_dir, _ = resolve_dirs(self.state, self.settings)
        try:
            n = len(scan(in_dir)) if in_dir.is_dir() else 0
            found = f"{n} 个视频" if in_dir.is_dir() else "文件夹不存在"
        except OSError:
            found = "无法读取"
        print(f"vidpack {__version__}  ·  输入文件夹里：{found}\n")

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
                Choice(f"  快速测试 — 每个文件只压前 {TEST_SECONDS} 秒，固定用预设参数", value="test"),
                Choice("  定制 — 编码、质量、AQ、自动寻找 CQ、高级", value="custom"),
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
            elif pick == "stats":
                self.show_stats()
            else:
                self.show_history()

    def run_state(self, kind: str) -> Dict[str, Any]:
        """quick = defaults; last = the remembered choices; test = remembered choices, first 20 s."""
        if kind == "quick":
            st = options.defaults(self.settings)
            self._fix_codec(st)
            return st
        return dict(self.state, test_seconds=TEST_SECONDS if kind == "test" else 0)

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

    def reset(self):
        Choice = self.ui.q.Choice
        pick = self.ui.select("把定制里的所有设置恢复成默认值？",
                              [Choice("恢复默认", value="yes"), Choice("取消", value="no")], default="no")
        if pick == "yes":
            self.state = options.defaults(self.settings)
            self._fix_codec()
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
        if opt.get("custom"):
            choices.append(Choice("自定义……", value=CUSTOM))
        cur = st[opt["key"]]
        known = [c.value for c in choices]
        pick = self.ui.select(title + (f"（{hint}）" if hint else ""), choices,
                              default=cur if cur in known else (CUSTOM if opt.get("custom") else None))
        if pick == CUSTOM:
            pick = self._ask_custom(opt, ctx)
        if pick in (BACK, None):
            return
        st[opt["key"]] = pick
        if opt["key"] == "mode":
            self._fix_codec()
        self.save()

    def _disabled(self, opt: Dict[str, Any], value) -> Optional[str]:
        if opt.get("check") != "encoder":
            return None
        if opt["key"] == "mode":
            if self.usable(value, "hevc") or self.usable(value, "av1"):
                return None
            return "不可用：" + (self.encoders.get((value, "hevc")) or "")
        err = self.encoders.get((self.state["mode"], value))
        return None if err is None else f"不可用：{err}"

    def _ask_custom(self, opt: Dict[str, Any], ctx):
        c, st = opt["custom"], self.state
        if opt["type"] == "qrange":
            lo, hi = ctx["lo"], ctx["hi"]
            msg = f"输入 {ctx['q_word']} 范围的下限和上限，例如 {ctx['base'] - 5} {ctx['base'] + 7}："
            r = self.ui.numbers(msg, f"{lo} {hi}", 2, c["min"], c["max"])
            return r if r == BACK else sorted([int(r[0]) - ctx["base"], int(r[1]) - ctx["base"]])
        scale = c.get("scale", 1)
        unit = c.get("unit", "")
        r = self.ui.numbers(f"输入{opt['label']}（{c['min']:g}～{c['max']:g}{unit}）：",
                            f"{st[opt['key']] / scale:g}", 1, c["min"], c["max"])
        if r == BACK:
            return BACK
        v = r[0] * scale
        return int(v) if opt.get("int") else float(v)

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

    # ---- statistics and history
    def show_stats(self):
        self.ui.clear()
        h = History(logs_dir(self.settings))
        stats = h.class_stats()
        print("各类素材统计（来自 logs/vidpack_history.sqlite，测试运行和失败的不算）\n")
        if not stats:
            print("  还没有记录。压缩过视频后这里会按类别汇总。")
        else:
            heads = ("素材类别（相机 | ISO | 分辨率 | 帧率 | 类型 | 色度）", "预设", "AQ", "文件", "已寻找",
                     "平均最佳 CQ", "平均压缩率")
            rows = [(s.class_key, s.preset, "开" if s.aq else "关", str(s.files), str(s.searched),
                     f"{s.mean_q:.1f} ± {s.std_q:.1f}" if s.mean_q is not None else "—",
                     f"{s.mean_ratio:.0%}" if s.mean_ratio else "—") for s in stats]
            print_table(heads, rows)
            ready = [s for s in h.class_merged() if s.searched >= MIN_CLASS_SAMPLES and s.mean_q is not None]
            print()
            if ready:
                print("建议（按素材类别合并 AQ 开 / 关计算；只是建议，不会自动修改 presets.json）：")
                for s in ready:
                    print(f"  {s.class_key} / {s.preset}：自动寻找过 {s.searched} 个，平均最佳 {s.mean_q:.1f}。"
                          f"自动寻找会从 {round(s.mean_q)} 开始试；这类素材很多的话，可以考虑把预设改成 {round(s.mean_q)}")
            else:
                print(f"某一类素材自动寻找过 {MIN_CLASS_SAMPLES} 个以上视频后（AQ 开 / 关合并计算），"
                      "会用它的平均最佳 CQ 作为起点，并在这里给出建议。")
        self.ui.select("", [self.ui.q.Choice("返回", value="back")])

    def show_history(self, limit: int = 30):
        self.ui.clear()
        h = History(logs_dir(self.settings))
        rows = h.rows()[-limit:][::-1]
        print(f"处理记录（最近 {limit} 条，最新的在上面；完整记录：{h.csv_path}）\n")
        if not rows:
            print("  还没有记录。")
        else:
            heads = ("处理时间", "原文件", "输出文件", "质量", "压缩率", "状态")
            src = {"auto": "自动", "preset": "预设", "short": "预设，短", "hdr": "预设，HDR", "copy": "复制"}
            table = []
            for r in rows:
                q = "—" if r.get("q_source") == "copy" else f"{r.get('final_q')}（{src.get(r.get('q_source'), r.get('q_source') or '')}）"
                table.append((str(r.get("processed_at") or "")[:16], r.get("source") or "", r.get("output") or "",
                              q, f"{r['ratio']:.0%}" if r.get("ratio") else "—",
                              (r.get("status") or "") + ("（测试）" if r.get("test_seconds") else "")))
            print_table(heads, table)
        self.ui.select("", [self.ui.q.Choice("返回", value="back")])

    # ---- preview -> run -> after
    def start(self, state=None, origin: str = "") -> Optional[str]:
        state = self.state if state is None else state
        argv = build_argv(state, self.presets)
        args = cli.build_parser().parse_args(argv)
        opts = cli.options_from_args(args)
        runner = BatchRunner(opts, self.settings, self.presets, self.tools, Reporter())
        self.ui.clear()
        print("正在读取视频信息……", flush=True)
        try:
            plan = runner.plan()
        except (FileNotFoundError, ValueError, RuntimeError, ConfigError) as e:
            print(self._c(ERROR, f"\n{e}"))
            self.ui.select("", [self.ui.q.Choice("返回主菜单", value="back")])
            return None
        self.ui.clear()
        self.show_preview(plan, argv, runner, state, origin)
        n = len(plan.to_encode)
        Choice = self.ui.q.Choice
        choices = ([Choice(f"▶ 开始压缩（{n} 个文件）", value="go")] if n else []) + \
                  [Choice("返回主菜单", value="back")]
        msg = "确认开始？" if n else "没有需要压缩的文件。"
        if self.ui.select(msg, choices, default="go" if n else "back") != "go":
            return None

        renderer = cli.ConsoleRenderer(color=self.color)
        runner.rep.subscribe(renderer)
        print()
        try:
            summary = runner.run(plan)
        except KeyboardInterrupt:
            renderer(LogEvent(WARNING, "已停止。未完成的文件已删除，下次从这里继续。"))
            summary = None
        except (FileNotFoundError, ValueError, RuntimeError, ConfigError, OSError) as e:
            renderer(LogEvent(ERROR, str(e)))
            summary = None
        out_dir = summary.output_dir if summary else plan.out_dir
        return self.after(out_dir)

    def after(self, out_dir: Path) -> Optional[str]:
        Choice = self.ui.q.Choice
        while True:
            print()
            choices = [Choice("打开输出文件夹", value="open"), Choice("回主菜单", value="menu"),
                       Choice("退出", value="exit")]
            pick = self.ui.select("接下来？", choices, default="menu")
            if pick == "open":
                open_folder(out_dir)
                continue
            return "exit" if pick == "exit" else None

    def _c(self, level: str, text: str) -> str:
        return f"{cli.COLORS.get(level, '')}{text}{cli.RESET}" if self.color else text

    def show_preview(self, plan, argv: List[str], runner=None, state=None, origin: str = ""):
        state = self.state if state is None else state
        todo, skipped, failed = plan.to_encode, plan.skipped, plan.failed
        print("预览（还没有开始压缩）\n")
        if origin:
            print(f"  设置  {origin}")
        print(f"  输入  {plan.in_dir}")
        print(f"  输出  {plan.out_dir}")
        extra = f"   测试模式：只压前 {state['test_seconds']} 秒（预设参数）" if state["test_seconds"] else ""
        if runner is not None and runner.auto_on:
            c = runner.auto_cfg
            qdesc = (f"自动寻找 {runner.q_word}：VMAF 平均 ≥ {c['target_mean']:g}，第{c['pct']:g}百分位 ≥ "
                     f"{c['target_low']:g}，≥ {c['min_seconds'] / 60:g} 分钟，范围 {c['lo']}～{c['hi']}")
        else:
            ctx = self.ctx(state)
            qdesc = f"基准 {ctx['q_word']} {ctx['base']}，偏移 {ctx['offset']:+d} → 实际 {ctx['q_word']} {ctx['actual']}"
        aq = "   AQ 开" if runner is not None and runner.aq_applied else ""
        eff = options.effective(state)
        ectx = self.ctx(eff)
        print(f"  编码  {plan.backend_label} / {plan.preset_key}   {qdesc}{aq}{extra}")
        print(f"  处理  压完更大时{ectx['larger_short']}，源已高效时{ectx['efficient_short']}")
        print(f"  视频  共 {plan.total} 个：要压 {len(todo)} 个，跳过 {len(skipped)} 个"
              + (f"，无法读取 {len(failed)} 个" if failed else ""))
        for ev in plan.messages:
            print("  " + self._c(ev.level, ev.message))
        if todo:
            rows = [(it.rel, it.out_rel, TYPE_LABEL.get(it.cls.type, it.cls.type),
                     runner.enc_name if runner is not None else it.encoder_label,
                     runner.describe_q(it) if runner is not None else "") for it in todo]
            heads = ("原文件", "新文件名", "类型", "编码器", "质量")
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
                    print(f"{i:>2} {r[0]}\n     → {r[1]}   {r[2]}   {r[3]}   {r[4]}")
        if skipped:
            print("\n  跳过（之前已完成）：" + "、".join(it.rel for it in skipped[:8])
                  + (f" 等 {len(skipped)} 个" if len(skipped) > 8 else ""))
        for it in failed:
            print("  " + self._c(ERROR, f"无法读取：{it.rel}（{'；'.join(it.result.notes)}）"))
        print("\n  等效命令（在 app 文件夹里）：" + command_line(argv) + "\n")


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
