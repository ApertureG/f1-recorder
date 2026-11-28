# F1 Recorder 部署指南

准备一台能在比赛期间保持开机、联网的 Mac 或 Linux 电脑，以及一个你有权录制的 HTTP(S) HLS 频道地址。运营商内网频道通常只能在指定网络访问，先在录制机上确认能够播放。用同一普通用户完成配置、试录和后台服务安装。

## 1. 放好程序，安装依赖

从发行页下载 `f1-recorder-macos-linux.tar.gz`，放到准备长期保留的位置。在终端进入该位置，解压并进入程序目录。后台服务会记住程序的绝对路径。[下载发行版](https://github.com/ApertureG/f1-recorder/releases/latest)

```sh
tar -xzf f1-recorder-macos-linux.tar.gz
cd f1-recorder
```

也可以用 `git clone https://github.com/ApertureG/f1-recorder.git` 获取源码，再进入 `f1-recorder` 目录。后续命令都从包含 `f1rec.py`、`deploy.py` 和 `services/` 的目录执行。

录制器需要 Python 3.9 或更高版本、Streamlink、FFmpeg 和 ffprobe。macOS 已安装 Homebrew 时执行以下命令。ffprobe 随 FFmpeg 一起安装。[Homebrew 的 Streamlink 软件包](https://formulae.brew.sh/formula/streamlink) · [FFmpeg 软件包](https://formulae.brew.sh/formula/ffmpeg)

```sh
brew install streamlink ffmpeg
```

Debian 或 Ubuntu 可以通过系统软件仓库安装。若仓库中找不到 Streamlink，或试录时遇到版本兼容问题，可查阅对应发行版的安装说明。[Streamlink 官方安装指南](https://streamlink.github.io/install.html)

```sh
sudo apt update
sudo apt install python3 streamlink ffmpeg tzdata
```

在准备运行录制器的终端检查四个命令。macOS 若缺少合适的 Python，可运行 `brew install python`，再确认当前终端的版本。

```sh
python3 --version
streamlink --version
ffmpeg -version
ffprobe -version
```

## 2. 设置频道和录制时间

```sh
python3 f1rec.py init
```

提示会依次询问下列五项。只有频道地址必填，后四项按回车即可使用默认值。

| 设置 | 默认值与填写方法 |
| --- | --- |
| `iptv_url` | 粘贴本机能播放的完整 HLS 地址，保留所有查询参数，按回车确认。输入时终端隐藏字符，无需加引号。 |
| `output_dir` | macOS 为 `~/Movies/F1`，Linux 为 `~/Videos/F1`。自定义目录用绝对路径或以 `~/` 开头的路径。 |
| `calendar_url` | 内置 Motorsport Calendars 中文 F1 赛历。自定义 iCalendar 2.0 订阅需含可识别的场次 UID，或用 `CATEGORIES` 标明 F1 和场次类型。换源后用下一节的命令核对场次。 |
| `pre_minutes` | 开赛前提前录制的分钟数，默认 `15`，接受 0–1440 的整数。 |
| `post_minutes` | 预计结束后继续录制的分钟数，默认 `15`，接受 0–1440 的整数。 |

例如，赛历写周六 23:30 至周日 00:30，默认就会从周六 23:15 录到周日 00:45。节目实际推迟或红旗可能延长转播，可在赛前调大延录时间。日历提醒不参与计算。

配置保存在 `~/.config/f1-recorder/config.json`，权限为 `600`。更换频道或修改设置时直接编辑这个文件。也可以先运行 `python3 f1rec.py init --blank` 创建空白模板，再填入频道地址。手动复制配置后执行 `chmod 600 ~/.config/f1-recorder/config.json`。频道地址可能带有访问凭据，仅保存在自己的录制机上。

## 3. 看赛程，录一分钟

```sh
python3 f1rec.py schedule
python3 f1rec.py test --seconds 60
```

`schedule` 按录制机的本地时间和 UTC 偏移列出最近六场录制窗口，包含常规排位赛、冲刺赛和正赛，跳过练习赛和冲刺排位。需要更多场次可用 `schedule --limit 12`。试录会立即从频道录制约一分钟，HLS 分片边界可能让成片略长，缓冲也会占用额外时间。打开终端最后显示的 MP4，确认收到目标频道且声音、画面正常。

需要试运行调度器时，用 `python3 f1rec.py run` 在前台查看日志，按 Ctrl+C 停止。安装后台服务前先退出前台调度器，避免两个进程争用同一保存目录。

## 4. 开启后台录制

试录成功后执行以下命令。安装程序会检查配置和依赖，并立即启动当前用户的服务。

```sh
python3 deploy.py install
```

如果要把配置保存在其他位置，可用以下命令。录制命令把 `--config` 放在子命令前，服务安装命令把它放在 `install` 后。

```sh
python3 f1rec.py --config "$HOME/f1-private.json" init
python3 f1rec.py --config "$HOME/f1-private.json" test --seconds 60
python3 deploy.py install --config "$HOME/f1-private.json"
```

### macOS

LaunchAgent 在用户登录后运行。锁屏期间可以继续录制，系统睡眠或关机会错过直播。保存到外接卷时，请确认比赛期间卷已挂载、后台进程有写入权限。

```sh
launchctl print "gui/$(id -u)/local.f1-recorder"
tail -n 80 "$HOME/Library/Logs/f1-recorder/service.log"
```

要临时停止服务，运行下列第一条命令。准备恢复时，再运行第二条。保留的 LaunchAgent 配置也会在下次登录时加载。

```sh
launchctl bootout "gui/$(id -u)/local.f1-recorder"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.f1-recorder.plist"
```

### Linux

安装脚本使用 systemd 用户服务。使用其他服务管理器时，可用上面的 `run` 命令在前台运行。要让 systemd 在开机时启动用户服务并在退出登录后继续运行，可执行 `loginctl enable-linger "$USER"`。部分系统需要管理员授权。

```sh
systemctl --user status f1-recorder.service
journalctl --user -u f1-recorder.service -n 80
```

临时停用可执行 `systemctl --user stop f1-recorder.service`，再次启动用 `systemctl --user start f1-recorder.service`。

## 5. 查找录像和恢复失败任务

MP4 在 `output_dir` 的根目录。文件名中的日期和时间取自赛历上的开赛时刻。检测到缺录时，文件名会带有“部分录制”。日志和 `.f1-recorder/jobs/<任务 ID>/state.json` 会记录原因，这个隐藏目录位于 `output_dir` 下。

| 情况 | 怎么处理 |
| --- | --- |
| 赛历刷新失败 | 后台服务正常时每小时同步赛历，更新失败后沿用已知窗口并每 60 秒重试。首次部署还没有缓存时，先用 `schedule` 确认赛历可读。 |
| 日志显示未收到媒体数据 | 在录制机上用播放器检查同一地址。确认机子连着频道所在的网络，地址有效且参数完整。更新配置后重启服务。 |
| 睡眠或断线造成缺录 | 只要仍在录制窗口，恢复后会尝试录下余下节目。已经播过且未录到的内容无法用 `retry` 补回。 |
| 空间不足或封装失败 | 保留任务目录和里面的 `part-*.ts`。修复问题后，运行 `python3 f1rec.py retry 任务ID`，把“任务ID”替换为日志中的完整 24 位 ID。如果使用自定义配置，沿用原来的 `--config` 参数。 |

封装期间磁盘要同时容纳原始分片和 MP4。以 8 Mb/s 的频道为例，录三小时的原始素材约占 10.8 GB，封装时约需 22 GB，码率波动时还要留些余量。工具优先直接封装，保留原视频，必要时将相应音轨转为 AAC。成片通过轨道与时长校验并写入最终位置后，才会清理这次录制的原始分片。

## 6. 更新或卸载

选择没有比赛录制的时段更新。移动或替换程序、更换 Python 或修改配置后，从程序所在目录重新运行 `python3 deploy.py install`，让服务使用新的路径和设置。使用自定义配置的安装命令需再次带上 `--config`。

要停止并移除服务，执行以下命令。录像和私人配置会保留。

```sh
python3 deploy.py uninstall
```

## 在本机运行测试

下面的命令会使用临时生成的 HLS 测试流检查录制、断线重连和 MP4 封装。运行完整测试需要上述依赖，并允许程序在本机回环地址监听。

```sh
F1_HLS_INTEGRATION=1 python3 -m unittest discover -s tests -v
```
