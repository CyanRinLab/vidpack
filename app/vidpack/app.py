"""Application layer shared by the terminal menu and the GUI. Standard library only.

Everything a front end needs that is not drawing: settings and remembered choices,
encoder availability, preview data, running a batch with events and a Stop button,
statistics and history tables, and the option table resolved for the current state.
Each function returns plain data (dicts, lists, strings), so the menu can print it and
the GUI can send it to the page as JSON.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import cli, options
from .core import backends
from .core.config import (default_paths, load_presets, load_settings, logs_dir,
                          update_local_settings)
from .core.events import CancelToken, Event, Reporter
from .core.history import MIN_CLASS_SAMPLES, REC_ENCODE, REC_PREDICT, History
from .core.pipeline import BatchRunner, Plan, default_output_dir, scan
from .core.predict import make_runner
from .core.tools import find_tools

TYPE_LABEL = {"SDR": "SDR", "HDR": "HDR10", "HLG": "HLG", "DV": "杜比视界", "LOG": "LOG"}

# Where the settings of a run come from (first line of the preview).
ORIGIN = {
    "quick": "默认设置（快速开始）",
    "last": "上次的设置（定制里保存的）",
    "test": f"上次的设置（定制里保存的），每个文件只压前 {options.QUICK_TEST_SECONDS} 秒，"
            "AQ 和自动寻找不用（手动指定的 CQ 照用）",
    "custom": "定制里的当前设置",
    "predict": "画质目标、搜索范围和整片校验用定制里保存的设置；总是自动寻找",
}

# Top-level actions, shared by the menu and the GUI navigation.
ACTIONS = [
    {"key": "quick", "label": "快速开始", "help": "默认设置，预览后开始", "start": True},
    {"key": "last", "label": "按上次设置开始", "help": "{summary}", "start": True},
    {"key": "test", "label": "快速测试",
     "help": f"按上次设置，每个文件只压前 {options.QUICK_TEST_SECONDS} 秒；AQ 和自动寻找不用", "start": True},
    {"key": "predict", "label": "预测 CQ（不压缩）", "help": "只找出每个视频该用的 CQ，估算压完多大", "start": True},
    {"key": "custom", "label": "定制", "help": "编码、质量、AQ、CQ 模式、高级"},
    {"key": "stats", "label": "素材统计", "help": "按素材类别统计最佳 CQ 和压缩率"},
    {"key": "history", "label": "处理记录", "help": "最近处理过的文件"},
]

Q_SOURCE = {"auto": "自动", "manual": "手动", "preset": "预设", "short": "预设，短", "hdr": "预设，HDR", "copy": "复制",
            "auto_not_reached": "未达标", "auto_failed": "寻找失败，预设", "predicted": "用预测结果",
            "predicted_not_reached": "用预测结果，未达标"}

# Filters of the history page.
HISTORY_KINDS = [{"key": "all", "label": "全部"}, {"key": REC_ENCODE, "label": "压缩"},
                 {"key": REC_PREDICT, "label": "预测"}]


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


def resolve_dirs(state: Dict[str, Any], settings: Dict[str, Any]) -> Tuple[Path, Path]:
    """Where input / output would go, same rules as the engine."""
    def_in, def_out = default_paths(settings)
    if state["input"]:
        in_dir = Path(state["input"])
        out_dir = Path(state["output"]) if state["output"] else default_output_dir(in_dir, settings)
    else:
        in_dir = def_in
        out_dir = Path(state["output"]) if state["output"] else def_out
    return in_dir, out_dir


@dataclass
class Prepared:
    """A planned run: show `preview`, then call Session.run(prepared)."""
    state: Dict[str, Any]
    argv: List[str]
    runner: BatchRunner
    plan: Plan
    preview: Dict[str, Any]
    cancel: CancelToken = field(default_factory=CancelToken)


class Session:
    def __init__(self, settings=None, presets=None, tools=None, encoders=None, save=update_local_settings):
        self.settings = settings if settings is not None else load_settings()
        self.presets = presets if presets is not None else load_presets()
        self.tools = tools if tools is not None else find_tools(self.settings)
        self._encoders = encoders
        self._save_fn = save

    # ---------------------------------------------------------------- encoders and state
    @property
    def encoders(self) -> Dict[tuple, Optional[str]]:
        if self._encoders is None:
            self._encoders = check_encoders(self.tools, self.presets)
        return self._encoders

    def usable(self, mode: str, codec: str) -> bool:
        return self.encoders.get((mode, codec)) is None

    def fix_codec(self, state: Dict[str, Any]) -> bool:
        """Keep mode/codec on something this computer can run. True if it changed."""
        if self.usable(state["mode"], state["codec"]):
            return False
        for mode, codec in ((state["mode"], "hevc"), (state["mode"], "av1"),
                            ("gpu", "hevc"), ("cpu", "hevc"), ("cpu", "av1")):
            if self.usable(mode, codec):
                state["mode"], state["codec"] = mode, codec
                return True
        return False

    def disabled_reason(self, key: str, value, state: Dict[str, Any]) -> Optional[str]:
        """Why a mode / codec choice cannot be used here (options with "check": "encoder")."""
        if options.BY_KEY[key].get("check") != "encoder":
            return None
        if key == "mode":
            if self.usable(value, "hevc") or self.usable(value, "av1"):
                return None
            return "不可用：" + (self.encoders.get((value, "hevc")) or "")
        err = self.encoders.get((state["mode"], value))
        return None if err is None else f"不可用：{err}"

    def load_state(self) -> Tuple[Dict[str, Any], List[str]]:
        """Remembered choices + notices about values that were reset."""
        notices: List[str] = []
        state = options.load_state(self.settings, notices)
        before = (state["mode"], state["codec"])
        if self.fix_codec(state):
            notices.append(f"上次的编码方式 / 格式（{'/'.join(before)}）这台电脑用不了，"
                           f"已改为 {state['mode']}/{state['codec']}")
        if notices:
            self.save_state(state)
        return state, notices

    def defaults(self) -> Dict[str, Any]:
        state = options.defaults(self.settings)
        self.fix_codec(state)
        return state

    def save_state(self, state: Dict[str, Any]):
        self._save_fn({"menu": options.remembered(state)})

    def run_state(self, kind: str, state: Dict[str, Any]) -> Dict[str, Any]:
        """quick = defaults; last / custom = the given (remembered) state; test = it, first 20 s;
        predict = it, only predicting (always with the automatic search)."""
        if kind == "quick":
            return self.defaults()
        if kind == "predict":
            return dict(state, predict_only=True, cq_mode="auto", test_seconds=0)
        return dict(state, test_seconds=options.QUICK_TEST_SECONDS if kind == "test" else 0)

    # ---------------------------------------------------------------- texts
    def dirs(self, state: Dict[str, Any]) -> Tuple[Path, Path]:
        return resolve_dirs(state, self.settings)

    def context(self, state: Dict[str, Any]) -> Dict[str, Any]:
        return options.context(state, self.presets, self.dirs(state))

    def summary(self, state: Dict[str, Any]) -> str:
        return options.text(options.SUMMARY, state, self.context(state))

    def input_count(self, state: Dict[str, Any]) -> str:
        in_dir, _ = self.dirs(state)
        try:
            return f"{len(scan(in_dir))} 个视频" if in_dir.is_dir() else "文件夹不存在"
        except OSError:
            return "无法读取"

    def schema(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """The option table resolved for `state`: everything the GUI needs to draw the settings."""
        ctx = self.context(state)
        groups = []
        for g in options.GROUPS:
            items = []
            gstate = self.run_state("predict", state) if g["key"] == "predict" else state
            for o in options.OPTIONS:
                if o.get("group") != g["key"] or not o.get("menu", True):
                    continue
                item = {"key": o["key"], "label": o["label"], "type": o["type"],
                        "visible": options.applies(o, gstate), "value": state[o["key"]],
                        "text": options.value_text(o, state, ctx),
                        "help": options.text(o.get("help", ""), state, ctx)}
                if o["type"] != "dir":
                    item["choices"] = [dict(c, disabled=self.disabled_reason(o["key"], c["value"], state))
                                       for c in options.choices_for(o, state, ctx)]
                if o.get("custom"):
                    item["custom"] = dict(o["custom"], base=ctx["base"] if o["type"] == "qrel" else None)
                if o["type"] == "dir":
                    item["empty_label"] = options.text(o.get("empty_label", ""), dict(state, **{o["key"]: ""}), ctx)
                    item["must_exist"] = o.get("must_exist", True)
                items.append(item)
            groups.append({"key": g["key"], "label": g["label"], "submenu": bool(g.get("submenu")),
                           "own_page": bool(g.get("own_page")),
                           "summary": options.text(g.get("summary", ""), state, ctx),
                           "help": options.text(g.get("help", ""), state, ctx), "options": items})
        return {"summary": self.summary(state), "groups": groups, "q_word": ctx["q_word"],
                "actions": [dict(a, help=options.text(a["help"], state, dict(ctx, summary=self.summary(state))))
                            for a in ACTIONS]}

    # ---------------------------------------------------------------- run
    def prepare(self, state: Dict[str, Any], origin: str = "") -> Prepared:
        """Plan a run (reads every video). Raises FileNotFoundError / ValueError / RuntimeError / ConfigError."""
        argv = options.to_argv(state, self.presets)
        opts = cli.options_from_args(cli.build_parser().parse_args(argv))
        cancel = CancelToken()
        runner = make_runner(opts, self.settings, self.presets, self.tools, Reporter(), cancel)
        plan = runner.plan()
        return Prepared(state, argv, runner, plan, self.preview(plan, runner, state, argv, origin), cancel)

    def run(self, prepared: Prepared, on_event: Optional[Callable[[Event], None]] = None):
        """Carry out a prepared run. Call prepared.cancel.cancel() from any thread to stop."""
        if on_event:
            prepared.runner.rep.subscribe(on_event)
        return prepared.runner.run(prepared.plan)

    def preview(self, plan: Plan, runner: BatchRunner, state: Dict[str, Any], argv: List[str],
                origin: str = "") -> Dict[str, Any]:
        todo, skipped, failed = plan.to_encode, plan.skipped, plan.failed
        if runner.auto_on:
            c = runner.auto_cfg
            qdesc = (f"自动寻找 {runner.q_word}：每段 VMAF 平均 ≥ {c['target_mean']:g}，第{c['pct']:g}百分位 ≥ "
                     f"{c['target_p5']:g}，{runner.min_text()}，范围 {c['lo']}～{c['hi']}"
                     + ("，整片校验" if c["full_check"] else ""))
        elif runner.manual_q is not None:
            qdesc = f"手动指定 {runner.q_word} {runner.manual_q}" + ("，压完测一次 VMAF" if runner.opt.measure_vmaf else "")
        else:
            ctx = self.context(state)
            qdesc = f"基准 {ctx['q_word']} {ctx['base']}，偏移 {ctx['offset']:+d} → 实际 {ctx['q_word']} {ctx['actual']}"
        test = (f"测试模式：只压前 {state['test_seconds']} 秒" + ("（预设参数）" if runner.manual_q is None else "")
                if state.get("test_seconds") else "")
        ectx = self.context(options.effective(state))
        predict = runner.opt.predict_only
        if predict:
            heads = ["原文件", "类型", "编码器", "预测方式"]
            rows = [[it.rel, TYPE_LABEL.get(it.cls.type, it.cls.type), runner.enc_name, runner.describe_q(it)]
                    for it in todo]
        else:
            heads = ["原文件", "新文件名", "类型", "编码器", "质量"]
            rows = [[it.rel, it.out_rel, TYPE_LABEL.get(it.cls.type, it.cls.type), runner.enc_name,
                     runner.describe_q(it)] for it in todo]
        return {
            "predict": predict,
            "origin": origin,
            "in_dir": str(plan.in_dir),
            "out_dir": "不生成压缩文件；汇总表存到 logs/predictions/" if predict else str(plan.out_dir),
            "encoder": f"{plan.backend_label} / {plan.preset_key}",
            "quality": qdesc, "aq": bool(runner.aq_applied), "test": test,
            "handling": f"压完更大时{ectx['larger_short']}，源已高效时{ectx['efficient_short']}",
            "total": plan.total, "to_encode": len(todo), "skipped_count": len(skipped), "failed_count": len(failed),
            "messages": [{"level": ev.level, "text": ev.message} for ev in plan.messages],
            "heads": heads, "rows": rows,
            "skipped": [it.rel for it in skipped],
            "failed": [{"rel": it.rel, "reason": "；".join(it.result.notes)} for it in failed],
            "command": options.command_line(argv),
        }

    # ---------------------------------------------------------------- statistics and history
    def history(self) -> History:
        return History(logs_dir(self.settings))

    def stats_table(self) -> Dict[str, Any]:
        h = self.history()
        stats = h.class_stats()
        rows = [[s.class_key, s.preset, "开" if s.aq else "关", str(s.files), str(s.searched),
                 f"{s.mean_q:.1f} ± {s.std_q:.1f}" if s.mean_q is not None else "—",
                 "、".join(f"{k} {n}" for k, n in (("上限", s.top_hits), ("下限", s.bottom_hits)) if n) or "—",
                 f"{s.mean_ratio:.0%}" if s.mean_ratio else "—"] for s in stats]
        ready = [s for s in h.class_merged() if s.searched >= MIN_CLASS_SAMPLES and s.mean_q is not None]
        suggestions = [f"{s.class_key} / {s.preset}：自动寻找过 {s.searched} 个，平均最佳 {s.mean_q:.1f}。"
                       f"自动寻找会参考它选起点；这类素材很多的话，可以考虑把预设改成 {round(s.mean_q)}"
                       + (f"。其中 {s.top_hits} 个撞上限，真正的最佳值可能更高" if s.top_hits else "")
                       + (f"。其中 {s.bottom_hits} 个撞下限，真正的最佳值可能更低" if s.bottom_hits else "")
                       for s in ready]
        return {
            "title": "各类素材统计（来自 logs/vidpack_history.sqlite，测试运行和失败的不算）",
            "heads": ["素材类别（相机 | ISO | 分辨率 | 帧率 | 类型 | 色度）", "预设", "AQ", "文件", "已寻找",
                      "平均最佳 CQ", "撞限", "平均压缩率"],
            "rows": rows,
            "empty": "还没有记录。压缩过视频后这里会按类别汇总。",
            "suggestions": suggestions,
            "suggestions_title": "建议（按素材类别合并 AQ 开 / 关计算；只是建议，不会自动修改 presets.json）：",
            "no_suggestions": f"某一类素材自动寻找过 {MIN_CLASS_SAMPLES} 个以上视频后（AQ 开 / 关合并计算），"
                              "会用它的平均最佳 CQ 作为起点，并在这里给出建议。",
        }

    def history_table(self, limit: int = 30, kind: str = "all") -> Dict[str, Any]:
        """The latest records; kind: a key of HISTORY_KINDS."""
        h = self.history()
        rows = []
        picked = [r for r in h.rows() if kind == "all" or (r.get("record_type") or REC_ENCODE) == kind]
        for r in picked[-limit:][::-1]:
            predicted = r.get("record_type") == REC_PREDICT
            q = "—" if r.get("q_source") == "copy" else \
                f"{r.get('final_q')}（{Q_SOURCE.get(r.get('q_source'), r.get('q_source') or '')}）"
            ratio = f"{r['ratio']:.0%}" if r.get("ratio") else "—"
            if predicted and r.get("est_bytes") and r.get("src_bytes"):
                ratio = f"约 {r['est_bytes'] / r['src_bytes']:.0%}"
            rows.append([str(r.get("processed_at") or "")[:16].replace("T", " "),
                         f"{REC_PREDICT}（{r.get('predict_mode')}）" if predicted else REC_ENCODE,
                         r.get("source") or "", r.get("output") or "—", q, ratio,
                         (r.get("status") or "") + ("（测试）" if r.get("test_seconds") else "")])
        label = next((k["label"] for k in HISTORY_KINDS if k["key"] == kind), kind)
        return {"title": f"处理记录（{label}，最近 {limit} 条，最新的在上面）", "csv": str(h.csv_path),
                "heads": ["处理时间", "记录类型", "原文件", "输出文件", "质量", "压缩率", "状态"], "rows": rows,
                "kinds": HISTORY_KINDS, "kind": kind, "empty": "还没有记录。"}
