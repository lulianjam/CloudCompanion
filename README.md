# CloudCompanion

当前版本 **1.1.0**。运行 `python3 cloudcar_web.py --version`，或查看网页「轮速微调」旁的版本标记。[更新记录](CHANGELOG.md)

通过树莓派或 OneCloud，在手机和电脑浏览器中遥控 CloudCompanion 小车，接收现场画面和可用音频。

## 功能

- 四向驾驶、停止、镜头俯仰、灯光和电量状态。
- 桌面、手机竖屏和横屏布局，可添加到手机主屏幕。
- 高清／标清码流切换、实际分辨率显示和失败恢复。
- WebRTC 音视频播放。默认静音，点按开启音频，H.264 直通。
- 一次性二维码配对、设备撤销、前台按需连接和驾驶指令租约。
- 原厂 EasyConfig Wi‑Fi 广播配网入口，发送前提示按车底 Reset。

## 信号拓扑

![CloudCompanion 小车遥控拓扑](docs/topology.png)

网页、配对、控制请求和 WHEP 信令经 HTTPS TCP 8443、VPS 访问端 frpc 和 STCP 到达家庭网关。网关用 TCP 80 向小车发控制指令，用 RTSP 554 获取媒体。

图中家庭网关与公网服务器之间的 TCP 52433 是 FRP 服务连接端口。媒体使用 FRP 的 UDP 代理，公网入口为 UDP 8189，浏览器通过 WebRTC 收到视频及可用音轨。拓扑中的端口可按部署环境调整。

## 运行环境

- 家庭网关需要 Python 3.9+ 和 SQLite。
- 网关与小车在可互访的家庭网络中，小车提供 TCP 控制和 RTSP。
- 视频使用独立 MediaMTX v1.21.4。
- OneCloud ARMv7 可运行应用内的安装脚本。树莓派 ARMv6 使用对应的官方 ARMv6 包。
- 公网接入示例使用 FRP 0.52.3 和 Caddy 2.10.2。

下载第三方程序时按设备架构选择官方发布包并核对校验值。

[MediaMTX 发布页](https://github.com/bluenviron/mediamtx/releases/tag/v1.21.4) · [FRP 发布页](https://github.com/fatedier/frp/releases/tag/v0.52.3) · [Caddy 发布页](https://github.com/caddyserver/caddy/releases/tag/v2.10.2)

## 快速开始

```bash
git clone git@github.com:lulianjam/CloudCompanion.git
cd CloudCompanion/apps/CloudCompanion-OneCloud_audio
```

在 ARMv7 Linux OneCloud 安装 MediaMTX。

```bash
python3 install_mediamtx.py
./mediamtx --version
```

使用自己的设备 IP 和已配置好的 HTTPS 入口启动。示例域名和内网地址需要替换，程序会交互询问 RTSP 密码。

```bash
python3 cloudcar_web.py --bind 127.0.0.1 \
  --car 192.168.1.100 --public-url https://car.example.com:8443
```

另一个终端使用同一 Linux 用户生成配对二维码。

```bash
python3 cloudcar_pair.py new https://car.example.com:8443
```

浏览器通过 Caddy 登录后扫描二维码。二维码有效期 5 分钟，配对会话有效期 30 天。访问数据库默认存放在运行用户的 `~/.local/state/cloudcar/pairing.sqlite3`。

```bash
python3 cloudcar_pair.py list
python3 cloudcar_pair.py revoke DEVICE_ID
```

自定义 `--state` 时，服务和配对工具使用同一路径。配对工具的 `--state` 放在子命令前。

局域网试运行可省略 `--public-url`，绑定家庭网卡地址并为该局域网入口另行配对。手机录入 Wi‑Fi 密码的配网入口要求已配置的 HTTPS。

## 视频与音频

默认 RTSP 路径为 `/cam1/h264`，辅助路径为 `/cam1/h264-1`。界面标注为高清和标清，实际像素以播放后的分辨率显示为准。

| 参数 | 行为 |
|---|---|
| `--audio direct` | 默认，协商浏览器支持的音轨 |
| `--audio off` | 仅请求视频 |
| `--audio opus` | Linux 上按需启动 FFmpeg，将音频转换为 Opus，H.264 使用 copy |
| `--rtsp-path /custom/path` | 自定义初始码流，界面提供「原画面」 |
| `--no-video` | 仅运行遥控服务 |

Opus 模式需要 PATH 中有支持 libopus 的 FFmpeg。弱性能设备优先实测直通模式。多人同时选择不同档位会按需拉取多路。

目前的网页功能提供小车声音下行。手机讲话上行和修改小车访问密码仍待接入。

## 左右轮微调

点击「轮速微调」，先架空车轮，分别填写左轮和右轮的 0–100 比例，点击「停车并应用」。只有收到小车成功回包才显示确认值，超时或断线会显示状态未知。设置期间锁定驾驶，关闭窗口、停止或页面离开会取消待处理设置。

向左跑偏可以略微降低右轮比例，向右跑偏可以略微降低左轮比例。每次建议只调 2–5，应用后再落地短距离测试。这些数值是原厂左右轮比例设置，当前固件是否持久保存需要实车确认。页面启动和重连不会自动下发数值，无法读取当前比例时显示未知。

## Wi‑Fi 配网

OneCloud 保持连接目标家庭网络。使用 `ip -br -4 addr` 查看网关地址，在原启动命令中追加 `--wifi-setup-ip 网关内网IPv4`，并确认系统可执行 `openssl`。

已配对浏览器打开固定 HTTPS 入口下的 `/wifi-setup`。先按车底 Reset 进入配网模式，再输入目标网络密码并开始。等待窗口最多 60 秒，收到回复后显示设备 IP 和 ID。确认该 IP 后更新 `--car`。

此流程依赖家庭网络能转发原厂组播配网数据，路由器隔离设置和有线到无线的组播转发需要现场确认。

## 手机使用

iPhone 在 Safari 的分享菜单中添加到主屏幕，开启作为网页 App 打开。Android Chrome 使用安装应用入口。若独立窗口提示配对，可粘贴新的完整配对链接。

方向键按住才动，松手、触点取消、旋转、后台和指令租约到期会触发停止处理。实车运动测试先架空车轮并确认场地条件。

## 测试与实车验证

从仓库根目录运行离线测试。

```bash
python3 -m compileall -q apps/CloudCompanion-OneCloud_audio
PYTHONPATH=apps/CloudCompanion-OneCloud_audio python3 -m unittest discover -s qa -p 'test_*.py' -v
node --check apps/CloudCompanion-OneCloud_audio/static/remote.js
node --check apps/CloudCompanion-OneCloud_audio/static/video.js
node --check apps/CloudCompanion-OneCloud_audio/static/wifi-setup.js
```

双流集成验证使用开发机上的 FFmpeg、MediaMTX、Chrome 和 Python 测试依赖。

```bash
python3 -m pip install playwright aiortc
python3 -m playwright install chromium
python3 qa/verify_audio_drive.py --mediamtx /path/to/mediamtx --dual-stream
python3 qa/verify_pairing_end_to_end.py --frp-dir /path/to/frp \
  --mediamtx /path/to/mediamtx --caddy /path/to/caddy --with-audio
```

曾用 Windows Chrome 158 和 Ubuntu WSL x86_64 验证合成流、模拟小车、双流选择、音频和链路释放。实车两路的像素、音轨和编码、Safari 真机、ARMv6 负载及广播配网仍需现场验证。测试中的 320×240 和 160×120 是合成源的像素。

## 公网部署

[部署配置说明](deployment/README.md) 提供 STCP、UDP 和 Caddy 示例。域名、登录口令、FRP token 和 STCP 密钥由部署者在设备上配置。

## 许可证

本项目原创代码采用 [MIT](LICENSE)。附带的 Python qrcode 保留其原有 BSD 许可证，见 [第三方声明](THIRD_PARTY_NOTICES.md)。
