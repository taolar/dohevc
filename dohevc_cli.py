#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dohevc — Apple Silicon VideoToolbox 满血硬件加速视频压缩工具
- 拖入文件 -> 在文件旁新建 hevc/ 存放压缩版
- 拖入文件夹 -> 在文件夹内新建 hevc/ 存放全部视频压缩版（保持相对子目录，自动排除 hevc/ 自身）
- 规格对齐满意基准：10-bit HEVC (hvc1) + 原分辨率 + 原帧率 + 原色彩空间(BT.709/HDR HLG/PQ) + FastStart
- 完整保留 GPS 坐标 (Keys/ItemList/UserData/XMP) 与拍摄时间/时区
- M3 Max 满血流水线：多路硬件编码并发 + 本地 NVMe 高速暂存 + NAS 异步预读/回写 + caffeinate 防休眠
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

VIDEO_EXTENSIONS = frozenset({
    "mp4", "mov", "m4v", "3gp", "3g2", "mts", "m2ts", "ts", "mkv", "avi", "mpg", "mpeg"
})
NETWORK_FS = frozenset({"smbfs", "cifs", "nfs", "nfs4", "afpfs", "webdav"})

PRESET_4K60_MBPS = {
    "compact": 9.0,    # 省空间档（固定机位/羽毛球/生活记录，约 1/9~1/10 体积）
    "balanced": 12.5,  # 默认视觉无损均衡档（对齐两次满意规格：4K60 ~12.5 Mbps，HDR ~15 Mbps）
    "hq": 17.0,        # 高画质收藏/剧烈运动档（第一视角运动相机/复杂海浪树叶）
}

ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_GREEN = "\033[32m"
ANSI_CYAN = "\033[36m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_RESET = "\033[0m"


def supports_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


USE_COLOR = supports_color()


def c(text: str, code: str) -> str:
    return f"{code}{text}{ANSI_RESET}" if USE_COLOR else text


def display_width(text: str) -> int:
    """计算终端等宽显示宽度（兼容中文字符双宽与 ANSI 颜色码）。"""
    clean = re.sub(r"\033\[[0-9;]*m", "", text)
    width = 0
    for ch in clean:
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("W", "F") else 1
    return width


def pad_cell(text: str, width: int, align: str = "left") -> str:
    w = display_width(text)
    pad = max(0, width - w)
    if align == "right":
        return (" " * pad) + text
    if align == "center":
        left = pad // 2
        return (" " * left) + text + (" " * (pad - left))
    return text + (" " * pad)


def truncate_middle(text: str, max_width: int) -> str:
    if display_width(text) <= max_width:
        return text
    if max_width <= 5:
        return text[:max_width]
    left_target = (max_width - 1) // 2
    right_target = max_width - 1 - left_target
    left_chars = []
    lw = 0
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if lw + cw > left_target:
            break
        left_chars.append(ch)
        lw += cw
    right_chars = []
    rw = 0
    for ch in reversed(text):
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if rw + cw > right_target:
            break
        right_chars.append(ch)
        rw += cw
    return "".join(left_chars) + "…" + "".join(reversed(right_chars))


def fmt_bytes(num_bytes: float) -> str:
    sign = "-" if num_bytes < 0 else ""
    n = abs(float(num_bytes))
    if n >= 1000 ** 3:
        return f"{sign}{n / (1000 ** 3):.2f} GB"
    if n >= 1000 ** 2:
        return f"{sign}{n / (1000 ** 2):.1f} MB"
    if n >= 1000:
        return f"{sign}{n / 1000:.1f} KB"
    return f"{sign}{int(n)} B"


def fmt_duration(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds <= 0:
        return "0.0s"
    if seconds < 60:
        return f"{seconds:.1f}s"
    total_sec = int(round(seconds))
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def fmt_fps(fps: float) -> str:
    if fps <= 0:
        return "—"
    rounded = round(fps)
    if abs(fps - rounded) < 0.03:
        return f"{rounded} fps"
    return f"{fps:.2f} fps"


def resolution_label(width: int, height: int, is_10bit: bool, is_hdr: bool) -> str:
    long_edge = max(width, height)
    short_edge = min(width, height)
    if long_edge >= 7200 or short_edge >= 4000:
        res = "8K"
    elif long_edge >= 5000 or short_edge >= 2700:
        res = "5.3K" if long_edge < 5600 else "6K"
    elif long_edge >= 3600 or short_edge >= 2000:
        res = "4K"
    elif long_edge >= 2500 or short_edge >= 1400:
        res = "2.7K"
    elif long_edge >= 1800 or short_edge >= 1000:
        res = "1080P"
    elif long_edge >= 1200 or short_edge >= 700:
        res = "720P"
    elif long_edge > 0 and short_edge > 0:
        res = f"{width}×{height}"
    else:
        res = "未知"

    if is_hdr:
        return f"{res} HDR"
    if is_10bit:
        return f"{res} 10bit"
    return res


def parse_bitrate_arg(value: str) -> int:
    s = value.strip().lower().replace("bps", "").strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmg]?)", s)
    if not m:
        raise argparse.ArgumentTypeError(f"无效码率格式：{value}（示例：12.5M、16M、6000k）")
    num = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}[unit]
    bps = int(round(num * mult))
    if bps < 100_000 or bps > 500_000_000:
        raise argparse.ArgumentTypeError("目标码率须在 100k ~ 500M 之间")
    return bps


def find_tool(name: str, extra_paths: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for p in extra_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def get_mount_table() -> list[tuple[str, str]]:
    if sys.platform != "darwin":
        return []
    try:
        out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=4, check=True).stdout
    except Exception:
        return []
    mounts: list[tuple[str, str]] = []
    for line in out.splitlines():
        m = re.search(r" on (.*) \(([^, )]+)", line)
        if m:
            mounts.append((m.group(1), m.group(2).lower()))
    mounts.sort(key=lambda item: len(item[0]), reverse=True)
    return mounts


def is_network_path(path: Path, mounts: list[tuple[str, str]]) -> bool:
    s = str(path)
    for mount_point, fs_type in mounts:
        if s == mount_point or s.startswith(mount_point.rstrip("/") + "/"):
            return fs_type in NETWORK_FS
    return False


@dataclass
class VideoTask:
    index: int
    src: Path
    dst: Path
    display_name: str
    src_is_net: bool
    dst_is_net: bool
    orig_bytes: int = 0
    width: int = 0
    height: int = 0
    display_width: int = 0
    display_height: int = 0
    fps: float = 30.0
    duration: float = 0.0
    video_codec: str = ""
    orig_bitrate: float = 0.0
    src_10bit: bool = False
    is_hdr: bool = False
    target_bps: int = 0
    already_optimal: bool = False
    skip_existing: bool = False
    # Runtime & Result
    status: str = "pending"  # pending, compressed, passthrough, skipped_existing, failed
    new_bytes: int = 0
    out_10bit: bool = True
    encode_seconds: float = 0.0
    encoded_frames: int = 0
    error_msg: str = ""


def parse_dragged_line(line: str) -> list[Path]:
    raw = line.strip()
    if not raw:
        return []
    direct = Path(raw).expanduser()
    if direct.exists():
        return [direct]
    try:
        parts = shlex.split(raw, posix=True)
    except ValueError:
        parts = [raw.strip("'\"")]
    return [Path(p).expanduser() for p in parts if p.strip()]


def collect_tasks(inputs: list[Path], overwrite: bool, mounts: list[tuple[str, str]]) -> tuple[list[VideoTask], list[Path]]:
    tasks: list[VideoTask] = []
    out_dirs: list[Path] = []
    seen_sources: set[tuple[int, int]] = set()
    used_destinations: set[Path] = set()

    def alloc_dst(candidate: Path, src_ext: str) -> Path:
        if candidate not in used_destinations:
            used_destinations.add(candidate)
            return candidate
        stem_with_ext = f"{candidate.stem}_{src_ext.lstrip('.')}"
        alt = candidate.with_name(f"{stem_with_ext}{candidate.suffix}")
        idx = 2
        while alt in used_destinations:
            alt = candidate.with_name(f"{stem_with_ext}_{idx}{candidate.suffix}")
            idx += 1
        used_destinations.add(alt)
        return alt

    def target_suffix(src: Path) -> str:
        if src.suffix == ".MP4":
            return ".MP4"
        if src.suffix == ".mp4":
            return ".mp4"
        return ".MP4" if src.suffix.isupper() else ".mp4"

    idx_counter = 0
    for item in inputs:
        resolved = item.expanduser().resolve(strict=True)
        if resolved.is_file():
            ext = resolved.suffix.lower().lstrip(".")
            if ext not in VIDEO_EXTENSIONS:
                raise ValueError(f"不支持的非视频文件：{resolved.name}")
            st = resolved.stat()
            ident = (st.st_dev, st.st_ino)
            if ident in seen_sources:
                continue
            seen_sources.add(ident)
            hevc_dir = resolved.parent / "hevc"
            if hevc_dir not in out_dirs:
                out_dirs.append(hevc_dir)
            dst = alloc_dst(hevc_dir / f"{resolved.stem}{target_suffix(resolved)}", resolved.suffix)
            tasks.append(VideoTask(
                index=idx_counter,
                src=resolved,
                dst=dst,
                display_name=resolved.name,
                src_is_net=is_network_path(resolved, mounts),
                dst_is_net=is_network_path(hevc_dir, mounts),
                orig_bytes=st.st_size,
            ))
            idx_counter += 1
        elif resolved.is_dir():
            hevc_dir = resolved / "hevc"
            hevc_dir_resolved = hevc_dir.resolve()
            if hevc_dir not in out_dirs:
                out_dirs.append(hevc_dir)
            multi_inputs = len(inputs) > 1
            for root_str, dirs, files in os.walk(resolved, followlinks=False):
                root_path = Path(root_str)
                filtered_dirs = []
                for d in sorted(dirs):
                    if d.startswith(".") or d == "@eaDir":
                        continue
                    sub_path = (root_path / d).resolve()
                    if sub_path == hevc_dir_resolved or d.lower() == "hevc":
                        continue
                    filtered_dirs.append(d)
                dirs[:] = filtered_dirs

                for fname in sorted(files):
                    if fname.startswith("."):
                        continue
                    ext = Path(fname).suffix.lower().lstrip(".")
                    if ext not in VIDEO_EXTENSIONS:
                        continue
                    fpath = root_path / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    st = fpath.stat()
                    ident = (st.st_dev, st.st_ino)
                    if ident in seen_sources:
                        continue
                    seen_sources.add(ident)
                    rel = fpath.relative_to(resolved)
                    dst_rel = rel.with_suffix(target_suffix(fpath))
                    dst = alloc_dst(hevc_dir / dst_rel, fpath.suffix)
                    disp = f"{resolved.name}/{rel}" if multi_inputs else str(rel)
                    tasks.append(VideoTask(
                        index=idx_counter,
                        src=fpath,
                        dst=dst,
                        display_name=disp,
                        src_is_net=is_network_path(fpath, mounts),
                        dst_is_net=is_network_path(hevc_dir, mounts),
                        orig_bytes=st.st_size,
                    ))
                    idx_counter += 1
        else:
            raise ValueError(f"路径不可读：{resolved}")

    for t in tasks:
        if not overwrite and t.dst.exists() and t.dst.is_file() and t.dst.stat().st_size > 0:
            t.skip_existing = True

    return tasks, out_dirs


def compute_target_bitrate(
    width: int,
    height: int,
    fps: float,
    is_hdr: bool,
    orig_bitrate: float,
    video_codec: str,
    preset: str,
    manual_bps: int | None,
    force: bool,
) -> tuple[int, bool]:
    """根据两次满意基准规格计算自适应目标码率，并识别是否已经是低码率最优 HEVC。"""
    if manual_bps is not None:
        return manual_bps, False

    base_4k60 = PRESET_4K60_MBPS[preset] * 1_000_000.0
    pixels = max(1, width * height)
    ref_pixels = 3840.0 * 2160.0
    eff_fps = max(15.0, min(240.0, fps if fps > 0 else 30.0))

    pixel_factor = (pixels / ref_pixels) ** 0.75
    fps_factor = (eff_fps / 60.0) ** 0.65
    # 对 1080p 及以下给温和细节补偿，保证小分辨率文字与边缘依然锐利
    small_res_boost = 1.18 if max(width, height) <= 1920 else 1.0
    hdr_boost = 1.20 if is_hdr else 1.0

    tier_bps = int(round(base_4k60 * pixel_factor * fps_factor * small_res_boost * hdr_boost))
    tier_bps = max(600_000, tier_bps)

    codec_lower = (video_codec or "").lower()
    is_hevc = codec_lower in {"hvc1", "hev1", "hevc"}

    if orig_bitrate > 0:
        if is_hevc and not force and orig_bitrate <= tier_bps * 1.15:
            return tier_bps, True
        if not is_hevc and orig_bitrate < tier_bps / 0.62:
            tier_bps = max(400_000, int(round(orig_bitrate * 0.62)))
        elif is_hevc and force and orig_bitrate < tier_bps:
            tier_bps = max(400_000, int(round(orig_bitrate * 0.80)))

    return tier_bps, False


def probe_all_tasks(
    tasks: list[VideoTask],
    engine_bin: str,
    preset: str,
    manual_bps: int | None,
    force: bool,
) -> None:
    def probe_one(t: VideoTask) -> None:
        proc = subprocess.run(
            [engine_bin, "--probe", str(t.src)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            t.status = "failed"
            t.error_msg = (proc.stderr.strip() or "无法读取视频轨道")
            return
        info = json.loads(proc.stdout)
        t.width = int(info.get("width", 0))
        t.height = int(info.get("height", 0))
        t.display_width = int(info.get("display_width", t.width))
        t.display_height = int(info.get("display_height", t.height))
        t.fps = float(info.get("fps", 30.0))
        t.duration = float(info.get("duration", 0.0))
        t.video_codec = str(info.get("video_codec", ""))
        est_br = float(info.get("video_bitrate", 0.0))
        avg_file_br = (t.orig_bytes * 8.0 / t.duration) if t.duration > 0.05 else 0.0
        t.orig_bitrate = avg_file_br if avg_file_br > 0 else est_br
        t.src_10bit = bool(info.get("is_10bit", False))
        t.is_hdr = bool(info.get("is_hdr", False))
        t.out_10bit = (max(t.width, t.height) >= 720 or t.src_10bit or t.is_hdr)

        if t.skip_existing:
            t.new_bytes = t.dst.stat().st_size
            t.status = "skipped_existing"
            return

        target_bps, optimal = compute_target_bitrate(
            width=t.width,
            height=t.height,
            fps=t.fps,
            is_hdr=t.is_hdr,
            orig_bitrate=t.orig_bitrate,
            video_codec=t.video_codec,
            preset=preset,
            manual_bps=manual_bps,
            force=force,
        )
        t.target_bps = target_bps
        t.already_optimal = optimal

    workers = min(len(tasks), max(4, os.cpu_count() or 8))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(probe_one, tasks))


def copy_metadata_and_verify(src: Path, dst: Path, orig_duration: float, exiftool_bin: str | None) -> None:
    if exiftool_bin:
        cmd = [
            exiftool_bin,
            "-api", "LargeFileSupport=1",
            "-overwrite_original",
            "-P",
            "-q", "-q",
            "-TagsFromFile", str(src),
            "-QuickTime:CreateDate>QuickTime:CreateDate",
            "-QuickTime:ModifyDate>QuickTime:ModifyDate",
            "-TrackCreateDate>TrackCreateDate",
            "-TrackModifyDate>TrackModifyDate",
            "-MediaCreateDate>MediaCreateDate",
            "-MediaModifyDate>MediaModifyDate",
            "-Keys:all>Keys:all",
            "-UserData:all>UserData:all",
            "-ItemList:all>ItemList:all",
            "-XMP:all>XMP:all",
            str(dst),
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

        # 读取核验：编码格式、时长误差与索尼 XML/XMP 时区时间兜底
        chk = subprocess.run(
            [exiftool_bin, "-api", "LargeFileSupport=1", "-json", "-n", "-G1", str(src), str(dst)],
            capture_output=True,
            text=True,
        )
        if chk.returncode == 0 and chk.stdout.strip():
            meta = json.loads(chk.stdout)
            if len(meta) == 2:
                m_src, m_dst = meta[0], meta[1]
                # 若源为索尼微单 XML:CreationDateValue 带时区且新片缺 Keys:CreationDate，补写 Keys:CreationDate 保住相册时区
                sony_tz_date = m_src.get("XML:CreationDateValue")
                if sony_tz_date and not m_dst.get("Keys:CreationDate"):
                    subprocess.run(
                        [
                            exiftool_bin, "-api", "LargeFileSupport=1",
                            "-overwrite_original", "-P", "-q", "-q",
                            f"-Keys:CreationDate={sony_tz_date}",
                            str(dst),
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                new_dur = float(m_dst.get("QuickTime:Duration") or m_dst.get("Track1:TrackDuration") or orig_duration)
                if orig_duration > 1.0 and abs(new_dur - orig_duration) > max(0.6, orig_duration * 0.02):
                    raise RuntimeError(f"时长校验偏差过大 (原 {orig_duration:.2f}s vs 新 {new_dur:.2f}s)")

    # 纳秒级精确对齐文件修改时间与访问时间
    st = src.stat()
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))


def stream_copy_file(src: Path, dst: Path, stop_event: threading.Event, chunk_size: int = 16 * 1024 * 1024) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("wb") as fout:
        while True:
            if stop_event.is_set():
                raise InterruptedError("用户取消")
            buf = fin.read(chunk_size)
            if not buf:
                break
            fout.write(buf)
    shutil.copystat(src, dst)


def atomic_publish(local_file: Path, final_dst: Path, stop_event: threading.Event) -> None:
    final_dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = final_dst.parent / f".{final_dst.stem}.hevc_part_{os.getpid()}_{threading.get_ident()}{final_dst.suffix}"
    try:
        expected_size = local_file.stat().st_size
        if expected_size <= 0:
            raise RuntimeError("编码输出文件为空")
        # 若同文件系统直接 os.replace 零拷贝移动；跨盘（如 NVMe -> NAS）则大块流式写入后原子 rename
        try:
            os.replace(local_file, tmp_dst)
        except OSError:
            stream_copy_file(local_file, tmp_dst, stop_event)
            local_file.unlink(missing_ok=True)
        if tmp_dst.stat().st_size != expected_size:
            raise RuntimeError("写入目标目录后文件字节数不一致")
        os.replace(tmp_dst, final_dst)
    finally:
        if tmp_dst.exists():
            tmp_dst.unlink(missing_ok=True)


def auto_worker_count(active_tasks: list[VideoTask], requested_jobs: int | None) -> int:
    if not active_tasks:
        return 1
    if requested_jobs is not None:
        return min(requested_jobs, len(active_tasks))
    # M3 Max 拥有双硬件媒体编码引擎 + 12P4E 16核 CPU：
    # 全 4K60 重负载开 3 路（2 路硬编满载双引擎 + 1 路重叠处理容器 FastStart/ExifTool/NAS 预读，零流水线气泡）
    # 混合或 1080P/2.7K/4K30 负载开 4 路榨干双引擎与多核解码器
    heavy_4k60 = sum(1 for t in active_tasks if max(t.width, t.height) >= 3600 and t.fps >= 45)
    target = 3 if heavy_4k60 == len(active_tasks) else 4
    return min(target, len(active_tasks))


class LiveProgress:
    def __init__(self, total_tasks: int, total_workload: float) -> None:
        self.total_tasks = total_tasks
        self.total_workload = max(1.0, total_workload)
        self.lock = threading.Lock()
        self.done_count = 0
        self.completed_workload = 0.0
        self.active: dict[int, tuple[str, int, float, float, float]] = {}
        # task_idx -> (short_name, pct, fps, speed_x, partial_workload)
        self.started_at = time.perf_counter()
        self.last_render = 0.0
        self.is_tty = sys.stdout.isatty()
        self.printed_lines = 0

    def update_task(self, idx: int, name: str, pct: int, fps: float, speed_x: float, task_workload: float) -> None:
        with self.lock:
            self.active[idx] = (name, pct, fps, speed_x, task_workload * (pct / 100.0))
            self._render_locked(force=False)

    def finish_task(self, idx: int, task_workload: float) -> None:
        with self.lock:
            self.active.pop(idx, None)
            self.done_count += 1
            self.completed_workload += task_workload
            self._render_locked(force=True)

    def clear(self) -> None:
        with self.lock:
            if self.is_tty and self.printed_lines > 0:
                sys.stdout.write("\r" + ("\033[K\033[1A" * (self.printed_lines - 1)) + "\r\033[K")
                sys.stdout.flush()
                self.printed_lines = 0

    def _render_locked(self, force: bool) -> None:
        now = time.perf_counter()
        if not force and (now - self.last_render) < 0.15:
            return
        self.last_render = now

        partial = sum(v[4] for v in self.active.values())
        cur_work = min(self.total_workload, self.completed_workload + partial)
        overall_pct = min(100.0, (cur_work / self.total_workload) * 100.0)
        total_fps = sum(v[2] for v in self.active.values())
        total_speed_x = sum(v[3] for v in self.active.values())
        elapsed = max(0.01, now - self.started_at)
        eta_str = "计算中"
        if cur_work > self.total_workload * 0.01:
            rate = cur_work / elapsed
            rem = max(0.0, (self.total_workload - cur_work) / rate)
            eta_str = fmt_duration(rem)

        if not self.is_tty:
            return

        term_cols = shutil.get_terminal_size((120, 24)).columns
        bar_len = 20 if term_cols >= 95 else 12
        filled = int(round(bar_len * overall_pct / 100.0))
        bar = "█" * filled + "░" * (bar_len - filled)

        plain_prefix = f"⚡ 满血硬编 [{bar}] {overall_pct:5.1f}% ({self.done_count}/{self.total_tasks})"
        plain_speed = f"{total_fps:.1f} fps"
        plain_suffix = f" ({total_speed_x:.2f}x) | 剩余 {eta_str}"

        if display_width(plain_prefix) + 6 + display_width(plain_speed) + display_width(plain_suffix) <= term_cols - 2:
            line1 = (
                f"⚡ 满血硬编 [{c(bar, ANSI_CYAN)}] {overall_pct:5.1f}% "
                f"({self.done_count}/{self.total_tasks}) | "
                f"吞吐 {c(plain_speed, ANSI_GREEN)}{plain_suffix}"
            )
        else:
            compact = truncate_middle(f"{plain_prefix} | {plain_speed} | 剩余 {eta_str}", max(40, term_cols - 2))
            line1 = c(compact, ANSI_CYAN)

        if self.active:
            items = [f"{truncate_middle(Path(v[0]).name, 22)} {v[1]}%" for v in list(self.active.values())[:4]]
            line2_plain = truncate_middle("   ├─ 并发引擎: " + " · ".join(items), max(40, term_cols - 2))
        else:
            line2_plain = truncate_middle("   └─ 正在收尾校验与落盘…", max(40, term_cols - 2))
        line2 = c(line2_plain, ANSI_DIM)

        if self.printed_lines == 2:
            sys.stdout.write("\r\033[1A\033[K" + line1 + "\n\r\033[K" + line2)
        else:
            sys.stdout.write("\r\033[K" + line1 + "\n" + line2)
            self.printed_lines = 2
        sys.stdout.flush()


def print_summary_report(tasks: list[VideoTask], out_dirs: list[Path], wall_elapsed: float) -> None:
    print()
    headers = ["视频文件", "几K规格", "帧率", "视频时长", "压缩前 → 压缩后", "节约多少", "耗时/状态"]
    rows: list[list[str]] = []
    raw_widths = [display_width(h) for h in headers]

    term_cols = shutil.get_terminal_size((120, 30)).columns
    name_max = max(20, min(42, term_cols - 78))

    for t in sorted(tasks, key=lambda x: x.index):
        name_str = truncate_middle(t.display_name, name_max)
        spec_str = resolution_label(t.display_width or t.width, t.display_height or t.height, t.out_10bit, t.is_hdr)
        fps_str = fmt_fps(t.fps)
        dur_str = fmt_duration(t.duration)

        if t.status == "failed":
            size_str = f"{fmt_bytes(t.orig_bytes)} → 失败"
            saved_str = c("失败", ANSI_RED)
            stat_str = c(truncate_middle(t.error_msg or "编码错误", 18), ANSI_RED)
        elif t.status == "skipped_existing":
            saved_bytes = max(0, t.orig_bytes - t.new_bytes)
            pct = (saved_bytes / t.orig_bytes * 100.0) if t.orig_bytes > 0 else 0.0
            size_str = f"{fmt_bytes(t.orig_bytes)} → {fmt_bytes(t.new_bytes)}"
            saved_str = c(f"-{fmt_bytes(saved_bytes)} ({pct:.1f}%)", ANSI_DIM)
            stat_str = c("已存在(跳过)", ANSI_DIM)
        else:
            saved_bytes = t.orig_bytes - t.new_bytes
            pct = (saved_bytes / t.orig_bytes * 100.0) if t.orig_bytes > 0 else 0.0
            size_str = f"{fmt_bytes(t.orig_bytes)} → {fmt_bytes(t.new_bytes)}"
            if saved_bytes > 0:
                saved_str = c(f"-{fmt_bytes(saved_bytes)} ({pct:.1f}%)", ANSI_GREEN)
            else:
                saved_str = c("0 B (0.0%)", ANSI_DIM)
            if t.status == "passthrough":
                stat_str = c(f"{t.encode_seconds:.1f}s (原片已最优)", ANSI_CYAN)
            else:
                stat_str = f"{t.encode_seconds:.1f}s"

        row = [name_str, spec_str, fps_str, dur_str, size_str, saved_str, stat_str]
        rows.append(row)
        for i, cell in enumerate(row):
            raw_widths[i] = max(raw_widths[i], display_width(cell))

    aligns = ["left", "left", "right", "right", "right", "right", "right"]
    sep_line = "─" * (sum(raw_widths) + 3 * (len(headers) - 1))

    print(c(sep_line, ANSI_DIM))
    header_line = "   ".join(c(pad_cell(h, raw_widths[i], aligns[i]), ANSI_BOLD) for i, h in enumerate(headers))
    print(header_line)
    print(c(sep_line, ANSI_DIM))

    for row in rows:
        print("   ".join(pad_cell(row[i], raw_widths[i], aligns[i]) for i in range(len(headers))))

    print(c(sep_line, ANSI_DIM))

    ok_tasks = [t for t in tasks if t.status in {"compressed", "passthrough", "skipped_existing"}]
    encoded_tasks = [t for t in tasks if t.status == "compressed"]
    failed_tasks = [t for t in tasks if t.status == "failed"]

    total_orig = sum(t.orig_bytes for t in ok_tasks)
    total_new = sum(t.new_bytes for t in ok_tasks)
    total_saved = total_orig - total_new
    saved_pct = (total_saved / total_orig * 100.0) if total_orig > 0 else 0.0
    total_video_dur = sum(t.duration for t in ok_tasks)
    encoded_dur = sum(t.duration for t in encoded_tasks)
    encoded_frames = sum(t.encoded_frames for t in encoded_tasks)

    speed_info = ""
    if encoded_tasks and wall_elapsed > 0:
        eff_fps = encoded_frames / wall_elapsed
        eff_x = encoded_dur / wall_elapsed
        speed_info = f"（综合吞吐 {eff_fps:.1f} fps · {eff_x:.2f}x 实时倍速）"

    out_str = " , ".join(str(d) for d in out_dirs)
    print(f"📁 {c('输出目录', ANSI_BOLD)}：{out_str}")
    print(
        f"🎬 {c('视频汇总', ANSI_BOLD)}：成功 {len(ok_tasks)}/{len(tasks)} 个"
        + (f"（失败 {len(failed_tasks)} 个）" if failed_tasks else "")
        + f" ｜ 视频总时长 {c(fmt_duration(total_video_dur), ANSI_CYAN)}"
        + f" ｜ 压缩总耗时 {c(fmt_duration(wall_elapsed), ANSI_CYAN)} {speed_info}"
    )
    print(
        f"💾 {c('空间节约', ANSI_BOLD)}：{fmt_bytes(total_orig)} → {c(fmt_bytes(total_new), ANSI_BOLD)} ｜ "
        f"共节约 {c(f'{fmt_bytes(total_saved)} ({saved_pct:.1f}%)', ANSI_GREEN + ANSI_BOLD)}"
    )
    print()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dohevc",
        description="将拖入的视频或文件夹用 Apple M3 Max VideoToolbox 满血压缩为 10-bit HEVC，并输出到 hevc/ 目录。",
    )
    p.add_argument("paths", nargs="*", help="视频文件或文件夹路径（留空则进入拖拽输入模式）")
    p.add_argument(
        "-q", "--preset",
        choices=["compact", "balanced", "hq"],
        default="balanced",
        help="画质档位：balanced(默认，4K60≈12.5M 视觉无损) / hq(4K60≈17M 剧烈运动) / compact(4K60≈9M 固定机位省空间)",
    )
    p.add_argument("-b", "--bitrate", type=parse_bitrate_arg, help="手动指定目标码率（如 12M、16M、5000k）")
    p.add_argument("-j", "--jobs", type=int, help="并发硬件编码进程数（默认自动拉满 M3 Max 双媒体引擎与 NVMe 流水线）")
    p.add_argument("-f", "--overwrite", action="store_true", help="若 hevc/ 内已有同名输出文件，强制覆盖重压")
    p.add_argument("--force", action="store_true", help="即使原视频已是低码率 HEVC，也强制重新编码")
    p.add_argument("--dry-run", action="store_true", help="仅扫描视频规格与预估目标码率，不执行实际压缩")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.jobs is not None and not (1 <= args.jobs <= 16):
        print("错误：-j / --jobs 必须在 1~16 之间。", file=sys.stderr)
        return 2

    root_dir = Path(__file__).resolve().parent.parent
    engine_bin = find_tool("dohevc_engine", [str(root_dir / "bin" / "dohevc_engine")])
    if not engine_bin:
        print("错误：未找到底层硬件编码引擎 dohevc_engine。", file=sys.stderr)
        return 2
    exiftool_bin = find_tool("exiftool", ["/usr/local/bin/exiftool", "/opt/homebrew/bin/exiftool"])

    input_paths = [Path(p) for p in args.paths]
    if not input_paths:
        try:
            prompt = c("👉 请拖入视频文件或文件夹（支持一次拖入多个，回车开始）：\n> ", ANSI_BOLD)
            line = input(prompt)
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return 130
        input_paths = parse_dragged_line(line)
        if not input_paths:
            print("未输入任何路径，已退出。")
            return 0

    mounts = get_mount_table()
    try:
        tasks, out_dirs = collect_tasks(input_paths, overwrite=args.overwrite, mounts=mounts)
    except (OSError, ValueError) as exc:
        print(c(f"错误：{exc}", ANSI_RED), file=sys.stderr)
        return 2

    if not tasks:
        print("未在目标路径中发现支持的视频文件（已自动忽略 hevc/ 输出目录与隐藏文件）。")
        return 0

    print(f"🔍 正在并发扫描 {len(tasks)} 个视频的规格与编码信息…", flush=True)
    probe_all_tasks(tasks, engine_bin=engine_bin, preset=args.preset, manual_bps=args.bitrate, force=args.force)

    to_process = [t for t in tasks if t.status == "pending"]
    if args.dry_run:
        for t in tasks:
            spec = resolution_label(t.display_width or t.width, t.display_height or t.height, t.out_10bit, t.is_hdr)
            mode = "跳过(已存在)" if t.skip_existing else ("直通拷贝(已最优)" if t.already_optimal else f"目标 {t.target_bps/1e6:.2f} Mbps")
            print(f"  - {t.display_name}: {spec} | {fmt_fps(t.fps)} | {fmt_duration(t.duration)} | {fmt_bytes(t.orig_bytes)} -> {mode}")
        return 0

    if not to_process:
        print("所有目标视频均已存在于 hevc/ 目录中（如需覆盖重压请加 -f）。")
        print_summary_report(tasks, out_dirs, wall_elapsed=0.0)
        return 0

    # LPT 调度：按计算量 (像素 × 帧数) 降序排列，防止大文件末尾单跑拖尾
    def task_workload(t: VideoTask) -> float:
        if t.already_optimal:
            return max(1e6, float(t.orig_bytes) * 0.05)
        px = max(640 * 360, t.width * t.height)
        frames = max(1.0, t.duration * max(1.0, t.fps))
        return float(px) * frames

    to_process.sort(key=task_workload, reverse=True)
    workers = auto_worker_count(to_process, args.jobs)
    has_nas = any(t.src_is_net or t.dst_is_net for t in to_process)

    print(
        f"🚀 启动 M3 Max 满血硬编码：{len(to_process)} 个待处理视频 ｜ "
        f"{workers} 路硬件引擎并发"
        + (" ｜ 已启用 NVMe 本地暂存 + NAS 异步预读/回写流水线" if has_nas else " ｜ 本地 NVMe 直通加速"),
        flush=True,
    )

    stop_event = threading.Event()
    active_procs_lock = threading.Lock()
    active_procs: set[subprocess.Popen] = set()

    # 启动 caffeinate 防止系统在长任务期间休眠降频
    caffeinate_proc: subprocess.Popen | None = None
    if os.path.exists("/usr/bin/caffeinate"):
        try:
            caffeinate_proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            caffeinate_proc = None

    scratch_root = Path(tempfile.mkdtemp(prefix=f"dohevc_{os.getpid()}_"))
    wall_start = time.perf_counter()
    progress = LiveProgress(total_tasks=len(to_process), total_workload=sum(task_workload(t) for t in to_process))

    # NAS 异步预读池：提前把网络盘上的原视频顺序流式缓存到本地 NVMe SSD
    prefetch_pool = ThreadPoolExecutor(max_workers=2)
    prefetch_Lock = threading.Lock()
    prefetch_futures: dict[int, Future[Path]] = {}

    def prefetch_source(t: VideoTask) -> Path:
        if stop_event.is_set() or not t.src_is_net:
            return t.src
        try:
            free_bytes = shutil.disk_usage(scratch_root).free
            if free_bytes < t.orig_bytes + 8 * (1024 ** 3):
                return t.src
            staged_src = scratch_root / f"in_{t.index}_{t.src.name}"
            stream_copy_file(t.src, staged_src, stop_event)
            return staged_src
        except Exception:
            return t.src

    def schedule_next_prefetches(limit: int) -> None:
        with prefetch_Lock:
            in_flight = sum(1 for f in prefetch_futures.values() if not f.done())
            for t in to_process:
                if in_flight >= limit:
                    break
                if t.src_is_net and not t.already_optimal and t.index not in prefetch_futures:
                    prefetch_futures[t.index] = prefetch_pool.submit(prefetch_source, t)
                    in_flight += 1

    schedule_next_prefetches(workers + 2)

    def process_one(t: VideoTask) -> None:
        if stop_event.is_set():
            return
        wload = task_workload(t)
        t_start = time.perf_counter()
        local_src: Path = t.src
        local_out = scratch_root / f"out_{t.index}{t.dst.suffix}"

        try:
            if t.already_optimal:
                progress.update_task(t.index, t.display_name, 20, 0.0, 0.0, wload)
                t.dst.parent.mkdir(parents=True, exist_ok=True)
                tmp_copy = scratch_root / f"copy_{t.index}{t.dst.suffix}"
                stream_copy_file(t.src, tmp_copy, stop_event)
                atomic_publish(tmp_copy, t.dst, stop_event)
                t.new_bytes = t.dst.stat().st_size
                t.out_10bit = t.src_10bit
                t.encode_seconds = time.perf_counter() - t_start
                t.status = "passthrough"
                progress.finish_task(t.index, wload)
                return

            # 获取本地或预读好的输入源
            fut: Future[Path] | None = None
            with prefetch_Lock:
                fut = prefetch_futures.get(t.index)
            if fut is not None:
                local_src = fut.result()
            schedule_next_prefetches(workers + 2)

            if stop_event.is_set():
                return

            cmd = [engine_bin, str(local_src), str(local_out), str(t.target_bps)]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            with active_procs_lock:
                active_procs.add(proc)

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if stop_event.is_set():
                        proc.terminate()
                        break
                    line = raw_line.strip()
                    if line.startswith("PROGRESS "):
                        parts = line.split()
                        if len(parts) >= 5:
                            pct = int(parts[1])
                            fps_val = float(parts[3])
                            sx_val = float(parts[4])
                            progress.update_task(t.index, t.display_name, pct, fps_val, sx_val, wload)
                    elif line.startswith("DONE "):
                        parts = line.split()
                        if len(parts) >= 6:
                            t.encoded_frames = int(parts[1])
                            t.out_10bit = (parts[5] == "10bit")
                stderr_text = proc.stderr.read() if proc.stderr else ""
                ret = proc.wait()
            finally:
                with active_procs_lock:
                    active_procs.discard(proc)

            if stop_event.is_set():
                raise InterruptedError("用户取消")
            if ret != 0 or not local_out.exists():
                raise RuntimeError(stderr_text.strip().splitlines()[-1] if stderr_text.strip() else f"编码器退出码 {ret}")

            encoded_size = local_out.stat().st_size
            # 防反向膨胀兜底：若原视频本来就是 MP4 HEVC 且重编后体积 >= 97% 原片，直接保留原片拷贝
            if (
                not args.force
                and t.video_codec.lower() in {"hvc1", "hev1"}
                and t.src.suffix.lower() == ".mp4"
                and encoded_size >= t.orig_bytes * 0.97
            ):
                local_out.unlink(missing_ok=True)
                stream_copy_file(local_src, local_out, stop_event)
                t.out_10bit = t.src_10bit
                atomic_publish(local_out, t.dst, stop_event)
                t.new_bytes = t.dst.stat().st_size
                t.encode_seconds = time.perf_counter() - t_start
                t.status = "passthrough"
            else:
                # 在本地 NVMe 上极速完成 ExifTool 元数据无损写入与校验，再原子发布到目标 hevc/
                copy_metadata_and_verify(local_src, local_out, t.duration, exiftool_bin)
                atomic_publish(local_out, t.dst, stop_event)
                t.new_bytes = t.dst.stat().st_size
                t.encode_seconds = time.perf_counter() - t_start
                t.status = "compressed"

            progress.finish_task(t.index, wload)
        except InterruptedError:
            t.status = "failed"
            t.error_msg = "已取消"
        except Exception as exc:
            t.status = "failed"
            t.error_msg = str(exc)
            progress.finish_task(t.index, wload)
        finally:
            local_out.unlink(missing_ok=True)
            if local_src != t.src and local_src.exists():
                local_src.unlink(missing_ok=True)

    interrupted = False
    try:
        with ThreadPoolExecutor(max_workers=workers) as encode_pool:
            futures = [encode_pool.submit(process_one, t) for t in to_process]
            for fut in as_completed(futures):
                fut.result()
    except KeyboardInterrupt:
        interrupted = True
        stop_event.set()
        with active_procs_lock:
            for p in list(active_procs):
                try:
                    p.send_signal(signal.SIGTERM)
                except Exception:
                    pass
    finally:
        stop_event.set()
        prefetch_pool.shutdown(wait=False, cancel_futures=True)
        progress.clear()
        shutil.rmtree(scratch_root, ignore_errors=True)
        if caffeinate_proc is not None:
            try:
                caffeinate_proc.terminate()
            except Exception:
                pass

    if interrupted:
        print(c("\n⚠️ 已中断操作，未完成的临时文件已全部清理干净。", ANSI_YELLOW), file=sys.stderr)
        return 130

    wall_elapsed = time.perf_counter() - wall_start
    print_summary_report(tasks, out_dirs, wall_elapsed=wall_elapsed)
    return 1 if any(t.status == "failed" for t in tasks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
