"""Interactive menu: arrow keys to move, Enter to confirm, Esc to go back.

Only a shell. Every choice is turned into the same command-line arguments as
`py -3 -m vidpack ...`, parsed by cli.build_parser() and handed to the core engine.
The last choices are remembered in settings.local.json ("menu" section).

Needs questionary (the only third-party package, used by this file alone):
    py -3 -m pip install -r requirements.txt
"""
from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, cli
from .core import backends
from .core.config import APP_DIR, ConfigError, default_paths, load_presets, load_settings, update_local_settings
from .core.events import ERROR, WARNING, LogEvent, Reporter
from .core.pipeline import BatchRunner, default_output_dir, scan
from .core.tools import ToolNotFound, find_tools

REQUIREMENTS = APP_DIR / "requirements.txt"
TEST_SECONDS = 20
BACK = "__back__"            # returned by any prompt when Esc is pressed
TYPE_LABEL = {"SDR": "SDR", "HDR": "HDR10", "HLG": "HLG", "DV": "杜比视界", "LOG": "LOG"}

DEFAULT_STATE: Dict[str, Any] = {
    "mode": "gpu", "codec": "hevc", "quality_offset": 0, "test_seconds": 0,
    "discard_larger": False, "redo_changed": False, "input": "", "output": "",
}


# ---------------------------------------------------------------------- pure helpers (unit-tested)
def load_state(settings: Dict[str, Any]) -> Dict[str, Any]:
    state = dict(DEFAULT_STATE)
    state["discard_larger"] = bool(settings.get("output", {}).get("discard_larger", False))
    saved = settings.get("menu", {})
    for k, v in saved.items():
        if k in state and isinstance(v, type(state[k])):
            state[k] = v
    state["mode"] = state["mode"] if state["mode"] in ("gpu", "cpu") else "gpu"
    state["codec"] = state["codec"] if state["codec"] in ("hevc", "av1") else "hevc"
    state["quality_offset"] = max(-3, min(3, int(state["quality_offset"])))
    state["test_seconds"] = TEST_SECONDS if state["test_seconds"] else 0
    return state


def build_argv(state: Dict[str, Any]) -> List[str]:
    """Menu state -> the same arguments `py -3 -m vidpack` takes."""
    argv: List[str] = []
    if state["input"]:
        argv.append(state["input"])
    if state["output"]:
        argv += ["--output", state["output"]]
    argv += ["--mode", state["mode"], "--codec", state["codec"]]
    if state["quality_offset"]:
        argv.append(f"--quality-offset={state['quality_offset']:+d}")
    if state["test_seconds"]:
        argv += ["--test-seconds", str(state["test_seconds"])]
    argv.append("--discard-larger" if state["discard_larger"] else "--keep-larger")
    if state["redo_changed"]:
        argv.append("--redo-changed")
    return argv


def command_line(argv: List[str]) -> str:
    return "py -3 -m vidpack " + subprocess.list2cmdline(argv)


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

    def clear(self):
        if self.interactive:
            os.system("cls" if os.name == "nt" else "clear")

    def pause(self):
        if self.interactive:
            wait_for_key()


# ---------------------------------------------------------------------- the menu
class Menu:
    def __init__(self, ui: Ui, settings, presets, tools, encoders, save=update_local_settings):
        self.ui, self.settings, self.presets, self.tools = ui, settings, presets, tools
        self.encoders = encoders
        self.state = load_state(settings)
        self._save_fn = save
        self._fix_codec()
        self.color = ui.interactive

    # ---- state
    def save(self):
        try:
            self._save_fn({"menu": self.state})
        except (OSError, ConfigError) as e:
            print(f"（没能保存设置：{e}）")

    def usable(self, mode: str, codec: str) -> bool:
        return self.encoders.get((mode, codec)) is None

    def _fix_codec(self):
        """Keep mode/codec on something this computer can run."""
        if not self.usable(self.state["mode"], self.state["codec"]):
            for mode, codec in ((self.state["mode"], "hevc"), (self.state["mode"], "av1"),
                                ("gpu", "hevc"), ("cpu", "hevc"), ("cpu", "av1")):
                if self.usable(mode, codec):
                    self.state["mode"], self.state["codec"] = mode, codec
                    return

    def preset(self, mode=None, codec=None) -> dict:
        key = f"{codec or self.state['codec']}-{mode or self.state['mode']}"
        return self.presets["presets"].get(key, {})

    # ---- labels
    def label_mode(self) -> str:
        return "GPU（NVIDIA NVENC）" if self.state["mode"] == "gpu" else "CPU（x265 / SVT-AV1）"

    def label_codec(self) -> str:
        return "HEVC（H.265）" if self.state["codec"] == "hevc" else "AV1"

    def label_quality(self) -> str:
        off = self.state["quality_offset"]
        p = self.preset()
        q = f"  → {p['label'].format(q=p['quality'] + off)}" if p else ""
        return f"{off:+d}{'（默认）' if off == 0 else ''}{q}"

    def label_dirs(self) -> "tuple[str, str]":
        in_dir, out_dir = resolve_dirs(self.state, self.settings)
        li = f"{in_dir}" + ("" if self.state["input"] else "（默认 input/）")
        lo = f"{out_dir}" + ("" if self.state["output"] else "（默认）")
        return li, lo

    # ---- main loop
    def run(self) -> int:
        last = "start"
        while True:
            self.ui.clear()
            self._header()
            li, lo = self.label_dirs()
            rows = [
                ("mode", "编码方式", self.label_mode()),
                ("codec", "编码格式", self.label_codec()),
                ("quality", "质量偏移", self.label_quality()),
                ("test", "快速测试", f"只压前 {TEST_SECONDS} 秒" if self.state["test_seconds"] else "关"),
                ("larger", "压完比原文件大时", "丢弃" if self.state["discard_larger"] else "保留并警告"),
                ("redo", "改了设置后已完成的文件", "重压" if self.state["redo_changed"] else "跳过"),
                ("input", "输入文件夹", li),
                ("output", "输出文件夹", lo),
            ]
            w = max(text_width(r[1]) for r in rows) + 2
            Choice, Sep = self.ui.q.Choice, self.ui.q.Separator
            choices = [Choice(pad(t, w) + v, value=k) for k, t, v in rows]
            choices += [Sep(" "), Choice("▶ 开始压缩", value="start"), Choice("  退出", value="exit")]
            pick = self.ui.select("vidpack 主菜单", choices, default=last, esc_hint="退出")
            if pick in (BACK, "exit", None):
                return 0
            last = pick
            if pick == "start":
                if self.start() == "exit":
                    return 0
            else:
                getattr(self, f"edit_{pick}")()

    def _header(self):
        in_dir, _ = resolve_dirs(self.state, self.settings)
        try:
            n = len(scan(in_dir)) if in_dir.is_dir() else 0
            found = f"{n} 个视频" if in_dir.is_dir() else "文件夹不存在"
        except OSError:
            found = "无法读取"
        print(f"vidpack {__version__}  ·  输入文件夹里：{found}\n")

    # ---- editors (Esc in any of them = back without change)
    def _set(self, key, value):
        if value != BACK and value is not None:
            self.state[key] = value
            self.save()

    def edit_mode(self):
        Choice = self.ui.q.Choice

        def reason(mode):
            if self.usable(mode, "hevc") or self.usable(mode, "av1"):
                return None
            return "不可用：" + (self.encoders.get((mode, "hevc")) or "")
        choices = [Choice("GPU（NVIDIA NVENC）— 快", value="gpu", disabled=reason("gpu")),
                   Choice("CPU（x265 / SVT-AV1）— 体积最小，但慢很多", value="cpu", disabled=reason("cpu"))]
        self._set("mode", self.ui.select("编码方式", choices, default=self.state["mode"]))
        before = self.state["codec"]
        self._fix_codec()
        if self.state["codec"] != before:
            self.save()

    def edit_codec(self):
        Choice, mode = self.ui.q.Choice, self.state["mode"]

        def reason(codec):
            err = self.encoders.get((mode, codec))
            return None if err is None else f"不可用：{err}"
        choices = [Choice("HEVC（H.265）— 兼容性好，几乎所有设备都能播", value="hevc", disabled=reason("hevc")),
                   Choice("AV1 — 体积更小，较新的设备才能播放", value="av1", disabled=reason("av1"))]
        self._set("codec", self.ui.select(f"编码格式（{self.label_mode()}）", choices, default=self.state["codec"]))

    def edit_quality(self):
        Choice, p = self.ui.q.Choice, self.preset()
        choices = []
        for off in range(-3, 4):
            q = p["label"].format(q=p["quality"] + off) if p else ""
            note = {-3: "最清晰，体积最大", 0: "默认", 3: "最省空间，画质最低"}.get(off, "")
            choices.append(Choice(f"{off:+d}   {pad(q, 18)}{note}", value=off))
        self._set("quality_offset", self.ui.select("质量偏移：越小越清晰、体积越大", choices,
                                                   default=self.state["quality_offset"]))

    def edit_test(self):
        Choice = self.ui.q.Choice
        choices = [Choice("关 — 完整压缩", value=0),
                   Choice(f"只压前 {TEST_SECONDS} 秒 — 先看效果（文件名带 _test{TEST_SECONDS}s，不算完成）",
                          value=TEST_SECONDS)]
        self._set("test_seconds", self.ui.select("快速测试", choices, default=self.state["test_seconds"]))

    def edit_larger(self):
        Choice = self.ui.q.Choice
        choices = [Choice("保留并警告", value=False),
                   Choice("丢弃 — 删除这个输出，记下来以后不再压（原文件不动）", value=True)]
        self._set("discard_larger", self.ui.select("压完比原文件大时", choices,
                                                   default=self.state["discard_larger"]))

    def edit_redo(self):
        Choice = self.ui.q.Choice
        choices = [Choice("跳过 — 已完成的文件不再压", value=False),
                   Choice("重压 — 当时的编码设置和现在不同的，重新压", value=True)]
        self._set("redo_changed", self.ui.select("改了设置后，之前已完成的文件", choices,
                                                 default=self.state["redo_changed"]))

    def _edit_dir(self, key: str, title: str, default_label: str, must_exist: bool):
        Choice = self.ui.q.Choice
        choices = [Choice(default_label, value="default"), Choice("输入其他路径……", value="custom")]
        pick = self.ui.select(title, choices, default="custom" if self.state[key] else "default")
        if pick == "default":
            self._set(key, "")
        elif pick == "custom":
            p = self.ui.path(f"{title}（可以粘贴路径，Tab 补全，Esc 返回）：", default=self.state[key],
                             must_exist=must_exist)
            if p not in (BACK, None):
                self._set(key, str(Path(p).resolve()) if p else "")

    def edit_input(self):
        self._edit_dir("input", "输入文件夹", "默认：项目里的 input/", must_exist=True)

    def edit_output(self):
        self._edit_dir("output", "输出文件夹",
                       "默认：input/ → output/；其他输入文件夹 → 它旁边的 <名>_vidpack", must_exist=False)

    # ---- preview -> run -> after
    def start(self) -> Optional[str]:
        argv = build_argv(self.state)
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
        self.show_preview(plan, argv)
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

    def show_preview(self, plan, argv: List[str]):
        todo, skipped, failed = plan.to_encode, plan.skipped, plan.failed
        print("预览（还没有开始压缩）\n")
        print(f"  输入  {plan.in_dir}")
        print(f"  输出  {plan.out_dir}")
        extra = f"   测试模式：只压前 {self.state['test_seconds']} 秒" if self.state["test_seconds"] else ""
        print(f"  编码  {plan.backend_label} / {plan.preset_key}   质量偏移 {self.state['quality_offset']:+d}{extra}")
        print(f"  视频  共 {plan.total} 个：要压 {len(todo)} 个，跳过 {len(skipped)} 个"
              + (f"，无法读取 {len(failed)} 个" if failed else ""))
        for ev in plan.messages:
            print("  " + self._c(ev.level, ev.message))
        if todo:
            rows = [(it.rel, it.out_rel, TYPE_LABEL.get(it.cls.type, it.cls.type), it.encoder_label)
                    for it in todo]
            heads = ("原文件", "新文件名", "类型", "编码器 / 质量")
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
                    print(f"{i:>2} {r[0]}\n     → {r[1]}   {r[2]}   {r[3]}")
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
