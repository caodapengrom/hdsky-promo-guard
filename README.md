# HDSky 免费促销监控

一个独立的 Python 容器，用于监控 Transmission（TR）中正在下载的种子在 HDSky 上的免费剩余时间，并通过企业微信转发接口推送提醒。

## 功能

- 只读取 TR 中状态为「下载中」或「排队中」且进度低于 100% 的种子，不无差别扫描站点。
- 优先从种子自带的 `comment` / 磁力链 / Tracker 中提取 HDSky 详情链接；缺失时才回退到站内列表和标题搜索，并且每次请求之间留有间隔，降低触发风控的概率。
- 促销信息按种子哈希缓存绝对到期时间；缓存有效期内只用倒计时推算，不重复访问 HDSky。
- 每 `REPORT_INTERVAL_HOURS` 小时推送一次未完成下载种子的剩余免费时间与到期时间。
- 异常分类告警：Cookie 失效、访问受限、站点维护、网络异常、HTTP 异常、页面解析为空、TR 接口异常；同类异常在 `ALERT_REPEAT` 秒内最多提醒一次，恢复后发送恢复通知。
- 可选的自动删种：免费剩余不足 `WARN_MINUTES` 分钟且进度低于 100% 时移除 TR 种子。

## 目录结构

```
.
├── hdsky_promo_guard.py   # 主脚本
├── docker-compose.yml     # 容器编排
├── .env.example           # 环境变量模板
├── guard.example.conf     # 运行时可调配置模板
└── .gitignore
```

## 部署步骤

1. 克隆仓库并进入目录：

   ```bash
   git clone https://github.com/caodapengrom/hdsky-promo-guard.git
   cd hdsky-promo-guard
   ```

2. 创建配置与状态目录，并复制模板：

   ```bash
   mkdir -p conf state
   cp .env.example .env
   cp guard.example.conf conf/guard.conf
   ```

3. 编辑 `.env`，填入自己的 TR 地址与账号、HDSky Cookie、企业微信转发地址与密钥。容器使用 bridge 网络时，`TR_URL` 与 `WX_URL` 中的主机请填宿主机局域网 IP，不能填 `127.0.0.1`。

4. 启动容器：

   ```bash
   docker compose up -d
   ```

5. 查看日志：

   ```bash
   docker logs -f hdsky_promo_guard
   ```

飞牛 fnOS 或群晖 DSM 的图形界面部署方式：新建 `python:3.11-slim` 容器，按 `docker-compose.yml` 配置环境变量，并挂载 `hdsky_promo_guard.py`、`conf`、`state` 三个路径，启动命令填 `python3 /app/hdsky_promo_guard.py`。

## 参数说明

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `TR_URL` | `http://192.168.1.100:9091/transmission/rpc` | Transmission RPC 地址 |
| `TR_USER` / `TR_PASS` | 空（必填） | TR 认证账号与密码 |
| `HD_COOKIE` | 空（必填） | HDSky 登录 Cookie |
| `HD_UID` | `100661` | HDSky 用户 ID |
| `WX_URL` | `http://192.168.1.100:5007/wechat` | 企业微信通知转发接口 |
| `QYWX_SECRET_KEY` | 空（必填） | 通知接口密钥 |
| `INTERVAL` | `600` | 检查周期（秒） |
| `WARN_MINUTES` | `10` | 免费剩余告警阈值（分钟） |
| `AUTO_DELETE` | `0` | 自动删种开关（`1` 开启） |
| `ALERT_REPEAT` | `7200` | 同类异常重复提醒间隔（秒） |
| `REPORT_INTERVAL_HOURS` | `2` | 周期汇报间隔（小时） |
| `TZ_OFFSET_HOURS` | `8` | 通知时间显示的 UTC 偏移 |
| `CONFIG_FILE` | `/app/conf/guard.conf` | 运行时配置文件路径 |
| `STATE_DIR` | `/app/state` | 缓存与状态目录 |

`conf/guard.conf` 支持 `REPORT_INTERVAL_HOURS`、`REPORT_WHEN_IDLE`、`CACHE_MAX_AGE_MINUTES`、`NEGATIVE_MAX_AGE_MINUTES`、`AUTO_DELETE`。修改该文件后，脚本在下一轮检查时自动读取，最长约 `INTERVAL` 秒生效，无需重启容器。修改 `hdsky_promo_guard.py` 后需要执行 `docker compose restart` 才能加载新代码。

## 风险提示

`AUTO_DELETE=1` 时，脚本会调用 TR 的 `torrent-remove` 并传入 `delete-local-data: True`，也就是**在移除种子的同时删除本地下载文件，且不可恢复**。默认值为 `0`。建议先保持关闭，确认告警与汇报稳定后再按需开启。

## 依赖

- 仅使用 Python 标准库，无需安装第三方包。
- 通知部分依赖一个可接收 JSON（`msgtype`、`key`、`num`、`touser`、`title`、`content`）的企业微信转发服务，例如已有的 iyuu 通知接口。
