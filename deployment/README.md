# FRP 与 HTTPS 配置

家庭网关运行 CloudCompanion 和家用 frpc。VPS 运行 frps、独立的 frpc 访问端和 Caddy。下列文件全部使用示例域名及凭据占位符。

- `existing-frp/onecloud.append.toml` 追加到家庭网关现用 frpc 配置。原有 serverAddr、serverPort 和认证保持由部署者配置，勿重复追加同名代理。
- `existing-frp/frpc-visitor.example.toml` 是 VPS 上独立运行的 frpc 访问端配置。
- `existing-frp/Caddyfile` 将 HTTPS 8443 转发至 VPS 回环地址 18080。用 `caddy hash-password` 生成自己的登录密码哈希并替换占位符。

家用 frpc 的 serverAddr 填 VPS 域名，serverPort 与 frps 的 TCP 52433 对应。两端 STCP 的 secretKey 必须一致。FRP token 使用自己的值。

VPS 放行现用 frps TCP 52433、HTTPS TCP 8443 和媒体 UDP 8189。frps 如配置允许端口列表，将媒体 UDP 端口加入列表。容器部署需要发布相应 UDP 端口。

Caddy 示例使用内部 CA，客户端需信任部署者自己的根证书。也可按自己的域名和证书环境配置 TLS。

最后一个前台页面离开后控制连接按生命周期释放，最后一个媒体阅读者离开后按需 RTSP 和可选 FFmpeg 释放。掉线时另计租约及超时。

升级时将新源码放到独立目录，复制对应架构的 MediaMTX，停止旧 Python 服务后再启动新版。继续使用同一 Linux 用户、配对数据库路径和固定 HTTPS 入口。回退时停止新版并启动保留的旧目录。
