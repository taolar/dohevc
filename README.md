# 🎬 dohevc

<p align="center">
  <img src="https://img.shields.io/badge/macOS-Apple%20Silicon%20VideoToolbox-000000?style=flat-square&logo=apple" alt="Apple Silicon VideoToolbox" />
  <img src="https://img.shields.io/badge/Codec-10--bit%20HEVC%20(Main10%20hvc1)-10B981?style=flat-square" alt="10-bit HEVC" />
  <img src="https://img.shields.io/badge/Swift%20%2B%20Python-Zero%20FFmpeg%20Required-F05138?style=flat-square&logo=swift&logoColor=white" alt="Swift + Python" />
  <img src="https://img.shields.io/badge/Version-v1.0.0-10B981?style=flat-square" alt="Version" />
  <img src="https://img.shields.io/badge/License-MIT-blue?style=flat-square" alt="MIT License" />
</p>

> **Blazing-fast Apple Silicon 10-bit HEVC (`VideoToolbox Main10`) batch video compressor CLI** — drag & drop files or folders, visually lossless adaptive bitrate (save 75%–90% storage), 100% HDR / GPS / QuickTime UTC metadata preservation, LPT multi-engine concurrency, and 3-stage NVMe/NAS async pipeline.
>
> **dohevc** 是专为 Apple Silicon Mac 打造的全局终端拖拽视频压缩命令：直调原生 Swift `AVAssetReader` + `AVAssetWriter` + `VideoToolbox` 硬件引擎，输出视觉无损 `10-bit HEVC (hvc1)`，100% 保留色彩与拍摄元数据，并在终端输出清晰的等宽压缩报表。

---

## ✨ Highlights / 核心亮点

- **Zero Nesting Output Rule（智能防套娃）**：
  - 拖入单个文件 `/path/a/clip.MOV` → 输出至 `/path/a/hevc/clip.MP4`
  - 拖入整个目录 `/path/folder/` → 递归输出至 `/path/folder/hevc/` 并保留子目录层级，自动排除所有 `hevc/` 目录与隐藏文件
- **Visually Lossless 10-bit Adaptive Bitrate**：
  - 原生 `HEVC Main 10`（10-bit、开启 B 帧、`RealTime=false` 离线高质量、`FastStart` 流式秒开、`hvc1` 苹果全生态原生直播）；
  - 按像素与帧率平滑缩放目标码率（`balanced` 基准：`4K60 = 12.5 Mbps`、`4K60 HDR = 15.0 Mbps`、`4K30 = 8.0 Mbps`、`1080P60 = 5.3 Mbps`）；
  - 对已是低码率 HEVC 的源片自动直通拷贝，绝不二次有损或反向膨胀；AAC 音频零损直通，索尼 LPCM 自动转高品质 AAC。
- **100% Metadata & HDR Preservation**：完整保留 `BT.709` / `BT.2020 HLG` / `PQ` HDR 色彩标签、旋转矩阵、`QuickTime`/`Keys`/`XMP` 拍摄时间与时区、GPS 经纬度及纳秒级 `mtime`。
- **Full-Throttle Apple Silicon + NAS Async Pipeline**：按计算量（像素 × 帧数）LPT 降序调度喂饱多路 Media Engine；当源或目标位于 SMB NAS 时自动启用 **2 路异步预读 + 本地 NVMe 暂存硬编 + 原子回写** 三级流水线，全程挂载 `caffeinate` 防休眠。

## 🏗️ Pipeline / 三级异步硬件压缩流水线

```mermaid
flowchart LR
    SRC["Local / SMB NAS\nSource Videos"] -->|"2-Way Async Prefetch"| NVME["Local NVMe Scratch"]
    NVME -->|"LPT Multi-Worker\nVideoToolbox Main10"| ENC["dohevc_engine (Swift)\n10-bit HEVC + FastStart"]
    ENC -->|"ExifTool Metadata\nHDR / GPS / UTC / mtime"| PUB["Atomic Publish\n→ hevc/ Output + Report"]
```

## 🚀 Quick Start / 一键安装与使用

### Install / 安装
```bash
git clone https://github.com/taolar/dohevc.git
cd dohevc
chmod +x install.sh
./install.sh
```
> 确保 `~/.local/bin` 已加入你的 `PATH`，可选安装 `exiftool` 以启用全量元数据无损回写。

### Usage / 常用命令
```bash
# 拖入任意视频文件或文件夹（也支持直接输入 dohevc 回车后再拖入）
dohevc /path/to/videos_or_clip.MOV

# 高画质档（剧烈运动/航拍/水纹，4K60 ≈ 17 Mbps）
dohevc -q hq /path/to/videos

# 省空间档（固定机位/日常记录，4K60 ≈ 9 Mbps）
dohevc -q compact /path/to/videos

# 仅预览扫描规格与预估码率（不执行压缩）
dohevc --dry-run /path/to/videos

# 手动指定码率 / 覆盖已有输出 / 指定并发进程数
dohevc -b 15M -f -j 4 /path/to/videos
```

---

<p align="center">
  如果 dohevc 帮你轻松省下了几百 GB 的视频空间，欢迎点一颗 ⭐ <b>Star</b>！<br/>
  If dohevc saves you gigabytes of video storage at native Apple Silicon speed, please drop a ⭐ <b>Star</b>!
</p>
