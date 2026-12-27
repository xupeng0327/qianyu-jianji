#!/usr/bin/env python3
"""Build labeled contact sheets and a JSON manifest for local video clips.

Uses FFmpeg (PATH, Jianying bundled FFmpeg, or --ffmpeg) and Pillow.
Does not modify or move source videos.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm",
    ".flv", ".wmv", ".mts", ".m2ts", ".mpg", ".mpeg", ".3gp",
}
VERSION = 2
TW, TH = 256, 320
FRAC_POINTS = [0.15, 0.38, 0.62, 0.85]
CLIPS_PER_SHEET = 4


def natural_key(text: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def version_key(path: Path):
    parts = re.split(r"\D+", path.parent.name)
    nums = [int(p) for p in parts if p.isdigit()]
    return (nums or [0], path.parent.name)


def find_ffmpeg(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p.resolve()
        found = shutil.which(explicit)
        if found:
            return Path(found).resolve()
        raise FileNotFoundError(f"指定的 ffmpeg 不存在: {explicit}")

    which = shutil.which("ffmpeg")
    if which:
        return Path(which).resolve()

    local_appdata = os.environ.get("LOCALAPPDATA")
    roots: list[tuple[Path, str]] = []
    if local_appdata:
        roots.extend([
            (Path(local_appdata) / "JianyingPro" / "Apps", "ffmpeg.exe"),
            (Path(local_appdata) / "CapCut" / "Apps", "ffmpeg.exe"),
        ])
    for root, name in roots:
        if root.is_dir():
            candidates.extend(root.glob(f"*/{name}"))
            candidates.extend(root.glob(f"*/*/{name}"))
    candidates.extend([Path("/opt/homebrew/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")])

    candidates = [p for p in candidates if p.is_file()]
    if candidates:
        return sorted(candidates, key=version_key, reverse=True)[0].resolve()

    raise FileNotFoundError(
        "未找到 ffmpeg。请先确认剪映已安装，或用 --ffmpeg 指定 ffmpeg.exe 的完整路径。"
    )


def find_ffprobe(ffmpeg: Path) -> Path | None:
    which = shutil.which("ffprobe")
    if which:
        return Path(which)
    sibling = ffmpeg.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    return sibling if sibling.is_file() else None


def probe_video(path: Path, ffmpeg: Path, ffprobe: Path | None) -> tuple[float, str]:
    if ffprobe:
        try:
            proc = subprocess.run(
                [str(ffprobe), "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
                 "-of", "json", str(path)],
                capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace",
            )
            if proc.returncode == 0:
                data = json.loads(proc.stdout)
                dur = float(data.get("format", {}).get("duration") or 0)
                streams = data.get("streams") or []
                if streams:
                    st0 = streams[0]
                    w, h = st0.get("width"), st0.get("height")
                    rot = float((st0.get("tags") or {}).get("rotate") or 0)
                    for sd in st0.get("side_data_list") or []:
                        if "rotation" in sd:
                            rot = float(sd["rotation"])
                    if dur > 0 and w and h:
                        if round(abs(rot)) % 180 == 90:
                            w, h = h, w
                        return round(dur, 3), f"{w}x{h}"
        except Exception:
            pass

    proc = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace",
    )
    err = proc.stderr or ""
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    if not m:
        raise RuntimeError(f"无法读取视频时长: {err[-200:]}")
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vm = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    if vm:
        w, h = int(vm.group(1)), int(vm.group(2))
        rm = re.search(r"rotation of\s*(-?[\d.]+)\s*degrees", err)
        rot = abs(float(rm.group(1))) if rm else 0
        if round(rot) % 180 == 90:
            w, h = h, w
        res = f"{w}x{h}"
    else:
        res = "unknown"
    return round(dur, 3), res


def extract_frame(ffmpeg: Path, src: Path, t: float, out: Path) -> None:
    vf = (
        f"scale={TW}:{TH}:force_original_aspect_ratio=decrease,"
        f"pad={TW}:{TH}:(ow-iw)/2:(oh-ih)/2:black"
    )
    attempts = [
        [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}",
         "-i", str(src), "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out)],
        # Slow-seek fallback (accurate for short clips with tricky timestamps)
        [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
         "-i", str(src), "-ss", f"{t:.3f}", "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out)],
    ]
    last_err = ""
    for cmd in attempts:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=45)
            if proc.returncode == 0 and out.is_file() and out.stat().st_size > 0:
                return
            last_err = (proc.stderr or b"").decode("utf-8", errors="replace")[-200:]
        except Exception as exc:
            last_err = str(exc)
    raise RuntimeError(f"抽帧失败 ({t:.2f}s): {last_err}")


def load_font(size: int):
    from PIL import ImageFont

    font_paths = []
    windir = os.environ.get("WINDIR", r"C:\Windows")
    font_paths.extend([
        Path(windir) / "Fonts" / "msyh.ttc",
        Path(windir) / "Fonts" / "msyhbd.ttc",
        Path(windir) / "Fonts" / "simhei.ttf",
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ])
    for fp in font_paths:
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_sheets(records: list[dict], frame_files: dict[str, list[Path]], out_dir: Path) -> list[str]:
    from PIL import Image, ImageDraw

    font_header = load_font(23)
    font_time = load_font(18)
    pad, gap = 16, 8
    row_h = 54 + TH + 30 + 16
    width = pad * 2 + len(FRAC_POINTS) * TW + (len(FRAC_POINTS) - 1) * gap

    for old in out_dir.glob("sheet_*.jpg"):
        old.unlink()

    sheet_paths: list[str] = []
    ok_records = [r for r in records if r["status"] == "ok"]
    for s_idx in range(math.ceil(len(ok_records) / CLIPS_PER_SHEET)):
        batch = ok_records[s_idx * CLIPS_PER_SHEET:(s_idx + 1) * CLIPS_PER_SHEET]
        height = pad + row_h * len(batch) + 8
        canvas = Image.new("RGB", (width, height), (14, 16, 20))
        draw = ImageDraw.Draw(canvas)

        for r_idx, rec in enumerate(batch):
            y0 = pad + r_idx * row_h
            draw.rounded_rectangle([8, y0, width - 8, y0 + row_h - 12], radius=10, fill=(30, 33, 40))
            name = rec["filename"]
            if len(name) > 30:
                name = name[:15] + "…" + name[-12:]
            title = f'{rec["id"]}  {name}  ({rec["duration"]:.2f}s, {rec["resolution"]})'
            draw.text((pad + 4, y0 + 12), title, font=font_header, fill=(255, 214, 80))

            paths = frame_files.get(rec["id"], [])
            for c_idx, fp in enumerate(paths):
                x = pad + c_idx * (TW + gap)
                y = y0 + 54
                with Image.open(fp) as im:
                    canvas.paste(im.convert("RGB"), (x, y))
                draw.text((x + 6, y + TH + 4), f'@{rec["frame_times"][c_idx]:.2f}s', font=font_time, fill=(205, 212, 224))

        out_path = out_dir / f"sheet_{s_idx + 1:03d}.jpg"
        canvas.save(out_path, quality=88)
        sheet_paths.append(str(out_path.resolve()))

    return sheet_paths


def collect_videos(src_dir: Path, recursive: bool, exclude_dir: Path, sort_mode: str) -> list[Path]:
    iterator = src_dir.rglob("*") if recursive else src_dir.iterdir()
    files = []
    for p in iterator:
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            continue
        try:
            p.resolve().relative_to(exclude_dir.resolve())
            continue
        except ValueError:
            pass
        files.append(p.resolve())
    if sort_mode == "mtime":
        files.sort(key=lambda p: (p.stat().st_mtime, natural_key(p.name)))
    else:
        files.sort(key=lambda p: natural_key(str(p.relative_to(src_dir))))
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description="生成视频素材编号、关键帧总览图与 manifest.json")
    parser.add_argument("input_dir", help="视频素材文件夹路径")
    parser.add_argument("--out-dir", help="输出目录（默认：<素材文件夹>\\_broll_preview）")
    parser.add_argument("--ffmpeg", help="ffmpeg.exe 路径（可选，默认自动查找剪映自带或 PATH）")
    parser.add_argument("--recursive", action="store_true", help="包含子文件夹中的视频")
    parser.add_argument("--sort", choices=["name", "mtime"], default="name", help="排序方式")
    parser.add_argument("--force", action="store_true", help="忽略缓存强制重新生成")
    args = parser.parse_args()

    src_dir = Path(args.input_dir).expanduser().resolve()
    if not src_dir.is_dir():
        print(f"错误：素材文件夹不存在: {src_dir}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else src_dir / "_broll_preview"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"

    try:
        ffmpeg = find_ffmpeg(args.ffmpeg)
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 3

    videos = collect_videos(src_dir, args.recursive, out_dir, args.sort)
    if not videos:
        print(f"错误：文件夹内未找到支持的视频文件: {src_dir}", file=sys.stderr)
        return 4

    signature = []
    for p in videos:
        st = p.stat()
        signature.append({"path": str(p), "size": st.st_size, "mtime": st.st_mtime_ns})

    if not args.force and manifest_path.is_file():
        try:
            old = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_sig = [{"path": it["path"], "size": it["size"], "mtime": it["mtime"]} for it in old.get("items", [])]
            sheets_exist = all(Path(s).is_file() for s in old.get("sheet_paths", []))
            if old.get("version") == VERSION and old_sig == signature and sheets_exist and old.get("options", {}).get("sort") == args.sort and old.get("options", {}).get("recursive") == args.recursive:
                old["reused_cache"] = True
                print(json.dumps(old, ensure_ascii=False, indent=2))
                return 0
        except Exception:
            pass

    ffprobe = find_ffprobe(ffmpeg)
    records: list[dict] = []
    frame_files: dict[str, list[Path]] = {}

    with tempfile.TemporaryDirectory(prefix="broll_frames_", dir=str(out_dir)) as tmp:
        tmp_path = Path(tmp)
        for idx, p in enumerate(videos, start=1):
            cid = f"C{idx:03d}"
            st = p.stat()
            rec = {
                "id": cid,
                "filename": p.name,
                "path": str(p),
                "size": st.st_size,
                "mtime": st.st_mtime_ns,
                "duration": 0.0,
                "resolution": "unknown",
                "frame_times": [],
                "status": "error",
                "error": None,
                "note": "",
            }
            try:
                dur, res = probe_video(p, ffmpeg, ffprobe)
                rec["duration"] = dur
                rec["resolution"] = res
                if dur < 1.2:
                    rec["note"] = "极短片段(<1.2s)：不宜单独承载整句口播，仅适合快切或定格补齐"
                elif dur > 10:
                    rec["note"] = "长片段(>10s)：4帧总览不足以精确定位区间，入选后须对候选区间加密抽帧复核"
                safe_fracs = [f for f in FRAC_POINTS if dur >= 0.5] or [0.5]
                times = [round(min(max(0.0, dur * f), max(0.0, dur - 0.08)), 3) for f in safe_fracs]
                rec["frame_times"] = times
                fdir = tmp_path / cid
                fdir.mkdir(parents=True, exist_ok=True)
                imgs: list[Path] = []
                for f_idx, t in enumerate(times):
                    fp = fdir / f"frame_{f_idx}.jpg"
                    extract_frame(ffmpeg, p, t, fp)
                    imgs.append(fp)
                frame_files[cid] = imgs
                rec["status"] = "ok"
            except Exception as exc:
                rec["error"] = str(exc)
            records.append(rec)

        sheet_paths = draw_sheets(records, frame_files, out_dir)

    ok_count = sum(1 for r in records if r["status"] == "ok")
    manifest = {
        "version": VERSION,
        "reused_cache": False,
        "source_dir": str(src_dir),
        "ffmpeg": str(ffmpeg),
        "options": {"sort": args.sort, "recursive": args.recursive},
        "total_clips": len(records),
        "ok_clips": ok_count,
        "error_clips": len(records) - ok_count,
        "sheet_paths": sheet_paths,
        "items": records,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if ok_count > 0 else 5


if __name__ == "__main__":
    sys.exit(main())
