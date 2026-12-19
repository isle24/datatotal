# NAS Traffic Lens

极空间 NAS 自带界面如果没有实时流量和公网累计统计，可以先考虑这些现成镜像：

| 方案 | 适合做什么 | 不足 |
| --- | --- | --- |
| [Netdata](https://learn.netdata.cloud/docs/netdata-agent/installation/docker) | 系统、网卡、容器、磁盘的实时监控很强，部署简单 | 进程级网络归因和“公网/内网阶段总量”不是核心能力 |
| [ntopng](https://www.ntop.org/guides/ntopng/installation.html) | 专业网络流量分析，按主机、协议、会话看流量 | 较重，进程名/PID 归因通常拿不到 |
| [vnStat + Web UI](https://github.com/vergoh/vnstat-docker) | 按网卡做日/月流量统计 | 没有进程、端口、实时连接归因 |

如果你要同时看公网、内网、每个网卡、进程、端口、使用时长和阶段时间内的公网总量，普通现成镜像通常不能完整覆盖，所以这里提供一个自研轻量服务。

## 功能

- 实时展示公网/内网的上下行速率。
- 展示每个网卡的公网、内网实时上下行和系统累计上下行。
- 展示公网累计上下行；公网累计来自抓包后的公网分类，避免直接读取系统网卡总量时混入内网和 Docker bridge 流量。
- 展示进程级累计流量、PID、命令行和使用时长。
- 展示连接与端口维度的协议、源、目标、进程、上下行总量和时长。
- 公网累计默认使用抓包分类后的公网流量，不读取系统网卡累计，因此不会混入内网、组播和 Docker bridge 的系统总流量。
- 支持访问密码、监控规则、SQLite 历史统计、日志目录映射。
- 支持监控中心和通知渠道模块，可按规则触发 Webhook、IYUU、MeoW 等渠道。
- 支持多厂商 AI 中心和按需 AI 分析；配置保存在设置页和 SQLite，不参与后台采集。
- AI 回复按安全 Markdown 展示，支持 `Enter` 发送和 `Shift+Enter` 换行。
- 上传总量新规则默认按自然日统计 WAN 上传，每条规则每日独立触发、跨天重新判断，当日通知标记跨服务重启保留；支持 `MB` / `GB` / `MB/s` / `GB/s` 可读单位，并保存告警证据和通知投递回执。
- Docker 容器保护支持单容器、多选及所有运行中容器，逐容器判断占用阈值、持续时间及冷却，重启次数不限；容器重建后继续匹配，采样异常显示原因。CPU 阈值按整机口径计算（100% = 全部 CPU 核心合计），单核口径数值单独保留供对照。
- 支持在页面可视化保存监控规则、通知渠道、消息模板和可热更新运行参数，配置写入 SQLite，重启后保留。
- 支持网卡/进程/连接筛选，连接表可按公网/内网、网卡、协议、方向、关键词、流量和时长过滤。
- 历史统计按今日、本周、本月、今年自然时间段聚合，用平滑曲线区分公网/内网、上行/下行。
- 系统页展示 CPU、内存、磁盘、温度和可用 GPU/NPU 信息；无法读取的硬件项会显示原因而不是猜测数值。
- Intel 核显通常不会被 `nvidia-smi` 识别；容器能看到 `/dev/dri` 时读取 i915 PMU 的各引擎 `*-busy` 事件算出利用率（`intel_gpu_top` 同源），并按引擎列出 Render/3D、Video、Video Enhance、Blitter、Compute。缺少 PMU 或 `perf_event_open` 权限时显示具体原因，`amdgpu` 则回退到 `gpu_busy_percent`。
- NPU 检测会读取 `/sys/class/accel`、`/dev/accel` 和 PCI 信息；Intel NPU 通过 `npu_busy_time_us` 计算利用率，并显示当前/最高频率、常驻显存、电源状态和调度模式。
- 温度会把 `coretemp`、`acpitz`、`nvme`、`drivetemp` 等原始传感器名整理成 CPU、主板/机箱、NVMe、硬盘等友好名称。
- 前端使用 Vue/Vite 构建为静态文件，后端只提供 API 和静态托管。
- 默认只返回并展示物理/主接口数据，切换到“全部接口”时才加载 Docker/veth/bridge 等虚拟接口。
- 默认页接口已拆分：概览轻量刷新，进程排行和连接明细按需独立加载，降低 500 和高负载风险。
- 可读取 Docker 容器端口映射并显示容器名，也可给容器端口添加自定义备注、手动端口、图标和访问方式。
- 内置常见 Docker 服务图标：qBittorrent、Redis、MySQL、MariaDB、PostgreSQL、MoviePilot、Nginx、MongoDB、Prometheus、Grafana、LinuxServer、Docker；自动按容器名、镜像名、Compose service 和别名匹配，用户上传或选择的图标优先。
- Docker 页支持容器搜索、端口搜索、图标上传和按需 CPU/内存/网络占用查看。
- Docker 页列表接口只返回容器摘要，端口/图标按容器单独加载，CPU/内存/网络统计只在点击“显示占用”后请求单个容器，页面离开后不继续刷新，减少 Docker socket 压力。
- Docker 端口会自动识别 Redis、MySQL、PostgreSQL、MongoDB、SSH、Web 等常见服务；非 Web 端口默认只复制地址，不直接 HTTP 打开。

## 部署

在仓库根目录的 Bash 终端执行。NAS 图形界面部署时，请在项目环境变量中设置 `DASHBOARD_PASSWORD`。

```bash
(
  read -rs -p '访问密码 ' DASHBOARD_PASSWORD
  printf '\n'
  export DASHBOARD_PASSWORD
  docker compose up -d --build
)
```

然后访问：

```text
http://NAS-IP:8088
```

推荐 compose 只需要保留端口、密码和三个持久化挂载：

```yaml
services:
  nas-traffic-lens:
    image: isle204/nas-traffic-lens:latest
    container_name: nas-traffic-lens
    restart: unless-stopped
    network_mode: host
    pid: host
    platform: linux/amd64
    privileged: true
    environment:
      APP_PORT: "8088"
      DASHBOARD_PASSWORD: "${DASHBOARD_PASSWORD:?请在部署环境设置 DASHBOARD_PASSWORD}"
    volumes:
      - ./data:/data
      - ./logs:/logs
      - /var/run/docker.sock:/var/run/docker.sock:ro
```

如果 8088 端口被占用，修改 `APP_PORT`。新版模板不提供默认密码，已有实例升级保留原有环境变量和挂载。

## amd64 打包

极空间 Z425 是 x64 架构，compose 已经固定：

```yaml
platform: linux/amd64
```

如果你在 Z425 本机上构建，直接执行部署命令即可。如果你在 Apple Silicon Mac 或其他非 amd64 机器上打包给 Z425 使用，建议同时打固定版本和 `latest` 两个 tag：

```bash
VERSION=$(cat VERSION)

docker buildx build --platform linux/amd64 \
  -t isle204/nas-traffic-lens:${VERSION} \
  -t isle204/nas-traffic-lens:${VERSION}-amd64 \
  -t isle204/nas-traffic-lens:amd64 \
  -t isle204/nas-traffic-lens:latest-amd64 \
  -t isle204/nas-traffic-lens:latest \
  --load .
docker save isle204/nas-traffic-lens:${VERSION} isle204/nas-traffic-lens:${VERSION}-amd64 isle204/nas-traffic-lens:amd64 isle204/nas-traffic-lens:latest-amd64 isle204/nas-traffic-lens:latest -o nas-traffic-lens-amd64.tar
```

把 `nas-traffic-lens-amd64.tar` 导入极空间 Docker 后，镜像架构就是 `linux/amd64`。

日常 amd64 NAS 部署推荐使用 `latest`，文档和 compose 不需要每次跟着版本号修改。遇到缓存、回滚或需要确认版本时，再改用固定版本 tag。你手动推送时应同时推送固定版本、架构 tag、`latest-amd64` 和 `latest`。arm64 使用对应的 `latest-arm64`，不能与 amd64 共用同一个单架构 `latest`。

ARM64 本地打包：

```bash
docker buildx build --platform linux/arm64 \
  -t isle204/nas-traffic-lens:${VERSION}-arm64 \
  -t isle204/nas-traffic-lens:arm64 \
  -t isle204/nas-traffic-lens:latest-arm64 \
  --load .
docker save isle204/nas-traffic-lens:${VERSION}-arm64 isle204/nas-traffic-lens:arm64 isle204/nas-traffic-lens:latest-arm64 -o nas-traffic-lens-arm64.tar
```

你手动推送时可以按架构分别推送：

```bash
VERSION=$(cat VERSION)

docker push isle204/nas-traffic-lens:${VERSION}
docker push isle204/nas-traffic-lens:${VERSION}-amd64
docker push isle204/nas-traffic-lens:amd64
docker push isle204/nas-traffic-lens:latest-amd64
docker push isle204/nas-traffic-lens:latest
docker push isle204/nas-traffic-lens:${VERSION}-arm64
docker push isle204/nas-traffic-lens:arm64
docker push isle204/nas-traffic-lens:latest-arm64
```

仓库也提供了统一推送脚本 `scripts/push-docker.sh`，会读取根目录 `VERSION`，推送两个架构 tag，并创建多架构版本 tag 和 `latest`：

```bash
./scripts/push-docker.sh
```

先查看将执行的命令：

```bash
DRY_RUN=1 ./scripts/push-docker.sh
```

脚本默认使用 `orbstack` context；如果本机使用其他 context，设置 `DOCKER_CONTEXT` 覆盖即可。执行前请先完成 Docker Hub 登录：

```bash
docker --context orbstack login
```

推送脚本默认使用宿主机代理 `http://127.0.0.1:10808`，可覆盖或关闭：

```bash
DOCKER_PUSH_PROXY=http://127.0.0.1:10808 ./scripts/push-docker.sh
DOCKER_PUSH_PROXY_ENABLED=false ./scripts/push-docker.sh
```

脚本设置的是 Docker CLI/buildx 的代理。若 OrbStack daemon 仍使用自己的代理，需要在 OrbStack 中配置宿主机网关地址，通常为 `host.lima.internal:10808`。

页面和 API 显示的版本号来自镜像内 `/app/VERSION`，源码对应根目录 `VERSION` 文件。发新版时先更新 `VERSION`，再按同一个版本号打 Docker tag。

推送到 Docker Hub 后，NAS 端可以直接使用项目里的 `docker-compose.nas.yml`：

```bash
docker compose -f docker-compose.nas.yml up -d
```

## 配置方式

普通用户不需要把所有默认值写进 compose。监控规则、通知渠道、消息模板、采样与历史保留、连接窗口、阶段统计和 Docker 自动发现都可以在设置页面修改，并保存到 SQLite。首次启动使用代码默认值，之后 SQLite 值优先。

### AI 中心

“设置”页可以启用 AI 服务并选择内置厂商：OpenAI、Claude、DeepSeek、Kimi、Qwen、MiniMax 或自定义兼容接口。除 Claude 使用 Anthropic 原生 API 外，其余厂商使用 OpenAI-compatible API。DeepSeek 默认使用官方 `https://api.deepseek.com` 和 `deepseek-v4-flash` 预设。DeepSeek 官方的 1M 指上下文窗口，单次最大输出为 384K Token，即 `393216`；本项目预设会直接使用该最大输出值。超大输出会增加等待时间、内存和费用，建议按实际场景调低。Base URL 和模型均可覆盖默认值；“读取模型”会由后端请求当前厂商的 `/models`，短缓存 60 秒后显示可选模型，不支持 `/models` 时可以手动输入。

AI 是显式按需功能：只有点击分析或发送对话时才请求配置的服务，不在采集线程中运行。网页默认以 SSE 流式显示回答，后端同时保留普通 JSON 响应。请求超时默认 60 秒、可配置范围为 5 到 180 秒。流式 `done` 事件会返回 `finishReason` 和 `truncated`，达到输出上限或连接提前关闭时页面会提示，不再静默显示半截回答。后端发送的是有限聚合摘要，不发送完整连接明细原始表；摘要包括当前概览、日/周/月/年历史、进程排行、最多 50 个 Docker 容器、系统状态、规则和最近告警。API Key 只保存在 SQLite 并以掩码形式返回，请保护 `./data` 目录，不要把真实 Key 写进 compose 或文档。模型读取同样由后端代理，API Key 不会暴露给浏览器；读取失败不会阻止手动保存模型。

AI 中心的“设置助手”支持自然语言生成设置预览。例如输入“采样间隔改为 2 秒，并开启 Docker 自动发现”，页面会列出路径、原值、新值、风险和过期时间；点击“确认应用”后才会一次性保存，取消则不产生变更。proposal 默认 10 分钟有效、只能应用一次，服务重启后失效，且会检查预览期间设置是否被其他方式修改。可配置范围包括运行参数、监控规则、通知渠道非敏感字段、容器保护、Docker 端口标签/内置图标和 AI 偏好。

设置助手不能读取或修改 Dashboard 密码、AI API Key、Webhook/IYUU/MeoW Token、Docker socket、数据库路径、日志路径、环境变量，也不能执行 SQL、宿主命令或 Docker 命令。API Key 和通知凭据仍需通过设置表单人工填写；模型只能收到去除凭据的聚合配置和统计摘要。

Docker 图标由镜像内置并通过 `GET /api/docker/icons` 返回，不依赖外部 CDN。当前支持 qBittorrent、Redis、MySQL、MariaDB、PostgreSQL、MoviePilot、Nginx、MongoDB、Prometheus、Grafana、LinuxServer、Docker；`qbittorrent-nox`、`qb`、`moviepolite`、`postgres` 等常见写法会自动归一化。用户自定义上传图标或显式选择 `iconKey` 会覆盖自动匹配。

下面的环境变量仅用于启动边界、首次启动默认值和高级诊断覆盖：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `APP_PORT` | `8088` | Web 服务端口 |
| `DASHBOARD_PASSWORD` | 模板必填 | 登录密码，通过部署环境提供 |
| `DB_PATH` | `/data/traffic.db` | SQLite 历史数据路径 |
| `LOG_DIR` | `/logs` | uvicorn 访问日志和错误日志目录 |
| `UVICORN_ACCESS_LOG` | `false` | 是否记录每次 HTTP 访问日志，默认关闭以减少写盘 |
| `FILE_LOG` | `true` | 是否写入日志文件；设为 `false` 时直接输出到容器控制台 |
| `CONSOLE_LOG` | `true` | 是否把文件日志同步输出到容器控制台 |
| `COLLECTOR_PROFILE` | `balanced` | 采集档位：`low` 低负载近似公网总量、`balanced` Go/libpcap 优先、`diagnostic` 诊断模式 |
| `COLLECTOR_MODE` | `auto` | 采集后端：`auto`/`golibpcap`/`python`/`off`；`ebpf` 当前为实验提示并回退 Go |
| `GO_COLLECTOR_ENABLED` | `true` | 是否允许启动 Go libpcap 外部采集器 |
| `ENABLE_PACKET_CAPTURE` | `true` | 是否启用抓包归因；关闭后公网阶段和进程流量会不可用或变少 |
| `CAPTURE_INTERFACES` | 自动 | 指定抓包网卡，逗号分隔；设置为 `all` 才抓所有启用接口 |
| `CAPTURE_MAX_EVENTS_PER_SECOND` | `2000` | 抓包每秒精确记录阈值，超过后动态抽样并按倍率折算 |
| `CAPTURE_SAMPLE_RATE` | `1` | 固定抓包采样率，`1` 表示不固定抽样 |
| `CAPTURE_DYNAMIC_SAMPLE` | `true` | 高包量时是否自动抽样并按倍率折算流量 |
| `CAPTURE_MAX_SAMPLE_RATE` | `50` | 动态抽样最大倍率 |
| `ENABLE_SYSTEM_TRAFFIC_CALIBRATION` | `true` | 抓包统计明显低于系统网卡计数时，用系统计数补齐总量 |
| `SYSTEM_TRAFFIC_CALIBRATION_THRESHOLD` | `1.25` | 系统网卡增量超过抓包增量多少倍时触发校准 |
| `SYSTEM_TRAFFIC_CALIBRATION_MIN_BYTES` | `262144` | 单次校准最小系统增量，避免小流量抖动 |
| `SYSTEM_TRAFFIC_CALIBRATION_MAX_FACTOR` | `20` | 单次校准最大补齐倍率 |
| `SYSTEM_TRAFFIC_CALIBRATION_ASSUME_WAN` | `false` | 抓包没有公网/内网比例时是否默认补到公网 |
| `MAX_RATE_HISTORY_POINTS` | `180` | 内存实时速率诊断点数，历史图表使用 SQLite |
| `HISTORY_RETENTION_DAYS` | `400` | SQLite 历史数据保留天数 |
| `ENABLE_DOCKER_DISCOVERY` | `true` | 首次启动的 Docker 发现默认值；之后可在设置页面修改 |
| `DOCKER_LIST_CACHE_SECONDS` | `20` | Docker 容器列表缓存秒数，避免频繁扫 socket |
| `DOCKER_STATS_CACHE_SECONDS` | `5` | 单容器 stats 缓存秒数，只对已点开“显示占用”的容器生效 |
| `DOCKER_WEB_PROBE_TTL_SECONDS` | `86400` | 端口是否 Web 的探测缓存秒数 |
| `DOCKER_WEB_PROBE_TIMEOUT` | `1` | 单次 Web 端口探测超时秒数 |
| `DOCKER_API_MAX_BYTES` | `2097152` | 单次 Docker socket 响应最大读取字节 |
| `PROCESS_RECENT_SECONDS` | `180` | 30 秒进程排行的内存缓存窗口 |
| `MAX_CONNECTION_TRACKED` | `10000` | 抓包连接缓存硬上限，超过后淘汰最久未活跃连接 |
| `MAX_PROCESS_TRACKED` | `2048` | 进程累计缓存硬上限 |
| `MAX_PORT_TRACKED` | `4096` | 端口累计缓存硬上限 |
| `MAX_DOCKER_CACHE_ENTRIES` | `512` | Docker stats 和 Web 探测缓存条目上限 |
| `MAX_DOCKER_ICON_DATA_CHARS` | `2097152` | 单个 Docker 图标 data URL 最大字符数 |
| `LOGIN_MAX_ATTEMPTS` | `10` | 单个客户端登录失败次数上限 |
| `LOGIN_LOCK_SECONDS` | `300` | 登录失败达到上限后的限制时间 |
| `ALERT_WAN_TX_BPS` | `0` | 兼容旧监控规则：公网上传速率阈值，单位 B/s |
| `ALERT_WAN_TX_MBPS` | 空 | 可读的持续上传默认阈值，单位 MB/s；旧字节变量优先 |
| `ALERT_WAN_TX_SECONDS` | `0` | 默认监控规则：高上传持续秒数 |
| `ALERT_STAGE_TX_BYTES` | `0` | 兼容旧阶段上传规则，单位 B；首页不再展示阶段公网 |
| `ALERT_STAGE_TX_GB` | 空 | 可读的阶段上传默认阈值，单位 GB |
| `ALERT_DAILY_TX_BYTES` | `0` | 兼容旧每日公网上传上限，单位 B |
| `ALERT_DAILY_TX_GB` | 空 | 可读的每日公网上传默认阈值，单位 GB |
| `ALERT_NOTIFY_CHANNEL` | `webhook` | 默认通知渠道类型，支持 `webhook`、`iyuu`、`meow` |
| `ALERT_WEBHOOK_URL` | 空 | 默认 Webhook 地址，设置后启用默认通知渠道 |
| `ALERT_WEBHOOK_TIMEOUT` | `5` | 默认通知渠道超时，单位秒 |
| `CONNECTION_ACTIVE_SECONDS` | `120` | 连接数统计窗口，越小越接近路由器“当前会话数” |
| `CONNECTION_RETENTION_SECONDS` | `900` | 连接明细缓存保留时长 |
| `AUTO_START_STAGE` | `true` | 兼容旧阶段统计逻辑，首页不再展示阶段公网 |
| `CONNECTION_COUNT_SOURCE` | `conntrack` | 首页连接数来源，支持 `conntrack`、`socket`、`capture` |
| `CONNTRACK_REFRESH_SECONDS` | `30` | conntrack 连接数刷新间隔，单位秒 |
| `CONNTRACK_COUNT_MODE` | `active` | conntrack 计数模式，`active` 只算活跃会话，`raw` 算原始表条目 |
| `CONNTRACK_TCP_STATES` | `ESTABLISHED` | active 模式下计入的 TCP 状态，逗号分隔 |
| `CONNTRACK_UDP_REQUIRE_ASSURED` | `true` | UDP 默认只统计双向确认会话，减少组播/残留条目 |
| `CONNTRACK_INCLUDE_UNREPLIED` | `false` | 是否把未回应连接纳入 active 统计 |
| `CONNTRACK_MIN_TIMEOUT_SECONDS` | `3` | active 模式下最小剩余超时时间 |
| `CONNTRACK_MAX_LINES` | `30000` | 首页连接数每次最多扫描 conntrack 行数 |
| `CONNTRACK_SCAN_SECONDS` | `1` | 首页连接数每次最多扫描秒数 |
| `CONNTRACK_CONNECTION_MAX_LINES` | `30000` | 连接弹窗明细每次最多扫描 conntrack 行数 |
| `CONNTRACK_CONNECTION_SCAN_SECONDS` | `1.5` | 连接弹窗明细每次最多扫描秒数 |
| `SOCKET_REFRESH_SECONDS` | `60` | socket/进程归属刷新间隔 |
| `PROC_SCAN_TIMEOUT_SECONDS` | `1` | 扫描 `/proc` socket 到进程归属的单次时间预算 |
| `MAX_PROC_FD_LINKS` | `60000` | 单次最多读取的进程 fd 链接数 |
| `MAX_PROC_NET_LINES` | `60000` | 单个 `/proc/net/*` 文件最多读取行数 |

端口、密码、数据库路径、日志路径、Docker socket 和抓包接口属于部署边界；其余常用配置优先在设置页面修改。

## 通知渠道和模板

`/api/settings` 仅提供 `urlHost`、`urlConfigured` 和 `tokenConfigured` 供显示。地址和令牌字段返回空字符串。更新相同 ID 和类型时，留空保留原值。需要清除时将渠道 ID 放入 `clearUrls` 或 `clearTokens`。提交 `expectedRevision` 可防止覆盖其他客户端的改动，版本来自 `monitor.channelsRevision`。收到 HTTP 409 后请重新加载并核对草稿。

通知渠道支持：

- `webhook`：向自定义 URL `POST application/json`，包含 `title`、`text`、`url`、`alert` 和渠道信息。
- `iyuu`：按 IYUU 文档请求 `https://iyuu.cn/{token}.send`，发送 `text` 和 `desp`。
- `meow`：按 MeoW 文档请求 `https://api.chuckfang.com/{昵称}`，POST JSON：`title`、`msg`、`url`，并通过 query 传 `msgType`、`htmlHeight`。

标题、正文和跳转 URL 都支持模板变量：

```text
{app} {version} {channel_id} {channel_name} {channel_type}
{alert_id} {rule_id} {rule_name} {message} {severity}
{value} {threshold} {timestamp} {iso_time}
{value_human} {threshold_human}
```

例如：

```text
标题：{app} {rule_name}
正文：告警：{message}
当前值：{value_human}
阈值：{threshold_human}
时间：{timestamp}
```

`{value}`、`{threshold}` 保留原始字节/速率数值以兼容旧模板；`{value_human}`、`{threshold_human}` 是可读格式，例如 `96.3 GB`、`50 GB`。每日规则持续时间为 `0` 表示达到阈值后立即触发，不是关闭规则。

### 上传告警证据和日期回溯

每日公网规则每个 SQLite 持久化周期检查一次当天 `wan.txBytes`。触发时会在 `alert_evidence` 保存有限大小的日期、窗口、阈值、Top 网卡、Top 进程、活跃公网连接和 Docker 归属；异步通知结束后再写入每个渠道的成功或失败回执。

页面“监控中心 -> 上传异常记录”调用 `GET /api/diagnostics/upload?date=YYYY-MM-DD`。AI 在问题包含日期时会自动带入同一份有上限的聚合数据，但不能执行任意 SQL 或宿主命令。旧版本没有进程聚合或通知回执时，页面会明确标记无法回溯，不会把整日网卡总量冒充进程归因。

## 公网累计统计

首页“公网累计”统计抓包分类后的公网下行/上行，不是系统网卡累计值。系统累计会包含内网复制、Docker bridge、组播/广播等流量，不能代表真实公网消耗；公网累计更适合判断是否存在异常下载或偷跑上传。
- 如果你确实不想默认统计，设置 `AUTO_START_STAGE=false`。

## 数据和日志映射

compose 默认映射：

```yaml
volumes:
  - ./data:/data
  - ./logs:/logs
```

- SQLite 数据在 `./data/traffic.db`。
- 每次启动会在 `./data/backups/` 创建数据库快照，默认保留最近 7 份。
- 日志在 `./logs/uvicorn.log` 和 `./logs/uvicorn-error.log`。
- 默认也会把这两个日志同步到容器控制台，方便在极空间 Docker 页面直接排查重启和 500 错误。若只想写文件，可设置 `CONSOLE_LOG=false`。
- 清历史统计请在“设置 → 历史数据维护”中操作，只清除网卡和进程流量历史，保留配置、图标、AI 对话和告警证据。不要删除 `./data/traffic.db`。
- 清运行日志可以直接删除 `./logs/*.log`，重启容器后会重新生成。
- 更新镜像时必须继续映射原来的 `./data:/data`；否则容器会创建新的空数据库，页面中的规则、通知渠道和容器保护规则会显示为默认值。可用 `docker inspect` 检查 Mounts，`GET /api/settings` 的 `settingsRecovery` 可查看配置恢复警告。

## Docker 权限说明

这个服务需要看到宿主机网络和宿主机进程 socket，因此 compose 使用：

- `network_mode: host`：让容器抓宿主机网卡流量。
- `pid: host`：让容器读取宿主机进程 `/proc`，用于把端口关联到进程。
- `privileged: true`：允许原始 socket 抓包。

如果你的 NAS Docker 管理器不允许 `privileged`、host 网络或 host PID，服务仍可能启动，但只能看到容器自己的网络，进程归因也会明显不完整。

## 网卡选择

默认只抓推荐的物理/主网卡，虚拟网卡仍显示系统计数，但不默认抓包。这样能避免 `veth*`、`br-*`、`docker0`、`ifb0` 等虚拟接口重复统计同一份流量，也能降低 CPU 占用。

页面默认只请求物理/主接口视图。需要排查 Docker 网桥、veth、IFB 或其他虚拟接口时，在“网卡实时情况”里把接口类型切到“全部接口”，此时 `/api/snapshot` 才会返回全量接口数据。

如果只想抓某些网卡，在 `docker-compose.yml` 中设置：

```yaml
environment:
  CAPTURE_INTERFACES: "eth0,br0"
```

如果确实要抓所有启用网卡：

```yaml
environment:
  CAPTURE_INTERFACES: "all"
```

极空间设备实际网卡名可能是 `eth0`、`br0`、`bond0`、`docker0` 等，可以进 NAS 终端执行：

```bash
ip link
```

## Docker 容器识别和备注

连接表会优先显示 Docker 容器名、镜像名和端口映射。推荐 compose 默认映射 Docker socket：

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock:ro
```

Docker 自动发现默认开启，也可以在设置页面关闭。Docker socket 应视为主机级控制权限：`:ro` 只限制挂载点的文件系统写入，不会把 Docker API 变成只读；容器保护会通过它执行 `restart`/`stop`。请使用强登录密码并只在可信内网部署。不需要 Docker 功能时，关闭自动发现并删除该挂载。

如果极空间 UI 不允许映射 Docker socket，服务仍然可用，只是容器名自动识别会缺失。新版会把 Docker 发现失败降级为空，不应该导致容器重启。可以通过 `/api/health` 或 `/api/snapshot` 里的 `containerStatus` 查看是否启用、socket 路径和识别到的端口数量。

Docker 页现在支持：

- 搜索容器名、镜像名、端口、服务类型和备注。
- 容器列表优先轻量返回；端口、图标会按容器详情接口补齐，避免 `/api/docker/containers` 一次性返回所有重数据。
- 查看容器基础占用：CPU、内存、Docker API 统计的网络收发总量。这个统计只在点击某个容器的“显示占用”后读取，并只在 Docker 页面打开时刷新。
- 给容器上传 PNG/JPG/WebP 图标，图标会以 data URL 形式保存在 SQLite；为了安全不接受 SVG。
- 给每个端口设置备注、服务类型、访问方式、Web 协议和路径。
- host 网络模式容器一般不会在 Docker API 里出现发布端口，可以在 Docker 页手动添加端口。
- Redis、MySQL、PostgreSQL、MongoDB、SSH、MQTT 等非 Web 端口默认显示“复制地址”；TCP 端口可手动点“探测”做一次 HTTP/HTTPS 请求，探测结果会缓存，识别为 Web 后才显示“打开”按钮。

Docker 相关接口拆分为：

- `GET /api/docker/containers`：轻量容器列表，不读取 stats。
- `GET /api/docker/containers/{id}`：单容器端口、图标和详情。
- `GET /api/docker/containers/{id}/stats`：单容器 CPU/内存/网络统计，按需调用。
- `POST /api/docker/ports/probe`：单端口 Web 探测，带缓存。
- `GET /api/docker/icons`：返回镜像内置的常见 Docker 服务图标清单，不访问外部 CDN。

AI 相关接口：

- `GET /api/settings/ai`：读取不含完整 API Key 的 AI 配置。
- `POST /api/settings/ai`：保存 AI 配置；空 API Key 或掩码值会保留已保存 Key。
- `GET /api/ai/models`：使用已保存配置读取模型列表。
- `POST /api/ai/models`：使用当前表单配置读取模型列表，不写入 SQLite，适合首次填写 Key 或切换厂商后直接读取。
- `POST /api/ai/analyze`、`POST /api/ai/chat`：显式触发 AI 分析或对话，默认返回兼容旧客户端的 JSON。
- `POST /api/ai/analyze?stream=true`、`POST /api/ai/chat?stream=true`：返回 `text/event-stream`，事件类型为 `delta`、`done` 或 `error`。
- `GET /api/ai/history`：读取 SQLite 中最近 100 条 AI 对话/分析消息。
- `DELETE /api/ai/history`：清空已保存的 AI 消息。
- `GET /api/ai/configure/schema`：返回设置助手允许修改的非敏感字段和约束。
- `POST /api/ai/configure`：根据自然语言生成短时有效的配置变更预览，不写入设置。
- `POST /api/ai/configure/apply`：确认应用服务端生成的 proposal，单次使用并检查设置是否已变化。

## GPU / NPU 和温度

Intel Ultra 5 125H 的核显通常通过 `/dev/dri` 暴露。要让容器看到核显设备，可以在 compose 中增加：

```yaml
devices:
  - /dev/dri:/dev/dri
```

`privileged: true` 已经包含全部设备节点，不需要重复写 `devices`。

核显利用率来自内核 i915 PMU：服务端用 `perf_event_open` 打开 `/sys/bus/event_source/devices/i915/events/*-busy`，每 2 秒采样一次，用两次采样之间的忙碌时间除以硬件计时得出百分比。这条路径和 `intel_gpu_top` 完全一致，因此需要：

- 内核带 i915 PMU（5.8+ 常见），
- 容器能看到 `/sys` 和 `/dev/dri`，
- `privileged: true` 或至少 `CAP_PERFMON`，否则 `perf_event_open` 会被拒绝。

任一条件不满足时会显示对应原因（未找到 PMU / 权限被拒绝 / 未见 `/dev/dri`），`amdgpu` 与 `radeon` 则回退到驱动自带的 `gpu_busy_percent`。

NPU/AI Boost 取决于宿主机驱动和设备节点。若宿主存在 `/dev/accel`，可尝试增加：

```yaml
devices:
  - /dev/accel:/dev/accel
```

Intel NPU（`intel_vpu` 驱动）利用率来自 `/sys/class/accel/*/device/npu_busy_time_us`，内核文档说明该计数即用于计算 NPU 利用率，推荐 1 秒左右读取一次；系统页同时显示 `npu_current_frequency_mhz`、`npu_max_frequency_mhz`、`npu_memory_utilization`（单位字节）、`power_state` 和 `sched_mode`。内核低于 6.11 或未暴露该属性时会给出提示；只在 PCI 中可见的 NPU 会显示“PCI 可见但设备节点未映射”。

利用率由后台采样线程每 2 秒更新一次，接口本身不做阻塞采样，因此 `/api/system` 的响应时间不受影响；第一次请求会等待一个约 300 毫秒的采样窗口以给出即时读数。

温度显示优先使用宿主暴露给容器的 `psutil.sensors_temperatures()`。页面会把常见原始名转换为更容易看的名称：

- `coretemp` / `k10temp`：CPU。
- `acpitz` / `thermal_zone`：主板/机箱。
- `nvme`：NVMe 盘。
- `drivetemp` / `hddtemp`：硬盘。

系统页的“风扇转速”使用宿主暴露的 `psutil.sensors_fans()` / Linux hwmon 数据，所有可读到的风扇都会单独显示，包含 CPU 风扇、系统风扇、机箱风扇和辅助风扇，并以 RPM（转/分）展示。若页面显示“当前环境未暴露风扇转速传感器”，通常是宿主没有加载 hwmon 风扇驱动，或容器运行环境没有暴露对应的 `/sys` 传感器；应用不会用估算值冒充真实转速。

页面里仍可给已识别的容器端口添加备注，备注保存在 SQLite 的 `labels` 表中。

## 性能优化

- 默认不抓虚拟接口，减少重复包和 CPU 占用。
- 进程 socket 映射改为后台定时刷新，不再在每个包路径里扫描 `/proc`。
- SQLite 只保存分钟级聚合，不保存原始包。
- 连接/端口缓存会定期清理长时间不活跃项。
- 进程、连接、端口排行只在页面请求快照时排序，不在每秒采样循环里排序。
- 默认关闭 uvicorn 访问日志，避免 2 秒轮询持续写盘。
- conntrack 和 `/proc` 扫描都有行数上限和时间预算，超过后返回截断状态，优先保护 Docker 引擎和宿主稳定。
- 抓包有每秒精确记录阈值，超过后动态抽样并按倍率折算，避免迅雷、BT 等高包量下载被硬丢包漏统。
- 抓包统计明显低于系统网卡计数时，会按已识别到的公网/内网比例补齐总量；补齐状态可在 `/api/diagnostics` 的 `calibration` 中查看。

高速下载仍偏低时，优先看 `/api/diagnostics`：

- `capture.sampledEvents` / `capture.weightedBytes`：是否触发抽样折算。
- `calibration.interfaces`：是否触发系统网卡计数补齐。

如果 NAS CPU 余量足，可以把 `CAPTURE_MAX_EVENTS_PER_SECOND` 提到 `5000`，或把 `CAPTURE_MAX_SAMPLE_RATE` 提到 `100`。

如果宿主或 Docker 引擎负载异常，可以先在设置页面关闭 Docker 自动发现，再用高级覆盖定位压力来源：

```yaml
CONNECTION_COUNT_SOURCE: "socket"
ENABLE_PACKET_CAPTURE: "false"
FILE_LOG: "false"
```

这个模式会牺牲公网阶段统计、进程流量归因和 Docker 自动发现，但能快速判断问题是否来自 conntrack、抓包或 Docker socket。

## 连接数口径

首页的“公网/总连接数”默认读取宿主机 `conntrack` 的活跃会话：

- 能读到 `/proc/net/nf_conntrack` 或 `/proc/net/ip_conntrack` 时，默认只统计 TCP `ESTABLISHED` 和已确认 UDP，会更接近路由器“当前连接数”。
- 页面会同时显示原始 conntrack 条目数，方便判断内核表里是否有大量 `TIME_WAIT`、`UNREPLIED`、UDP 残留或 P2P 条目。
- 读不到 conntrack 时，优先回退到宿主机 socket，再回退到抓包活跃连接。
- 如果你想看内核原始表总量，把 `CONNTRACK_COUNT_MODE` 改成 `raw`。

点击首页“公网/总连接数”默认打开 `conntrack` 活跃会话列表；点击网卡速率或进程卡片时，默认打开抓包归因明细，以便看到进程、PID、容器和备注。

## 公网/内网判断

服务按 IP 地址分类：

- 双方都是局域网、本机、链路本地、组播、广播或保留地址时，记为内网。
- 只要有一端不是私有地址，记为公网。

私有地址包括：

- `10.0.0.0/8`
- `172.16.0.0/12`
- `192.168.0.0/16`
- `127.0.0.0/8`
- `169.254.0.0/16`
- `224.0.0.0/4`、`239.255.255.250` 等组播/SSDP 发现流量
- `255.255.255.255/32`
- `fc00::/7`
- `fe80::/10`
- `ff00::/8`

例如 `192.168.3.11:1900 -> 239.255.255.250:1900` 是 SSDP 组播发现流量，新版本会归为内网，不会计入公网。已写入 SQLite 的旧历史聚合无法反推源/目标 IP，因此旧误分类数据不会自动重算；需要重新统计时，使用设置页面的历史清理功能，保留数据库内其他配置和证据。

## 局限

- 进程归因依赖 `/proc/net/tcp*`、`/proc/net/udp*` 和 `/proc/<pid>/fd` 的 socket inode。短连接结束太快时，可能只显示为 `unknown`。
- 加密流量不影响计量，但不会解析应用层域名。
- 如果流量经过 Docker bridge、虚拟网卡或硬件卸载，系统网卡累计值和抓包累计值可能不完全一致。
- UDP 无连接场景的进程归因比 TCP 更容易缺失。
- 极空间系统如果限制容器抓包权限，会自动回退 Python 或低负载系统计数；需要进程归因时优先确认 `privileged: true`、`network_mode: host` 和抓包接口权限。

## 采集后端架构与低负载模式

从 v2026.06.26-4 起，生产镜像默认使用 Go + libpcap，失败时自动回退 Python Scapy。eBPF 源码保留为实验方向，但当前镜像不构建、不启动 eBPF，避免半成品路径影响部署。

### Go + libpcap 采集（默认）

- Go 编译为原生二进制，无 GC 停顿，goroutine channel 替代 Python RLock
- gopacket (libpcap CGO 绑定) 抓包，直接读取 `/proc/net/dev` 做系统计数器
- 与 Python 方案逻辑对等（动态抽样、进程归因、conntrack），但消除了 Python GIL 和解释器开销
- **要求**：Linux，libpcap 可用
- **源码**：[`go-collector/`](../server/go-collector/)（Go module，独立编译为二进制）
- 启动为独立 HTTP 服务（仅监听 127.0.0.1:18088），Python 后端通过内部 HTTP 调用其 API；不对局域网开放

### Python Scapy（自动回退）

- 原方案完整保留，Go 不可用时自动激活
- 所有流量统计、连接归因逻辑不变

### 三个采集档位

| 档位 | 推荐用途 | 行为 | 取舍 |
|---|---|---|---|
| `low` | 长期常驻、只看公网总量，追求接近宝塔的低负载 | 不启动 Go 和 Scapy 抓包，只用物理/默认网卡系统计数按公网近似累计 | 无进程、端口、连接归因，公网/内网无法精确拆分 |
| `balanced` | 默认推荐 | Go libpcap 优先，失败回退 Python Scapy | 保留公网/内网、进程、端口、连接归因 |
| `diagnostic` | 短时间排查偷跑和异常连接 | 与 balanced 一样保留详细采集，建议配合更短刷新或更高采样阈值 | CPU 开销高于 low |

低负载示例：

```yaml
COLLECTOR_PROFILE: "low"
COLLECTOR_MODE: "off"
ENABLE_PACKET_CAPTURE: "false"
```

平衡模式示例：

```yaml
COLLECTOR_PROFILE: "balanced"
COLLECTOR_MODE: "auto"
GO_COLLECTOR_ENABLED: "true"
ENABLE_PACKET_CAPTURE: "true"
```

### 容器内自动选择

入口脚本 [`entrypoint.sh`](../server/entrypoint.sh) 按优先级探测：

```bash
# 强制指定模式
COLLECTOR_MODE=auto       # 自动：Go libpcap，不可用回退 Python
COLLECTOR_MODE=golibpcap  # 强制 Go libpcap
COLLECTOR_MODE=python     # 禁用外部 Go，使用 Python Scapy
COLLECTOR_MODE=off        # 不启动外部 Go，也不启动 Python 抓包
COLLECTOR_MODE=ebpf       # 实验占位：当前生产镜像提示后回退 Go

# Go collector HTTP 端口
GO_COLLECTOR_PORT=18088

# 二进制路径（Docker 镜像内默认）
GO_COLLECTOR_BIN=/app/bin/go-collector
```

Python 后端探测方式：`GO_COLLECTOR_URL` 环境变量或 `server/services/go_collector_client.py` 中的默认 URL。

### Python 集成点

现有 `TrafficCollector` 在以下 API 自动使用外部 collector 数据：

| API endpoint | Go 数据源 | 回退行为 |
|---|---|---|
| `/api/overview` | `/api/snapshot`（Go） | 使用 Python 本地数据 |
| `/api/snapshot` | `/api/snapshot`（Go） | 使用 Python 本地数据 |
| `/api/processes` (30s) | `/api/processes`（Go 内存） | Python `process_recent` |
| `/api/connections` (capture) | `/api/connections`（Go） | Python `conn_totals` |
| `/api/diagnostics` | `/api/diagnostics`（Go） | Python 自诊断 |

Go 不可用时所有 API 透明回退到 Python 原逻辑，前端无需任何修改。Go 能启动但没有成功打开任何抓包接口时不会接管，避免空数据覆盖页面。

## 性能对比（预估）

| 指标 | low | Python Scapy | Go + libpcap |
|---|---|---|---|
| CPU（空载 1000 pps） | 接近 0 | ~3-5% | ~0.5-1% |
| CPU（高峰 5000 pps） | 接近 0 | ~15-25% | ~3-5% |
| 内存（稳定态） | 最低 | ~80-120 MB | ~20-40 MB |
| 进程/端口归因 | 不支持 | 支持 | 支持 |
| 公网/内网拆分 | 近似公网总量 | 精确抓包分类 | 精确抓包分类 |

实际表现取决于 NAS CPU 型号、内核版本和网络负载。

## 开发结构

```text
doc/                    文档
front-end/              前端静态页面
server/                 FastAPI 后端和采集器
  go-collector/         Go 采集引擎（独立二进制）
    collector/          共享类型、聚合器、抓包、系统信息
    ebpf/               eBPF BPF C 程序 + Go 加载器
  services/             服务模块（通知、系统状态、Go collector 客户端）
```

## API

- `GET /api/overview`：轻量概览快照，包含卡片汇总、连接计数、告警和运行状态。
- `GET /api/snapshot`：当前快照，包含网卡、阶段和告警，不返回连接明细。
- `GET /api/snapshot?interfaces=physical|captured|virtual|all`：按接口视图返回当前快照，默认 `physical`。
- `GET /api/processes?period=30s|today|1d|3d|7d|30d|custom&limit=30`：进程上下行排行；自定义时间可带 `start` 和 `end` Unix 秒。
- `GET /api/connections?interfaces=physical&scope=wan&direction=tx`：按需连接明细，支持网卡、范围、协议、方向、进程、源/目标、最小流量、最小时长、分页。
- `GET /api/history?period=day|week|month|year`：历史聚合统计。
- `GET /api/alerts?start=UNIX&end=UNIX&limit=100`：告警、证据和通知回执，结果有上限。
- `GET /api/diagnostics/upload?date=YYYY-MM-DD`：指定日期公网总量、Top 网卡、Top 进程和关联告警。
- `GET /api/settings`：当前配置。
- `POST /api/settings/monitor`：保存监控规则。
- `POST /api/settings/channels`：保存通知渠道。
- `POST /api/settings/alerts`：兼容旧接口，保存默认监控规则。
- `POST /api/settings/notify`：兼容旧接口，保存默认通知渠道。
- `POST /api/labels`：保存容器端口备注。
- `GET /api/logs`：查看日志目录和日志文件大小。
