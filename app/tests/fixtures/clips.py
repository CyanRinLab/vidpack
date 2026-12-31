"""Made-up clips with the odd properties real footage has, generated with FFmpeg when the tests run
(nothing is stored in the repository). make_all(ffmpeg, folder) returns {file name: what must happen to it}:

  "ok"       compressed, and the output passes its check
  "copied"   copied unchanged by design (odd width or height)
  "check"    成品检查失败: something in it would be lost, the original is copied
  "damaged"  失败: the original is broken, no output at all
"""
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HDR10 = ("hdr10=1:repeat-headers=1:max-cll=1000,400:log-level=error:"
         "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)")
PQ = "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv"
SRT = "1\n00:00:00,200 --> 00:00:01,500\n字幕\n"


def video(seconds=2, size="320x180", rate=30):
    return ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={seconds}"]


def tone(seconds=2, freq=440):
    return ["-f", "lavfi", "-i", f"sine=f={freq}:d={seconds}"]


H264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "4", "-pix_fmt", "yuv420p"]
AAC = ["-c:a", "aac"]


def make_all(ffmpeg, folder: Path):
    want = {}

    def ff(name, *args):
        path = folder / name
        subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-y", *args, str(path)], check=True,
                       stdin=subprocess.DEVNULL)
        return path

    def change(path, new_name, fn):
        (folder / new_name).write_bytes(fn(path.read_bytes()))
        path.unlink()

    def subtitles():
        (folder / "s.srt").write_text(SRT, encoding="utf-8")
        ff("subtitles.mkv", *video(), *tone(), "-i", str(folder / "s.srt"), "-map", "0", "-map", "1", "-map", "2",
           *H264, *AAC, "-c:s", "srt")
        # FFmpeg writes no data tracks of its own: turn a subtitle track into one
        for tag in (b"djmd", b"gpmd", b"camm"):
            t = ff(f"tmp_{tag.decode()}.mp4", *video(), *tone(), "-i", str(folder / "s.srt"), "-map", "0", "-map", "1",
                   "-map", "2", *H264, *AAC, "-c:s", "mov_text")
            change(t, f"data_{tag.decode()}.mp4", lambda b, tag=tag: b.replace(b"tx3g", tag).replace(b"sbtl", b"meta"))
        (folder / "s.srt").unlink()
        want.update({"subtitles.mkv": "ok", "data_djmd.mp4": "ok", "data_gpmd.mp4": "ok", "data_camm.mp4": "check"})

    def turned():
        t = ff("tmp_turned.mp4", *video(), *tone(), *H264, *AAC)
        ff("portrait.mp4", "-display_rotation", "90", "-i", str(t), "-c", "copy")
        t.unlink()
        want["portrait.mp4"] = "ok"

    def damaged():
        t = ff("tmp_cut.mp4", *video(3), *tone(3), *H264, *AAC, "-movflags", "+faststart")
        change(t, "cut_off.mp4", lambda b: b[:len(b) * 6 // 10])
        want["cut_off.mp4"] = "damaged"

    def trimmed():
        t = ff("tmp_long.mp4", *video(3), *tone(3), *H264, *AAC, "-g", "60")
        ff("trimmed.mp4", "-ss", "0.5", "-i", str(t), "-c", "copy")      # an edit list hides the first 15 frames
        t.unlink()
        want["trimmed.mp4"] = "ok"

    def one(name, result, *args):
        def run():
            ff(name, *args)
            want[name] = result
        return run

    jobs = [
        subtitles, turned, damaged, trimmed,
        one("vfr.mp4", "ok", *video(), *tone(), "-vf", "setpts='if(lt(N,30),N/30,1+(N-30)/15)/TB'", "-t", "3",
            "-fps_mode", "vfr", *H264, *AAC),
        one("p422_10bit.mov", "ok", *video(), *tone(), *H264, "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s24le"),
        one("hdr10.mp4", "ok", *video(), *tone(), "-vf", f"format=yuv420p10le,{PQ}", "-c:v", "libx265", "-preset",
            "ultrafast", "-crf", "6", "-x265-params", HDR10, *AAC),
        one("bits12.mp4", "ok", *video(), "-c:v", "libx265", "-preset", "ultrafast", "-crf", "6", "-pix_fmt",
            "yuv420p12le", "-x265-params", "log-level=error"),
        one("full_range.mp4", "ok", *video(), *tone(), "-vf", "scale=out_range=pc,format=yuvj420p", "-c:v", "libx264",
            "-crf", "4", *AAC),
        one("no_audio.mp4", "ok", *video(), *H264),
        one("two_tracks.mov", "ok", *video(), *tone(), *tone(2, 880), "-map", "0", "-map", "1", "-map", "2", *H264,
            "-c:a:0", "aac", "-c:a:1", "pcm_s16le", "-ac:a:1", "2"),
        one("timecode.mov", "ok", *video(), *tone(), *H264, *AAC, "-timecode", "01:02:03:04"),
        one("late_audio.mp4", "ok", *video(), "-itsoffset", "0.5", *tone(1.5), *H264, *AAC),
        one("odd_size.mp4", "copied", *video(), *tone(), "-vf", "crop=317:179:0:0:exact=1", "-c:v", "libx264", "-crf",
            "4", "-pix_fmt", "yuv444p", *AAC),
        one("short.mp4", "ok", *video(0.3), *tone(0.3), *H264, *AAC),
        one("竖拍 第1段 & 'x' 100%.mp4", "ok", *video(1), *tone(1), *H264, *AAC),
        one("cover.mp4", "ok", *video(), *tone(), *video(1, "160x90"), "-map", "0", "-map", "1", "-map", "2", *H264, *AAC,
            "-c:v:1", "mjpeg", "-pix_fmt:v:1", "yuvj420p", "-frames:v:1", "1", "-disposition:v:1", "attached_pic"),
        one("two_videos.mp4", "check", *video(1), *video(1, "160x90"), "-map", "0", "-map", "1", *H264),
    ]
    with ThreadPoolExecutor(4) as ex:
        for f in [ex.submit(j) for j in jobs]:
            f.result()
    return want
