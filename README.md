# F1 转播录制器

在 macOS 或 Linux 上，根据 F1 赛历自动录制你有权收看的 IPTV 频道。它关注常规排位赛、冲刺赛和正赛，跳过练习赛与冲刺排位赛。你只需提供一个能在录制机上播放的 HLS 频道地址。

默认从开赛前 **15 分钟**录到赛历预计结束后 **15 分钟**。例如，周日 23:00 开始、周一 01:00 结束的正赛，会在本地时间周日 22:45 开录，周一 01:15 停录。遇到红旗或转播延长，可以在赛前调大结束后的录制余量。

## 开始使用

下载适用于 macOS 和 Linux 的软件包，解压到准备长期保留的位置。[下载发行版](https://github.com/ApertureG/f1-recorder/releases/latest)

安装 Python 3.9+、Streamlink、FFmpeg 和 ffprobe 后，在项目目录依次运行以下命令。第一次配置时，频道地址必填，其余四项可按回车使用默认值。

```sh
python3 f1rec.py init
python3 f1rec.py schedule
python3 f1rec.py test --seconds 60
```

打开试录的 MP4，确认频道、画面和声音。默认保存位置是 macOS 的 `~/Movies/F1` 或 Linux 的 `~/Videos/F1`。要让录制器自动值守，将项目放在固定目录，再运行 `python3 deploy.py install`。

依赖安装、配置说明、后台服务启停和故障恢复见[中文部署指南](docs/deployment.md)。

## 比赛录完后

- **成片**保存为 MP4，文件名包含本地开赛时间、场次名和任务编号。FFmpeg 保留原视频，能直接封装的音轨也会保留。遇到 MP2 等音轨时，会将相应音轨转为 AAC。
- **遇到断流**，录制器会在剩余窗口内重连，拼接已收到的片段。检测到缺录时，文件名会标注“部分录制”。
- **封装失败**会保留原始片段。修复问题后，可用 `python3 f1rec.py retry JOB_ID` 重试。程序用 ffprobe 核对轨道和时长，成功保存 MP4 后才清理原片。

## 软件许可

Copyright © 2026 ApertureG。本项目采用 GNU 通用公共许可证第 3 版（`GPL-3.0-only`）。[许可证全文](LICENSE)

频道地址由使用者自行提供，节目收看、录制与分享须遵守相应授权。项目使用的外部软件和赛历各自适用其许可或服务条款。
