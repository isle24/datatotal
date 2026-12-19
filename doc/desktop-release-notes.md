Traffic Lens 0.7.0

- NAS 首页按需加载图表。手机工具栏更紧凑，支持浏览器前进、后退和收藏设置分区。用 `⌘ / Ctrl + K` 可直达通知渠道、容器保护等设置。
- NAS 历史可在趋势与明细间切换，支持单独显示上下行曲线。本机与 NAS 都可将流量明细导出为 CSV。
- 概览支持暂停、继续和清零阶段统计，继续时保留已有累计值。连接列表支持暂停刷新，搜索能匹配进程、PID、容器名、镜像和备注。
- 优化连接排行、进程统计和长期历史查询。修复关闭抓包时后台仍会启动 Go 采集进程的问题。
- 编辑 NAS 时仅修改名称会保留登录状态。通知地址与令牌不再回显，更换 AI 服务地址时需要重新提供或明确清除密钥。
- 配套 NAS 镜像为 `isle204/nas-traffic-lens:2026.12.19-1`，提供 `linux/amd64` 和 `linux/arm64`。已有用户保留原数据目录、端口和密码，新部署请在项目环境中设置 `DASHBOARD_PASSWORD`。

macOS Apple Silicon 下载 arm64 DMG，Intel Mac 下载 x64 DMG，Windows 下载 x64 setup.exe。

更新包使用 Traffic Lens 自动更新签名。Mac 安装包采用 ad-hoc 签名，Windows 安装包尚未采用 Authenticode 签名。
