#!/usr/bin/env python3
"""
Compress every video in a folder for long-term archiving.
Python version of Compress-Videos.ps1.

Drop videos into the folder that contains this script, then run it
(double-click run_cpu_smallest.cmd or run_gpu_fast.cmd).
Results go to the "Compressed" subfolder. Originals are never changed or deleted.
Files that already have an output are skipped, so it is safe to run again.

Output: MP4, 10-bit, same resolution / frame rate / color tags as the source,
creation time kept, keyframe every ~2 s (smooth seeking in editors).
Encoding settings live in presets.json (quality targets ~VMAF 98):
    hevc-cpu  x265 CRF 26      smallest H.265, slow
    hevc-gpu  NVENC CQ 29      10x+ faster, ~0-15% larger
    av1-cpu   SVT-AV1 CRF 38   ~15% smaller than H.265, needs newer devices
    av1-gpu   NVENC AV1 CQ 35
4:2:2 / 4:4:4 sources get a slightly higher quality.
Audio: every track is decided on its own. AAC/MP3/AC3/EAC3/ALAC/Opus copied,
PCM or other -> AAC 320k.

Examples:
    python compress_videos.py                          # H.265, CPU
    python compress_videos.py --encoder gpu            # H.265, NVIDIA GPU
    python compress_videos.py --codec av1 --test-seconds 20
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from time import monotonic

SCRIPT_DIR = Path(__file__).resolve().parent
VIDEO_EXTS = {'.mp4', '.mov', '.mkv', '.m4v', '.avi', '.mts', '.m2ts', '.mxf', '.wmv', '.webm'}

if os.name == 'nt':
    os.system('')  # turn on ANSI colors in the Windows console

COLORS = {'gray': '\033[37m', 'dark': '\033[90m', 'cyan': '\033[96m', 'green': '\033[92m',
          'yellow': '\033[93m', 'red': '\033[91m'}


class Log:
    """Print to the console and append to a UTF-8 log file."""

    def __init__(self, path: Path):
        self.path = path

    def __call__(self, msg: str = '', color: str = 'gray'):
        print(f"{COLORS.get(color, '')}{msg}\033[0m", flush=True)
        with open(self.path, 'a', encoding='utf-8') as fh:
            fh.write(msg + '\n')


def find_tool(name: str) -> str:
    """Look next to this script first (for a bundled FFmpeg later), then on PATH."""
    exe = name + ('.exe' if os.name == 'nt' else '')
    for cand in (SCRIPT_DIR / exe, SCRIPT_DIR / 'ffmpeg' / 'bin' / exe):
        if cand.is_file():
            return str(cand)
    found = shutil.which(name)
    if not found:
        sys.exit(f'{name} was not found. Install FFmpeg and add its bin folder to PATH.')
    return found


def probe(ffprobe: str, path: Path) -> dict:
    """Read the file header (all streams + container) as JSON."""
    r = subprocess.run([ffprobe, '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or 'ffprobe failed')
    return json.loads(r.stdout)


def parse_rate(text):
    """'30000/1001' -> 29.97, None if unusable."""
    try:
        n, d = (float(x) for x in str(text).split('/'))
        return n / d if n > 0 and d > 0 else None
    except ValueError:
        return None


def to_float(text, default=0.0):
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def set_creation_time(path: Path, timestamp: float):
    """Windows only: copy the creation time (os.utime can only set modified/accessed)."""
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(str(path), 0x100, 0, None, 3, 0x80, None)  # FILE_WRITE_ATTRIBUTES, OPEN_EXISTING
    if handle in (None, wintypes.HANDLE(-1).value):
        return
    ticks = int(timestamp * 10_000_000) + 116444736000000000  # Unix seconds -> FILETIME
    ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
    k32.SetFileTime(handle, ctypes.byref(ft), None, None)
    k32.CloseHandle(handle)


def run_ffmpeg(cmd, expect_dur: float):
    """Run ffmpeg, show a live percentage, return (exit code, error text)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace')
    err_lines = []
    reader = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)
    reader.start()  # read errors in the background so the pipe never fills up
    speed = ''
    try:
        for line in proc.stdout:
            key, _, val = line.strip().partition('=')
            if key == 'speed':
                speed = val
            elif key == 'out_time_us' and val.isdigit() and expect_dur > 0:
                pct = min(100.0, int(val) / 1e6 / expect_dur * 100)
                print(f'\r  {pct:5.1f}%   speed {speed:<8}', end='', flush=True)
        proc.wait()
    except KeyboardInterrupt:
        proc.kill()
        proc.wait()
        raise
    finally:
        print('\r' + ' ' * 40 + '\r', end='', flush=True)
    reader.join(timeout=2)
    return proc.returncode, ''.join(err_lines).strip()


def fmt_time(seconds: float) -> str:
    s = int(seconds)
    return f'{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}'


def main():
    ap = argparse.ArgumentParser(description='Compress every video in a folder for archiving.')
    ap.add_argument('--codec', choices=['hevc', 'av1'], default='hevc')
    ap.add_argument('--encoder', choices=['cpu', 'gpu'], default='cpu')
    ap.add_argument('--quality-offset', type=int, default=0,
                    help='+ = smaller files / lower quality, - = bigger / higher quality')
    ap.add_argument('--test-seconds', type=int, default=0, help='>0: only encode the first N seconds of each file')
    ap.add_argument('--input-dir', type=Path, default=SCRIPT_DIR)
    ap.add_argument('--output-folder-name', default='Compressed')
    ap.add_argument('--presets', type=Path, default=SCRIPT_DIR / 'presets.json')
    ap.add_argument('--overwrite', action='store_true')
    ap.add_argument('--discard-larger', action='store_true',
                    help='delete an output that is not smaller than its source')
    args = ap.parse_args()

    ffmpeg, ffprobe = find_tool('ffmpeg'), find_tool('ffprobe')
    cfg = json.loads(args.presets.read_text(encoding='utf-8'))
    key = f'{args.codec}-{args.encoder}'
    if key not in cfg['presets']:
        sys.exit(f'Preset "{key}" is not in {args.presets}.')
    preset = cfg['presets'][key]
    copy_audio = set(cfg['audio']['copy_codecs'])

    in_dir = args.input_dir.resolve()
    out_dir = in_dir / args.output_folder_name
    out_dir.mkdir(parents=True, exist_ok=True)

    files = sorted((p for p in in_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS),
                   key=lambda p: p.name.lower())

    # Two sources with the same name (clip.mov + clip.mp4) would both become clip.mp4.
    # Only those get the extension added (clip_mov.mp4, clip_mp4.mp4); everything else keeps
    # the old naming, so outputs from the PowerShell version are still recognised.
    stem_count = {}
    for p in files:
        stem_count[p.stem.lower()] = stem_count.get(p.stem.lower(), 0) + 1

    log = Log(out_dir / f'log_{datetime.now():%Y%m%d_%H%M%S}.txt')
    log(f'Folder : {in_dir}')
    log(f'Output : {out_dir}')
    log(f'Mode   : {args.codec.upper()} / {args.encoder.upper()}   '
        f'QualityOffset {args.quality_offset}   TestSeconds {args.test_seconds}')
    log(f'Videos : {len(files)}\n')
    if not files:
        log('No video files found. Put videos in this folder and run again.', 'yellow')
        return 0

    total_in = total_out = 0
    done = skipped = 0
    failed, larger = [], []
    run_start = monotonic()

    for i, f in enumerate(files, 1):
        src_size = f.stat().st_size
        stem = f.stem if stem_count[f.stem.lower()] == 1 else f'{f.stem}_{f.suffix[1:].lower()}'
        suffix = f'_test{args.test_seconds}s' if args.test_seconds > 0 else ''
        out_path = out_dir / f'{stem}{suffix}.mp4'
        tmp_path = out_dir / f'{stem}{suffix}.partial.mp4'
        log(f'[{i}/{len(files)}] {f.name}  ({src_size / 2**20:,.0f} MB)', 'cyan')
        if stem != f.stem:
            log(f'  Another file has the same name, output is {out_path.name}', 'dark')

        if out_path.exists() and not args.overwrite:
            log('  Already done, skipped.', 'dark')
            skipped += 1
            continue

        # ---- Read the header only ----
        try:
            info = probe(ffprobe, f)
        except (RuntimeError, json.JSONDecodeError) as e:
            log(f'  Could not read this file: {e}', 'red')
            failed.append(f.name)
            continue
        streams = info.get('streams', [])
        # First real video stream (not an embedded cover picture)
        v = next((s for s in streams if s.get('codec_type') == 'video'
                  and not s.get('disposition', {}).get('attached_pic')), None)
        audios = [s for s in streams if s.get('codec_type') == 'audio']
        if v is None:
            log('  No video stream, skipped.', 'yellow')
            skipped += 1
            continue
        src_dur = to_float(info.get('format', {}).get('duration'))

        fps = parse_rate(v.get('avg_frame_rate')) or parse_rate(v.get('r_frame_rate')) or 30.0
        gop = max(1, round(fps * cfg.get('gop_seconds', 2)))
        pix_fmt = v.get('pix_fmt', '')
        bonus = preset['bonus_422'] if ('422' in pix_fmt or '444' in pix_fmt) else 0

        # ---- Video encoder (from presets.json) ----
        q = preset['quality'] + bonus + args.quality_offset
        v_args = [a.format(q=q, gop=gop) for a in preset['args']]
        q_desc = preset['label'].format(q=q)

        # Keep the source color description
        color_args = []
        if v.get('color_range') in ('pc', 'tv'):
            color_args += ['-color_range', v['color_range']]
        for src_key, opt in (('color_primaries', '-color_primaries'), ('color_transfer', '-color_trc'),
                             ('color_space', '-colorspace')):
            val = v.get(src_key)
            if val and val != 'unknown':
                color_args += [opt, val]

        # HDR warnings: the tags above are kept, but some HDR extras may not survive.
        side_data = ' '.join(d.get('side_data_type', '') for d in v.get('side_data_list', []))
        if 'DOVI' in side_data:
            log('  NOTE: Dolby Vision source. The Dolby Vision layer is not kept; check the result.', 'yellow')
        elif v.get('color_transfer') == 'smpte2084':
            log('  NOTE: HDR10 source. Mastering metadata may not carry over; check on an HDR screen.', 'yellow')

        # ---- Audio: each track decided on its own ----
        a_args, a_desc = [], []
        for n, s in enumerate(audios):
            name = s.get('codec_name', 'unknown')
            if name in copy_audio:
                a_args += [f'-c:a:{n}', 'copy']
                a_desc.append(f'{name} (copied)')
            else:
                a_args += [f'-c:a:{n}', cfg['audio']['fallback_codec'],
                           f'-b:a:{n}', cfg['audio']['fallback_bitrate']]
                a_desc.append(f"{name} -> {cfg['audio']['fallback_codec'].upper()} {cfg['audio']['fallback_bitrate']}")
        log(f"  Source {v.get('codec_name')} {pix_fmt} {fps:.2f}fps  ->  {q_desc}, "
            f"audio {', '.join(a_desc) or 'none'}")

        expect = min(args.test_seconds, src_dur) if args.test_seconds > 0 and src_dur > 0 else src_dur
        cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostats', '-progress', 'pipe:1', '-y',
               '-i', str(f)]
        if args.test_seconds > 0:
            cmd += ['-t', str(args.test_seconds)]
        cmd += ['-map', f"0:{v['index']}", '-map', '0:a?'] + v_args + color_args + a_args
        cmd += ['-map_metadata', '0', '-movflags', '+faststart+use_metadata_tags', str(tmp_path)]

        start = monotonic()
        success = False
        interrupted = False
        try:
            code, err = run_ffmpeg(cmd, expect)
            success = code == 0 and tmp_path.exists()
        except KeyboardInterrupt:
            interrupted = True
        finally:
            # Also runs on Ctrl+C: never leave a half-written file behind
            if not success and tmp_path.exists():
                tmp_path.unlink()
        if interrupted:
            log('  Stopped by Ctrl+C. The unfinished file was removed.', 'yellow')
            break
        if not success:
            log(f'  FAILED (ffmpeg exit code {code})', 'red')
            if err:
                log('  ' + err.splitlines()[-1], 'red')
            failed.append(f.name)
            continue

        tmp_path.replace(out_path)
        st = f.stat()
        os.utime(out_path, (st.st_atime, st.st_mtime))
        set_creation_time(out_path, getattr(st, 'st_birthtime', st.st_ctime))

        # Sanity check: duration should match the source
        out_dur = to_float(subprocess.run(
            [ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(out_path)],
            capture_output=True, text=True).stdout.strip())
        if expect > 0 and abs(out_dur - expect) > 1.5:
            log(f'  WARNING: duration {out_dur:.1f}s, expected {expect:.1f}s. Check this file.', 'yellow')

        out_size = out_path.stat().st_size
        in_size = src_size
        if args.test_seconds > 0 and src_dur > args.test_seconds:
            in_size = int(src_size * args.test_seconds / src_dur)
        ratio = out_size / in_size if in_size else 0
        note = ' of the same segment' if args.test_seconds > 0 else ''
        log(f'  Done in {fmt_time(monotonic() - start)}: {in_size / 2**20:,.1f} MB -> '
            f'{out_size / 2**20:,.1f} MB ({ratio:.0%}{note})', 'green')

        # Compressed file is not smaller than the original
        if out_size >= in_size:
            larger.append(f.name)
            if args.discard_larger and args.test_seconds == 0:
                out_path.unlink()
                log('  Output is not smaller than the source, deleted (--discard-larger).', 'yellow')
                skipped += 1
                continue
            log('  WARNING: output is not smaller than the source. Keeping the original may be better.', 'yellow')

        total_in += in_size
        total_out += out_size
        done += 1

    log('')
    log(f'Finished in {fmt_time(monotonic() - run_start)}: {done} done, {skipped} skipped, '
        f'{len(failed)} failed', 'cyan')
    if total_in > 0:
        log(f'Size: {total_in / 2**30:.2f} GB -> {total_out / 2**30:.2f} GB ({total_out / total_in:.0%})', 'cyan')
    if larger:
        log('Not smaller than source: ' + ', '.join(larger), 'yellow')
    if failed:
        log('Failed: ' + ', '.join(failed), 'red')
    log('Originals were not changed. Check the results before deleting anything.')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
