#!/usr/bin/env python3
"""vidpack tuning tool: find better encoder settings with VMAF.

Standalone: the main program never calls this, and this never edits presets.json.
It only reads presets.json for the current base arguments and prints suggestions.

    py -3 app/tools/tuning/tune.py prepare "D:/clip.mp4" --start 10 --duration 20
    py -3 app/tools/tuning/tune.py search  --encoder hevc_nvenc
    py -3 app/tools/tuning/tune.py compare --encoder hevc_nvenc --q 29
    py -3 app/tools/tuning/tune.py list

Needs an FFmpeg with libvmaf (e.g. the gyan.dev "full" build).
VMAF is not reliable on HDR (PQ/HLG) footage: use SDR samples.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from time import monotonic

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SAMPLES = HERE / "samples"
RESULTS = HERE / "results"
EXE = ".exe" if os.name == "nt" else ""
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".mts", ".m2ts", ".mxf"}

# Encoder specs. "preset" = key in presets.json whose args are the baseline.
# Add Intel / AMD later with their own quality flag, e.g.
#   "hevc_qsv": {"base": ["-c:v", "hevc_qsv", "-preset", "veryslow", "-global_quality", "{q}", ...],
#                "qflag": "-global_quality", "range": [18, 40], "family": "qsv"},
ENCODERS = {
    "hevc_nvenc": {"preset": "hevc-gpu", "qflag": "-cq", "range": [18, 45], "family": "nvenc"},
    "av1_nvenc": {"preset": "av1-gpu", "qflag": "-cq", "range": [20, 55], "family": "nvenc"},
    "libx265": {"preset": "hevc-cpu", "qflag": "-crf", "range": [16, 40], "family": "x265"},
    "libsvtav1": {"preset": "av1-cpu", "qflag": "-crf", "range": [20, 55], "family": "svtav1"},
}

# Parameter combinations for `compare`. Each: name -> (families, arg overrides, gop_seconds or None)
VARIANTS = {
    "baseline":          (None, {}, None),
    "spatial-aq":        (["nvenc"], {"-spatial-aq": "1"}, None),
    "temporal-aq":       (["nvenc"], {"-temporal-aq": "1"}, None),
    "spatial+temporal":  (["nvenc"], {"-spatial-aq": "1", "-temporal-aq": "1"}, None),
    "aq-strength-4":     (["nvenc"], {"-spatial-aq": "1", "-aq-strength": "4"}, None),
    "aq-strength-12":    (["nvenc"], {"-spatial-aq": "1", "-aq-strength": "12"}, None),
    "bf4-middle":        (["nvenc"], {"-bf": "4", "-b_ref_mode": "middle"}, None),
    "lookahead-64":      (["nvenc"], {"-rc-lookahead": "64"}, None),
    "gop-4s":            (None, {}, 4),
    "gop-5s":            (None, {}, 5),
}

HDR_NOTE = "VMAF 对 HDR（PQ/HLG）不准，结果只对 SDR 素材有意义"


# ---------------------------------------------------------------- helpers
def die(msg: str):
    print(f"错误：{msg}", file=sys.stderr)
    sys.exit(2)


def run(cmd, **kw):
    kw.setdefault("capture_output", True)
    return subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", **kw)


def find_ffmpeg(ffmpeg_dir: str = ""):
    """--ffmpeg-dir -> settings.local.json / settings.json tools.ffmpeg_dir -> tools/ folder -> PATH."""
    dirs = []
    if ffmpeg_dir:
        dirs.append(Path(ffmpeg_dir))
    for name in ("settings.local.json", "settings.json"):     # local (this computer) first
        try:
            s = json.loads((ROOT / name).read_text(encoding="utf-8-sig"))
            if s.get("tools", {}).get("ffmpeg_dir"):
                dirs.append(Path(s["tools"]["ffmpeg_dir"]))
        except (OSError, json.JSONDecodeError):
            pass
    dirs += [ROOT / "tools", ROOT / "tools" / "ffmpeg" / "bin", ROOT / "tools" / "bin"]
    for d in dirs:
        if (d / f"ffmpeg{EXE}").is_file() and (d / f"ffprobe{EXE}").is_file():
            return str(d / f"ffmpeg{EXE}"), str(d / f"ffprobe{EXE}")
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ff or not fp:
        die("找不到 ffmpeg/ffprobe。用 --ffmpeg-dir 指定，或在 settings.local.json 里设置 tools.ffmpeg_dir。")
    return ff, fp


def check_vmaf(ffmpeg: str):
    out = run([ffmpeg, "-hide_banner", "-filters"]).stdout
    if not re.search(r"^\s*\S+\s+libvmaf\s", out, re.M):
        die("这个 FFmpeg 没有 libvmaf 滤镜。请换用带 libvmaf 的版本，例如 gyan.dev 的 "
            "ffmpeg-release-full（winget install Gyan.FFmpeg），再用 --ffmpeg-dir 指向它的 bin 文件夹。")


def gpu_name() -> str:
    try:
        r = run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], timeout=10)
        name = r.stdout.strip().splitlines()[0]
    except Exception:
        return "NoNVIDIA"
    name = re.sub(r"^(NVIDIA\s+)?(GeForce\s+)?", "", name)
    return re.sub(r"[^A-Za-z0-9]+", "", name) or "GPU"


def load_presets():
    try:
        return json.loads((ROOT / "presets.json").read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        die(f"读不了 presets.json：{e}")


def probe(ffprobe: str, path: Path) -> dict:
    r = run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,pix_fmt,avg_frame_rate,color_transfer:format=duration", "-of", "json", str(path)])
    if r.returncode != 0:
        die(f"ffprobe 读不了 {path}: {r.stderr.strip()}")
    d = json.loads(r.stdout)
    s = d["streams"][0]
    n, _, den = s.get("avg_frame_rate", "30/1").partition("/")
    fps = float(n) / float(den or 1) if float(den or 1) else 30.0
    return {"width": s.get("width"), "height": s.get("height"), "pix_fmt": s.get("pix_fmt"), "fps": fps,
            "transfer": s.get("color_transfer", ""), "duration": float(d.get("format", {}).get("duration", 0) or 0),
            "hdr": s.get("color_transfer") in ("smpte2084", "arib-std-b67")}


def apply_overrides(args, overrides: dict):
    args = list(args)
    for flag, val in overrides.items():
        if flag in args:
            args[args.index(flag) + 1] = val
        else:
            args += [flag, val]
    return args


def base_args(spec: dict, presets: dict):
    if "base" in spec:
        return list(spec["base"])
    p = presets["presets"].get(spec["preset"])
    if not p:
        die(f"presets.json 里没有 {spec['preset']}")
    return list(p["args"])


def build_args(spec, presets, q, fps, overrides=None, gop_seconds=None):
    gop = max(1, round(fps * (gop_seconds or presets.get("gop_seconds", 2))))
    args = [str(a).format(q=q, gop=gop) for a in base_args(spec, presets)]
    return apply_overrides(args, overrides or {})


def supported(ffmpeg: str, args) -> str:
    """'' if the encoder accepts these args, else the error. Tiny lavfi encode."""
    r = run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "lavfi",
             "-i", "testsrc2=s=640x360:r=30:d=0.5", *args, "-f", "null", "-"], timeout=60)
    if r.returncode == 0:
        return ""
    return first_error(r.stderr) or f"exit {r.returncode}"


def first_error(stderr: str) -> str:
    """First FFmpeg error line without the '[enc @ 0x...]' prefix: that is where the cause is."""
    for line in (stderr or "").strip().splitlines():
        line = re.sub(r"^(\[[^\]]*\]\s*)+", "", line).strip()
        if line:
            return line
    return ""


def percentile(values, pct):
    v = sorted(values)
    if not v:
        return 0.0
    k = (len(v) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


class Evaluator:
    def __init__(self, ffmpeg, ffprobe, work: Path, model: str, threads: int, max_seconds: float):
        self.ffmpeg, self.ffprobe, self.work = ffmpeg, ffprobe, work
        self.model, self.threads, self.max_seconds = model, threads, max_seconds

    def encode(self, sample: Path, args, tag: str):
        out = self.work / f"{sample.stem}_{tag}.mp4"
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-noautorotate", "-i", str(sample)]
        if self.max_seconds:
            cmd += ["-t", str(self.max_seconds)]
        cmd += ["-map", "0:v:0", *args, "-an", "-fps_mode", "passthrough", str(out)]
        t0 = monotonic()
        r = run(cmd)
        secs = monotonic() - t0
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "encode failed")
        return out, secs

    def vmaf(self, dist: Path, ref: Path):
        log = f"vmaf_{dist.stem}.json"
        lim = ["-t", str(self.max_seconds)] if self.max_seconds else []
        # Align by frame number, not timestamp: robust against odd timestamps in samples.
        graph = ("[0:v]setpts=N/(FRAME_RATE*TB),format=yuv420p10le[d];"
                 "[1:v]setpts=N/(FRAME_RATE*TB),format=yuv420p10le[r];"
                 f"[d][r]libvmaf=model=version={self.model}:log_fmt=json:log_path={log}:n_threads={self.threads}"
                 ":shortest=1")
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-noautorotate", "-i", str(dist),
               "-noautorotate", *lim, "-i", str(ref), "-lavfi", graph, "-f", "null", "-"]
        r = run(cmd, cwd=self.work)    # relative log path: avoids escaping "C:" in the filter string
        if r.returncode != 0:
            raise RuntimeError("VMAF 失败：" + (r.stderr.strip().splitlines()[-1] if r.stderr.strip() else ""))
        data = json.loads((self.work / log).read_text(encoding="utf-8"))
        frames = [f["metrics"]["vmaf"] for f in data.get("frames", [])]
        mean = data.get("pooled_metrics", {}).get("vmaf", {}).get("mean") or (sum(frames) / len(frames))
        return mean, percentile(frames, 1), len(frames)

    def evaluate(self, sample: Path, info: dict, args, tag: str) -> dict:
        out, secs = self.encode(sample, args, tag)
        mean, low1, n = self.vmaf(out, sample)
        dur = min(self.max_seconds or info["duration"], info["duration"]) or 1
        size = out.stat().st_size
        res = {"sample": sample.name, "size_bytes": size, "kbps": round(size * 8 / dur / 1000),
               "vmaf_mean": round(mean, 2), "vmaf_1pct_low": round(low1, 2), "frames": n,
               "encode_seconds": round(secs, 2), "speed_x": round(dur / secs, 2) if secs else None,
               "encode_fps": round(n / secs, 1) if secs else None, "hdr": info["hdr"]}
        out.unlink(missing_ok=True)
        return res


# ---------------------------------------------------------------- commands
def cmd_prepare(a):
    ffmpeg, ffprobe = find_ffmpeg(a.ffmpeg_dir)
    src = Path(a.source)
    if not src.is_file():
        die(f"找不到 {src}")
    info = probe(ffprobe, src)
    SAMPLES.mkdir(parents=True, exist_ok=True)
    name = a.name or f"{src.stem}_{int(a.start)}s"
    # MP4 keeps B-frame timestamps intact (a stream-copied MKV can lose them, which
    # breaks frame alignment). Fall back to MKV for codecs MP4 cannot hold.
    for ext in (".mp4", ".mkv"):
        out = SAMPLES / f"{name}{ext}"
        r = run([ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-ss", str(a.start),
                 "-i", str(src), "-t", str(a.duration), "-map", "0:v:0", "-c", "copy", "-an",
                 "-avoid_negative_ts", "make_zero", str(out)])
        if r.returncode == 0:
            break
        out.unlink(missing_ok=True)
    else:
        die(r.stderr.strip())
    got = probe(ffprobe, out)
    print(f"已保存 {out}（{got['duration']:.1f} 秒，{got['width']}x{got['height']} {got['pix_fmt']}）")
    if info["hdr"]:
        print(f"注意：这是 HDR 素材（{info['transfer']}）。{HDR_NOTE}。")


def load_samples(a, ffprobe):
    paths = [Path(p) for p in a.samples] if a.samples else \
        sorted(p for p in SAMPLES.glob("*") if p.suffix.lower() in VIDEO_EXTS)
    if not paths:
        die(f"没有样片。先用 prepare 截取 2~3 个 15~20 秒的 SDR 样片到 {SAMPLES}")
    out = []
    for p in paths:
        info = probe(ffprobe, p)
        if info["hdr"]:
            print(f"警告：{p.name} 是 HDR（{info['transfer']}）：{HDR_NOTE}。")
        out.append((p, info))
    return out


def setup(a):
    ffmpeg, ffprobe = find_ffmpeg(a.ffmpeg_dir)
    check_vmaf(ffmpeg)
    if a.encoder not in ENCODERS:
        die(f"未知编码器 {a.encoder}，可选：{', '.join(ENCODERS)}")
    spec = ENCODERS[a.encoder]
    presets = load_presets()
    err = supported(ffmpeg, build_args(spec, presets, spec["range"][0] + 5, 30))
    if err:
        die(f"{a.encoder} 在这台电脑上不能用：{err}")
    samples = load_samples(a, ffprobe)
    work = Path(tempfile.mkdtemp(prefix="vidpack_tune_"))
    ev = Evaluator(ffmpeg, ffprobe, work, a.model, a.threads, a.max_seconds)
    ver = run([ffmpeg, "-hide_banner", "-version"]).stdout.splitlines()[0]
    return ffmpeg, spec, presets, samples, ev, ver


def passes(rows, a):
    return all(r["vmaf_mean"] >= a.target_mean and r["vmaf_1pct_low"] >= a.target_low for r in rows)


def save_results(payload: dict, rows):
    RESULTS.mkdir(parents=True, exist_ok=True)
    base = f"{datetime.now():%Y%m%d}_{gpu_name()}"
    path = RESULTS / f"{base}.json"
    if path.exists():
        path = RESULTS / f"{base}_{datetime.now():%H%M%S}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    cols = ["variant", "q", "sample", "size_bytes", "kbps", "vmaf_mean", "vmaf_1pct_low", "frames",
            "encode_seconds", "speed_x", "encode_fps", "hdr", "pass", "note"]
    with open(path.with_suffix(".csv"), "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"\n结果已保存：{path}\n          {path.with_suffix('.csv')}")


def header(a, mode, spec, samples, ver):
    return {"date": datetime.now().isoformat(timespec="seconds"), "gpu": gpu_name(), "ffmpeg": ver,
            "mode": mode, "encoder": a.encoder, "quality_flag": spec["qflag"], "vmaf_model": a.model,
            "targets": {"vmaf_mean": a.target_mean, "vmaf_1pct_low": a.target_low},
            "max_seconds": a.max_seconds,
            "samples": [{"name": p.name, **i} for p, i in samples],
            "note": HDR_NOTE + "；1% 最低 = 逐帧 VMAF 的第 1 百分位"}


def cmd_search(a):
    ffmpeg, spec, presets, samples, ev, ver = setup(a)
    lo, hi = a.range or spec["range"]
    print(f"二分搜索 {a.encoder} {spec['qflag']} ∈ [{lo}, {hi}]，目标 VMAF 平均 ≥ {a.target_mean}，"
          f"1% 最低 ≥ {a.target_low}，样片 {len(samples)} 个")
    cache, all_rows = {}, []

    def test(q):
        if q not in cache:
            rows = []
            for p, info in samples:
                r = ev.evaluate(p, info, build_args(spec, presets, q, info["fps"]), f"q{q}")
                r.update(variant="search", q=q)
                rows.append(r)
                print(f"  q={q:<3} {p.name:<28} VMAF {r['vmaf_mean']:6.2f} / 1%低 {r['vmaf_1pct_low']:6.2f}  "
                      f"{r['kbps']:>7} kbps  {r['speed_x']}x")
            ok = passes(rows, a)
            for r in rows:
                r["pass"] = ok
            cache[q] = (ok, rows)
            all_rows.extend(rows)
            print(f"  q={q}: {'通过' if ok else '不通过'}")
        return cache[q][0]

    # Largest q (most compression) that still passes on every sample; assumes quality falls as q rises.
    best = None
    if test(lo):
        best = lo
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if test(mid):
                lo, best = mid, mid
            else:
                hi = mid - 1
    payload = header(a, "search", spec, samples, ver)
    payload.update(range=a.range or spec["range"], best_q=best, runs=all_rows)
    save_results(payload, all_rows)
    current = presets["presets"].get(spec.get("preset", ""), {}).get("quality")
    if best is None:
        print(f"\n范围下限 {a.range[0] if a.range else spec['range'][0]} 都达不到目标，建议放宽范围或降低目标。")
        return
    print(f"\n满足目标的最大值：{spec['qflag']} {best}（presets.json 现在是 {current}）")
    print("建议的预设片段（不会自动修改，需要的话手动换进 presets.json）：")
    print(json.dumps({spec.get("preset", a.encoder): {"quality": best}}, indent=2))


def cmd_compare(a):
    ffmpeg, spec, presets, samples, ev, ver = setup(a)
    q = a.q if a.q is not None else presets["presets"].get(spec.get("preset", ""), {}).get("quality", 30)
    names = list(VARIANTS) if a.variants == "all" else [v.strip() for v in a.variants.split(",")]
    print(f"对比 {a.encoder} 在 {spec['qflag']} {q} 下的参数组合，样片 {len(samples)} 个")
    rows, summary = [], []
    for name in names:
        if name not in VARIANTS:
            print(f"  跳过未知组合 {name}")
            continue
        fams, overrides, gop_s = VARIANTS[name]
        if fams and spec["family"] not in fams:
            summary.append({"variant": name, "note": f"不适用于 {a.encoder}"})
            continue
        err = supported(ffmpeg, build_args(spec, presets, q, 30, overrides, gop_s))
        if err:
            summary.append({"variant": name, "note": f"不支持，已跳过：{err}"})
            print(f"  {name:<18} 不支持，已跳过（{err}）")
            continue
        vrows = []
        for p, info in samples:
            r = ev.evaluate(p, info, build_args(spec, presets, q, info["fps"], overrides, gop_s), name)
            r.update(variant=name, q=q)
            vrows.append(r)
        ok = passes(vrows, a)
        for r in vrows:
            r["pass"] = ok
        rows += vrows
        n = len(vrows)
        s = {"variant": name, "size_bytes": sum(r["size_bytes"] for r in vrows),
             "vmaf_mean": round(sum(r["vmaf_mean"] for r in vrows) / n, 2),
             "vmaf_1pct_low": round(min(r["vmaf_1pct_low"] for r in vrows), 2),
             "speed_x": round(sum(r["speed_x"] or 0 for r in vrows) / n, 2), "pass": ok,
             "overrides": overrides, "gop_seconds": gop_s}
        summary.append(s)
        print(f"  {name:<18} 完成")

    base = next((s for s in summary if s["variant"] == "baseline" and "size_bytes" in s), None)
    print(f"\n{'组合':<18}{'体积 MB':>10}{'相对':>8}{'VMAF':>8}{'1%低':>8}{'速度':>8}  达标")
    for s in summary:
        if "size_bytes" not in s:
            print(f"{s['variant']:<18}  {s['note']}")
            continue
        rel = f"{s['size_bytes'] / base['size_bytes'] - 1:+.1%}" if base else ""
        print(f"{s['variant']:<18}{s['size_bytes'] / 2**20:>10.1f}{rel:>8}{s['vmaf_mean']:>8.2f}"
              f"{s['vmaf_1pct_low']:>8.2f}{s['speed_x']:>7.2f}x  {'是' if s['pass'] else '否'}")
    for s in summary:
        if "note" in s:
            rows.append({"variant": s["variant"], "note": s["note"]})
    payload = header(a, "compare", spec, samples, ver)
    payload.update(q=q, summary=summary, runs=rows)
    save_results(payload, rows)

    ok = [s for s in summary if s.get("pass") and "size_bytes" in s]
    if ok and base:
        best = min(ok, key=lambda s: s["size_bytes"] / max(s["vmaf_mean"], 1e-6))
        print(f"\n达标组合里“体积/VMAF”最好的是 {best['variant']}。")
        if best["variant"] != "baseline":
            args = build_args(spec, presets, "{q}", 30, best["overrides"])
            args = ["{gop}" if (i and args[i - 1] == "-g") else x for i, x in enumerate(args)]
            snippet = {spec.get("preset", a.encoder): {"args": args}}
            if best["gop_seconds"]:
                snippet = {"gop_seconds": best["gop_seconds"], **snippet}
            print("建议的预设片段（不会自动修改，需要的话手动换进 presets.json）：")
            print(json.dumps(snippet, ensure_ascii=False))
    elif not ok:
        print("\n没有组合达到目标。")


def cmd_list(a):
    print("编码器：")
    for k, v in ENCODERS.items():
        print(f"  {k:<12} {v['qflag']:<6} 搜索范围 {v['range']}  基于 presets.json 的 {v.get('preset', '自带参数')}")
    print("对比组合：")
    for k, (fams, ov, gop) in VARIANTS.items():
        extra = " ".join(f"{f} {x}" for f, x in ov.items()) or (f"GOP {gop} 秒" if gop else "presets.json 原样")
        print(f"  {k:<18} {extra}" + (f"  （仅 {', '.join(fams)}）" if fams else ""))


def main(argv=None):
    if os.name == "nt":
        for s in (sys.stdout, sys.stderr):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
    ap = argparse.ArgumentParser(description="vidpack 参数调优工具（VMAF）。不会修改 presets.json。")
    ap.add_argument("--ffmpeg-dir", default="", help="带 libvmaf 的 FFmpeg 的 bin 文件夹")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prepare", help="从素材截取样片到 samples/（直接复制流，不重新编码）")
    p.add_argument("source")
    p.add_argument("--start", type=float, default=0, help="起点（秒）")
    p.add_argument("--duration", type=float, default=20, help="长度（秒），建议 15~20")
    p.add_argument("--name", help="样片名")
    p.set_defaults(func=cmd_prepare)

    for name, func, helptext in (("search", cmd_search, "二分搜索满足 VMAF 目标的最大质量值"),
                                 ("compare", cmd_compare, "对比参数组合：体积、VMAF、速度")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--encoder", default="hevc_nvenc", help=f"{', '.join(ENCODERS)}")
        p.add_argument("--samples", nargs="+", help="样片路径（默认 samples/ 里全部）")
        p.add_argument("--target-mean", type=float, default=95.0, help="VMAF 平均目标（默认 95）")
        p.add_argument("--target-low", type=float, default=90.0, help="1%% 最低帧目标（默认 90）")
        p.add_argument("--model", default="vmaf_v0.6.1", help="VMAF 模型（默认 vmaf_v0.6.1）")
        p.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 4) - 2))
        p.add_argument("--max-seconds", type=float, default=0, help="每个样片只用前 N 秒（0 = 全部）")
        if name == "search":
            p.add_argument("--range", type=int, nargs=2, metavar=("MIN", "MAX"), help="搜索范围")
        else:
            p.add_argument("--q", type=int, help="固定质量值（默认 presets.json 里的值）")
            p.add_argument("--variants", default="all", help="逗号分隔的组合名，或 all（见 list）")
        p.set_defaults(func=func)

    p = sub.add_parser("list", help="列出编码器和对比组合")
    p.set_defaults(func=cmd_list)
    a = ap.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
