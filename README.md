# HDSky 免费促销监控

一个独立容器，用于监控 Transmission（TR）中正在下载的种子在 HDSky 上的免费剩余时间，并通过企业微信转发接口推送提醒。

## 三步部署（飞牛 fnOS / 群晖 DSM 图形界面）

不需要克隆仓库，不需要 SSH，不需要单独下载脚本，也不需要发布或拉取自建镜像。

1. 在 NAS 的 Docker 管理中新建 **Compose 项目**，项目目录任选一个空文件夹，项目名称填 `hdsky-promo-guard`。
2. 把下面这段内容粘贴到 compose 编辑器，把**七处** `改成...` 替换成你自己的实际值（TR 地址与通知地址中的 IP 请填 NAS 的局域网 IP，不要填 `127.0.0.1`）：

```yaml
services:
  hdsky-promo-guard:
    build: https://github.com/caodapengrom/hdsky-promo-guard.git#main
    image: hdsky-promo-guard:local
    container_name: hdsky_promo_guard
    restart: always
    command: ["python3", "/app/hdsky_promo_guard.py"]
    environment:
      TR_URL: "改成TR地址，例如 http://192.168.1.100:9091/transmission/rpc"
      TR_USER: "改成你的TR账号"
      TR_PASS: "改成你的TR密码"
      HD_COOKIE: "改成你的HDSky登录Cookie"
      HD_UID: "改成你的HDSky用户ID"
      WX_URL: "改成通知转发地址，例如 http://192.168.1.100:5007/wechat"
      QYWX_SECRET_KEY: "改成你的企微密钥"
      INTERVAL: "600"
      WARN_MINUTES: "10"
      AUTO_DELETE: "0"
      ALERT_REPEAT: "7200"
      REPORT_INTERVAL_HOURS: "1"
      TZ_OFFSET_HOURS: "8"
      CONFIG_FILE: /app/conf/guard.conf
      STATE_DIR: /app/state
    volumes:
      - ./conf:/app/conf:rw
      - ./state:/app/state:rw
    logging:
      driver: json-file
      options:
        max-size: "100m"
        max-file: "5"
```

3. 点击「构建并启动」。首次启动时，NAS 会自动从本仓库拉取源码并在本地构建镜像；项目目录中会自动生成 `conf` 和 `state` 两个文件夹，无需手工创建。

## 脚本升级

本仓库脚本更新后，你只需在 NAS 上**重新构建或重建该项目**，compose 文本不用改，NAS 会自动拉取最新源码重新构建镜像。

## 命令行部署（可选）

```bash
git clone https://github.com/caodapengrom/hdsky-promo-guard.git
cd hdsky-promo-guard
cp .env.example .env
mkdir -p conf state
# 编辑 .env 填入真实凭据
docker compose up -d --build
```

## 功能

- 只读取 TR 中状态为「下载中」或「排队中」且进度低于 100% 的种子，不无差别扫描站点。
- 优先从种子自带的 `comment` / 磁力链 / Tracker 中提取 HDSky 详情链接；缺失时才回退到站内列表和标题搜索，并且每次请求之间留有间隔，降低触发风控的概率。
- 促销信息按种子哈希缓存绝对到期时间；缓存有效期内只用倒计时推算，不重复访问 HDSky。
- 每 `REPORT_INTERVAL_HOURS` 小时推送一次未完成下载种子的剩余免费时间与到期时间。
- 异常分类告警：Cookie 失效、访问受限、站点维护、网络异常、HTTP 异常、页面解析为空、TR 接口异常；同类异常在 `ALERT_REPEAT` 秒内最多提醒一次，恢复后发送恢复通知。
- 可选的自动删种：免费剩余不足 `WARN_MINUTES` 分钟且进度低于 100% 时移除 TR 种子，并同时删除本地下载文件。
- 每日站点流量统计：跨过北京时间 0 点的第一轮读取一次个人页累计上传量与下载量并存档（每天仅访问个人页一次），到 `DAILY_STATS_HOUR` 点推送前一个自然日的新增上传量与新增下载量。

## 参数说明

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `TR_URL` | `http://192.168.1.100:9091/transmission/rpc` | Transmission RPC 地址 |
| `TR_USER` / `TR_PASS` | `YOUR_TR_USER` / `YOUR_TR_PASSWORD` | TR 认证账号与密码（必填） |
| `HD_COOKIE` | `YOUR_HDSKY_COOKIE` | HDSky 登录 Cookie（必填） |
| `HD_UID` | `100000` | HDSky 用户 ID（必填） |
| `WX_URL` | `http://192.168.1.100:5007/wechat` | 企业微信通知转发接口 |
| `QYWX_SECRET_KEY` | `YOUR_QYWX_SECRET_KEY` | 通知接口密钥（必填） |
| `INTERVAL` | `600` | 检查周期（秒） |
| `WARN_MINUTES` | `10` | 免费剩余告警阈值（分钟） |
| `AUTO_DELETE` | `0` | 自动删种开关（`1` 开启） |
| `ALERT_REPEAT` | `7200` | 同类异常重复提醒间隔（秒） |
| `REPORT_INTERVAL_HOURS` | `1` | 周期汇报间隔（小时） |
| `TZ_OFFSET_HOURS` | `8` | 通知时间显示的 UTC 偏移，北京时间填 8 |
| `CONFIG_FILE` | `/app/conf/guard.conf` | 可选运行时配置文件路径 |
| `STATE_DIR` | `/app/state` | 缓存与状态目录 |

如需运行时调参，可把 `guard.example.conf` 复制为项目目录 `conf/guard.conf`，支持 `REPORT_INTERVAL_HOURS`、`REPORT_WHEN_IDLE`、`CACHE_MAX_AGE_MINUTES`、`NEGATIVE_MAX_AGE_MINUTES`、`AUTO_DELETE`、`DAILY_STATS`、`DAILY_STATS_HOUR`。修改后脚本在下一轮检查时自动读取，无需重启容器。

## 风险提示

`AUTO_DELETE=1` 时，脚本会调用 TR 的 `torrent-remove` 并传入 `delete-local-data: True`，也就是**在移除种子的同时删除本地下载文件，且不可恢复**。默认值为 `0`，建议先保持关闭，确认告警与汇报稳定后再按需开启。

## 依赖

- 仅使用 Python 标准库，无需安装第三方包。
- 通知部分依赖一个可接收 JSON（`msgtype`、`key`、`num`、`touser`、`title`、`content`）的企业微信转发服务，例如已有的 iyuu 通知接口。
