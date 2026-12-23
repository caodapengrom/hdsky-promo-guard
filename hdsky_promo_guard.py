#!/usr/bin/env python3
"""HDSky free-promo guard for Synology/FNOS Transmission.

Reads active TR downloads, resolves each torrent's own HDSky detail link
(stored inside the torrent's comment field / tracker), compares it with the
promotion remaining time and sends a WeCom notification when less than
WARN_MINUTES remain. Auto-delete is disabled by default and requires
AUTO_DELETE=1 explicitly.

Three behaviours are implemented on top of the original guard:

1. Per-torrent link resolution. The script prefers the connection already
   stored inside the torrent (comment field such as
   https://hdsky.me/details.php?id=648284) and only falls back to a site
   search when the torrent carries no such link.
2. Local cache. Once a promotion remaining time has been read it is stored
   with its absolute expiry timestamp, so later checks reuse the cached
   value instead of querying the site again.
3. Periodic report. Every REPORT_INTERVAL_HOURS the script pushes a summary
   of the remaining free time of every downloading torrent.
4. Daily site traffic stats. Around midnight the script takes one snapshot of
   the account's uploaded/downloaded totals on userdetails.php, and pushes the
   previous natural day's increment at DAILY_STATS_HOUR.

The guard also reports abnormal states: expired HDSky cookie, access
restriction, site fetch failure, unparsable listing and Transmission errors.
Each abnormal category is announced at most once per ALERT_REPEAT seconds and
a recovery message is sent when the state clears.
"""
import base64
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TR_URL = os.environ.get("TR_URL", "http://127.0.0.1:9091/transmission/rpc")
TR_USER = os.environ.get("TR_USER", "")
TR_PASS = os.environ.get("TR_PASS", "")
WX_URL = os.environ.get("WX_URL", "http://192.168.1.100:5007/wechat")
WX_KEY = os.environ.get("QYWX_SECRET_KEY", "")
HD_COOKIE = os.environ.get("HD_COOKIE", "")
HD_UID = os.environ.get("HD_UID", "100000")
INTERVAL = int(os.environ.get("INTERVAL", "600"))
WARN_MINUTES = int(os.environ.get("WARN_MINUTES", "10"))
AUTO_DELETE = os.environ.get("AUTO_DELETE", "0") == "1"
ALERT_REPEAT = int(os.environ.get("ALERT_REPEAT", "7200"))
REQUEST_GAP = 8
# All displayed timestamps use a fixed UTC offset so they stay correct no
# matter which timezone the container itself runs in (python images default
# to UTC, which would otherwise shift every rendered time by 8 hours).
TZ_OFFSET_HOURS = float(os.environ.get("TZ_OFFSET_HOURS", "8"))
TZ = datetime.timezone(datetime.timedelta(hours=TZ_OFFSET_HOURS))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")

# --- report / cache configuration -----------------------------------------
CONFIG_FILE = os.environ.get("CONFIG_FILE", "/app/conf/guard.conf")
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
REPORT_INTERVAL_HOURS = float(os.environ.get("REPORT_INTERVAL_HOURS", "2"))
REPORT_WHEN_IDLE = os.environ.get("REPORT_WHEN_IDLE", "1") == "1"
CACHE_MAX_AGE_MINUTES = int(os.environ.get("CACHE_MAX_AGE_MINUTES", "360"))
NEGATIVE_MAX_AGE_MINUTES = int(os.environ.get("NEGATIVE_MAX_AGE_MINUTES", "60"))
DAILY_STATS = os.environ.get("DAILY_STATS", "1") == "1"
DAILY_STATS_HOUR = int(os.environ.get("DAILY_STATS_HOUR", "9"))
TRAFFIC_UNITS = {
    "B": 1.0, "KB": 1024.0, "MB": 1024.0 ** 2,
    "GB": 1024.0 ** 3, "TB": 1024.0 ** 4, "PB": 1024.0 ** 5,
}

COOKIE_MARKERS = (
    "该页面必须在登录后才能访问",
    "未登录!",
    "你没有该权限",
    "权限不足",
    "HDSky :: 登录",
)
RISK_MARKERS = (
    "访问过于频繁",
    "IP地址被禁用",
    "IP已被封禁",
    "您的IP已被",
    "请输入验证码",
)
MAINT_MARKERS = (
    "系统维护",
    "站点维护",
    "503 Service Temporarily Unavailable",
)

ALERT_TITLES = {
    "cookie_expired": "HDSky Cookie 失效",
    "cookie_missing": "HDSky Cookie 未配置",
    "access_denied": "HDSky 访问受限",
    "site_maintenance": "HDSky 站点维护中",
    "network_error": "HDSky 站点无法拉取",
    "http_error": "HDSky 返回异常状态",
    "empty_response": "HDSky 返回空内容",
    "parse_failed": "HDSky 列表解析为空",
    "tr_error": "Transmission 接口异常",
}

_ALERTS = {}


class HdSkyError(Exception):
    """Raised when HDSky cannot be queried or returns an unusable page."""

    def __init__(self, kind, detail=""):
        Exception.__init__(self, "%s: %s" % (kind, detail))
        self.kind = kind
        self.detail = detail


def log(msg):
    print("[%s] %s" % (datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def now_text():
    return datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def ts_text(ts):
    """Render an epoch timestamp in the configured timezone."""
    return datetime.datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def read_config_file():
    """Read KEY=VALUE pairs from the mounted config file."""
    conf = {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                conf[key.strip().upper()] = val.strip()
    except Exception as exc:
        log("CONFIG_READ_ERROR %s %s (fallback to env)" % (type(exc).__name__, str(exc)[:80]))
    return conf


def apply_config():
    """Re-read the config file so changes take effect without a restart."""
    global REPORT_INTERVAL_HOURS, REPORT_WHEN_IDLE, CACHE_MAX_AGE_MINUTES
    global NEGATIVE_MAX_AGE_MINUTES, AUTO_DELETE, DAILY_STATS, DAILY_STATS_HOUR
    conf = read_config_file()
    if "REPORT_INTERVAL_HOURS" in conf:
        try:
            REPORT_INTERVAL_HOURS = float(conf["REPORT_INTERVAL_HOURS"])
        except ValueError:
            log("CONFIG_INVALID REPORT_INTERVAL_HOURS=%s" % conf["REPORT_INTERVAL_HOURS"][:40])
    if "REPORT_WHEN_IDLE" in conf:
        REPORT_WHEN_IDLE = conf["REPORT_WHEN_IDLE"].lower() in ("1", "true", "yes", "on")
    if "CACHE_MAX_AGE_MINUTES" in conf:
        try:
            CACHE_MAX_AGE_MINUTES = int(conf["CACHE_MAX_AGE_MINUTES"])
        except ValueError:
            log("CONFIG_INVALID CACHE_MAX_AGE_MINUTES")
    if "NEGATIVE_MAX_AGE_MINUTES" in conf:
        try:
            NEGATIVE_MAX_AGE_MINUTES = int(conf["NEGATIVE_MAX_AGE_MINUTES"])
        except ValueError:
            log("CONFIG_INVALID NEGATIVE_MAX_AGE_MINUTES")
    if "AUTO_DELETE" in conf:
        AUTO_DELETE = conf["AUTO_DELETE"].lower() in ("1", "true", "yes", "on")
    if "DAILY_STATS" in conf:
        DAILY_STATS = conf["DAILY_STATS"].lower() in ("1", "true", "yes", "on")
    if "DAILY_STATS_HOUR" in conf:
        try:
            hour = int(conf["DAILY_STATS_HOUR"])
            if 0 <= hour <= 23:
                DAILY_STATS_HOUR = hour
            else:
                log("CONFIG_INVALID DAILY_STATS_HOUR=%s" % conf["DAILY_STATS_HOUR"][:40])
        except ValueError:
            log("CONFIG_INVALID DAILY_STATS_HOUR=%s" % conf["DAILY_STATS_HOUR"][:40])
    effective = {
        "REPORT_INTERVAL_HOURS": REPORT_INTERVAL_HOURS,
        "REPORT_WHEN_IDLE": REPORT_WHEN_IDLE,
        "CACHE_MAX_AGE_MINUTES": CACHE_MAX_AGE_MINUTES,
        "NEGATIVE_MAX_AGE_MINUTES": NEGATIVE_MAX_AGE_MINUTES,
        "AUTO_DELETE": AUTO_DELETE,
        "DAILY_STATS": DAILY_STATS,
        "DAILY_STATS_HOUR": DAILY_STATS_HOUR,
    }
    log("CONFIG report_every=%.2fh idle_report=%s cache_max_age=%dmin auto_delete=%s "
        "daily_stats=%s daily_stats_hour=%d delete_local_data=True"
        % (REPORT_INTERVAL_HOURS, REPORT_WHEN_IDLE, CACHE_MAX_AGE_MINUTES, AUTO_DELETE,
           DAILY_STATS, DAILY_STATS_HOUR))
    return effective


def config_mtime():
    try:
        return os.path.getmtime(CONFIG_FILE)
    except Exception:
        return 0


def describe_config(effective):
    return (
        "汇报周期：每 %.1f 小时\n空闲时是否汇报：%s\n促销缓存有效期：%d 分钟\n无促销缓存有效期：%d 分钟\n"
        "自动删种：%s（同时删除本地下载文件）\n每日站点流量统计：%s（0 点快照，%d 点推送）"
        % (effective.get("REPORT_INTERVAL_HOURS", REPORT_INTERVAL_HOURS),
           "是" if effective.get("REPORT_WHEN_IDLE", REPORT_WHEN_IDLE) else "否",
           effective.get("CACHE_MAX_AGE_MINUTES", CACHE_MAX_AGE_MINUTES),
           effective.get("NEGATIVE_MAX_AGE_MINUTES", NEGATIVE_MAX_AGE_MINUTES),
           "是" if effective.get("AUTO_DELETE", AUTO_DELETE) else "否",
           "是" if effective.get("DAILY_STATS", DAILY_STATS) else "否",
           effective.get("DAILY_STATS_HOUR", DAILY_STATS_HOUR))
    )


def state_path(name):
    return os.path.join(STATE_DIR, name)


def load_json_state(name, default):
    try:
        with open(state_path(name), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return default


def save_json_state(name, data):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = state_path(name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, state_path(name))
        return True
    except Exception as exc:
        log("STATE_WRITE_ERROR %s %s" % (type(exc).__name__, str(exc)[:100]))
        return False


def notify(title, content):
    if not WX_KEY:
        log("NOTIFY_SKIP: QYWX_SECRET_KEY missing")
        return False
    payload = {
        "msgtype": "1",
        "key": WX_KEY,
        "num": "1",
        "touser": "@all",
        "title": title,
        "content": content,
    }
    try:
        req = urllib.request.Request(
            WX_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        body = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace")
        ok = '"sucessed"' in body or '"success"' in body
        log("NOTIFY %s: %s" % ("OK" if ok else "FAIL", body[:160]))
        return ok
    except Exception as exc:
        log("NOTIFY ERROR: %s %s" % (type(exc).__name__, str(exc)[:120]))
        return False


def alert(key, title, content):
    """Send one notification per key per ALERT_REPEAT window."""
    now = time.time()
    prev = _ALERTS.get(key)
    if prev is not None and now - prev["ts"] < ALERT_REPEAT:
        log("ALERT_SUPPRESSED %s (%ds since last)" % (key, int(now - prev["ts"])))
        return False
    ok = notify(title, content)
    _ALERTS[key] = {"ts": now, "title": title, "sent": ok}
    log("ALERT %s -> %s" % (key, "sent" if ok else "notify_failed"))
    return ok


def mark_ok(key, note=""):
    """Announce recovery once for a previously alerted key."""
    state = _ALERTS.get(key)
    if not state:
        return False
    notify(
        "HDSky 免费监控已恢复",
        "此前的异常「%s」已不再出现。%s\n恢复时间：%s" % (state["title"], note, now_text()),
    )
    log("RECOVERED %s" % key)
    _ALERTS.pop(key, None)
    return True


def tr_call(method, arguments=None, sid=None):
    auth = "Basic " + base64.b64encode(("%s:%s" % (TR_USER, TR_PASS)).encode()).decode()
    headers = {"Authorization": auth, "Content-Type": "application/json"}
    if sid:
        headers["X-Transmission-Session-Id"] = sid
    data = json.dumps({"method": method, "arguments": arguments or {}}).encode()
    try:
        resp = urllib.request.urlopen(urllib.request.Request(TR_URL, data=data, headers=headers), timeout=15)
        return resp.status, resp.headers.get("X-Transmission-Session-Id"), json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("X-Transmission-Session-Id"), exc.read()[:200]
    except Exception as exc:
        return 0, None, ("%s %s" % (type(exc).__name__, str(exc)[:120])).encode()


def tr_rpc(method, arguments=None):
    status, sid, body = tr_call(method, arguments)
    if status == 409 and sid:
        status, sid, body = tr_call(method, arguments, sid)
    if isinstance(body, dict):
        return body
    raise RuntimeError("TR RPC failed: %s %s" % (status, body))


def classify_page(page):
    """Return (kind, detail) when the page signals an unusable state."""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    title = m.group(1).strip() if m else ""
    if any(k in text for k in COOKIE_MARKERS) or any(k in title for k in COOKIE_MARKERS):
        return ("cookie_expired", "站点返回登录或无权限页面，标题：%s" % title[:80])
    if any(k in text for k in RISK_MARKERS):
        return ("access_denied", "站点返回访问受限提示，标题：%s" % title[:80])
    if any(k in text for k in MAINT_MARKERS):
        return ("site_maintenance", "站点返回维护提示，标题：%s" % title[:80])
    return None


def hd_get(path):
    """Fetch a HDSky page and raise HdSkyError for every unusable outcome."""
    if not HD_COOKIE:
        raise HdSkyError("cookie_missing", "环境变量 HD_COOKIE 为空")
    headers = {
        "Cookie": HD_COOKIE,
        "User-Agent": UA,
        "Accept": "text/html, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://hdsky.me/userdetails.php?id=" + HD_UID,
    }
    req = urllib.request.Request("https://hdsky.me" + path, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        resp = opener.open(req, timeout=25)
        raw = resp.read()
        status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        raise HdSkyError("http_error", "HTTP %s %s" % (exc.code, exc.reason))
    except Exception as exc:
        raise HdSkyError("network_error", "%s %s" % (type(exc).__name__, str(exc)[:120]))
    if status != 200:
        raise HdSkyError("http_error", "HTTP %s" % status)
    page = raw.decode("utf-8", "replace")
    if not page.strip():
        raise HdSkyError("empty_response", "响应内容为空")
    verdict = classify_page(page)
    if verdict:
        raise HdSkyError(verdict[0], verdict[1])
    return page


def normalize(title):
    s = html.unescape(title).lower()
    s = re.sub(r"s\d{1,2}\s*e\d{1,3}(?:\s*[-~]\s*e?\d{1,3})?", " ", s)
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", s)
    toks = set(x for x in s.split() if len(x) >= 2)
    return toks


def similarity(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def parse_remaining(detail_html):
    txt = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", detail_html)))
    m = re.search(r"优惠剩余时间[：:]\s*(\d+)\s*时\s*(\d+)\s*分", txt)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"优惠剩余时间[：:]\s*(\d+)\s*分", txt)
    if m:
        return int(m.group(1))
    return None


def parse_torrent_list(page):
    out = []
    for tr in re.split(r"<tr[^>]*>", page):
        m = re.search(r"details\.php\?id=(\d+)", tr)
        if not m:
            continue
        t = re.search(r"<b>(.*?)</b>", tr, re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).strip() if t else ""
        pro = sorted(set(re.findall(r'class="(pro_[^"]+)"', tr)))
        out.append({"id": m.group(1), "title": title, "pro": pro, "tokens": normalize(title)})
    seen = set()
    res = []
    for item in out:
        if item["id"] not in seen:
            seen.add(item["id"])
            res.append(item)
    return res


def hd_alert(exc, path=""):
    title = ALERT_TITLES.get(exc.kind, "HDSky 异常")
    content = (
        "异常类型：%s\n说明：%s\n请求接口：%s\n发生时间：%s"
        % (exc.kind, exc.detail, path or "-", now_text())
    )
    if exc.kind in ("cookie_expired", "cookie_missing"):
        content += "\n处理建议：重新获取 HDSky 登录 Cookie，并更新容器环境变量 HD_COOKIE。"
    elif exc.kind == "access_denied":
        content += "\n处理建议：站点可能触发风控，请暂缓请求并检查账号与 IP 状态。"
    elif exc.kind in ("network_error", "http_error", "empty_response", "site_maintenance"):
        content += "\n处理建议：站点暂时不可用，脚本会按周期自动重试。"
    return alert("hdsky", title, content)


# --- torrent-local link resolution ----------------------------------------

def link_from_torrent(torrent):
    """Extract the HDSky detail id the torrent already carries.

    Priority: comment field -> magnet -> tracker announce. Only when the
    torrent carries no usable link do we fall back to a site search.
    """
    name = torrent.get("name", "")
    candidates = []
    comment = torrent.get("comment") or ""
    candidates.append(("comment", comment))
    candidates.append(("magnet", torrent.get("magnetLink") or ""))
    trackers = torrent.get("trackerList") or ""
    if isinstance(trackers, list):
        trackers = " ".join(trackers)
    candidates.append(("tracker", trackers))

    for source, blob in candidates:
        if not blob:
            continue
        m = re.search(r"details\.php\?id=(\d+)", blob)
        if m:
            return m.group(1), source
        m = re.search(r"download\.php\?id=(\d+)", blob)
        if m:
            return m.group(1), source
    return None, None


def site_search_id(torrent):
    """Fallback: ask the site for the id of a torrent whose link is unknown."""
    name = torrent.get("name", "")
    if not name:
        return None, 0.0
    headers = {
        "Cookie": HD_COOKIE,
        "User-Agent": UA,
        "Accept": "text/html, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://hdsky.me/torrents.php",
    }
    url = "https://hdsky.me/torrents.php?search=" + urllib.parse.quote(name)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    resp = opener.open(urllib.request.Request(url, headers=headers), timeout=25)
    page = resp.read().decode("utf-8", "replace")
    verdict = classify_page(page)
    if verdict:
        raise HdSkyError(verdict[0], verdict[1])
    toks = normalize(name)
    best = None
    for item in parse_torrent_list(page):
        score = similarity(toks, item["tokens"])
        if best is None or score > best[1]:
            best = (item["id"], score)
    if best and best[1] >= 0.45:
        return best[0], best[1]
    return None, (best[1] if best else 0.0)


def site_user_list():
    """One shared fallback lookup: the account's own torrent list.

    Used only for torrents whose own metadata carries no HDSky link.
    The result is reused by every torrent in the round, so the extra cost
    stays at two requests instead of one search per torrent.
    """
    items = []
    for typ in ("leeching", "seeding"):
        page = hd_get("/getusertorrentlistajax.php?userid=%s&type=%s" % (HD_UID, typ))
        items += parse_torrent_list(page)
        time.sleep(REQUEST_GAP)
    return items


def match_in_list(name, items):
    toks = normalize(name)
    best = None
    for item in items:
        score = similarity(toks, item["tokens"])
        if best is None or score > best[1]:
            best = (item["id"], score)
    if best and best[1] >= 0.45:
        return best[0], best[1]
    return None, (best[1] if best else 0.0)


# --- cache ----------------------------------------------------------------

def cache_key(torrent):
    h = torrent.get("hashString") or ""
    if h:
        return "h:" + h
    return "n:" + (torrent.get("name") or "")


def cache_get(key):
    cache = load_json_state("promo_cache.json", {})
    return cache.get(key)


def cache_put(key, entry):
    cache = load_json_state("promo_cache.json", {})
    cache[key] = entry
    if len(cache) > 500:
        cache = dict(list(cache.items())[-400:])
    save_json_state("promo_cache.json", cache)


def cache_is_usable(entry):
    """A cached entry may be reused when it is fresh and not yet expired."""
    if not entry:
        return False
    now = time.time()
    age_min = (now - entry.get("fetched_at", 0)) / 60.0
    if entry.get("promo"):
        if age_min > CACHE_MAX_AGE_MINUTES:
            return False
        if entry.get("expiry_ts") and now > entry["expiry_ts"]:
            return False
        return True
    return age_min <= NEGATIVE_MAX_AGE_MINUTES


def remaining_from_cache(entry):
    if not entry or not entry.get("promo"):
        return None
    expiry = entry.get("expiry_ts")
    if not expiry:
        return None
    left = int(round((expiry - time.time()) / 60.0))
    return max(0, left)


def fmt_minutes(minutes):
    if minutes is None:
        return "-"
    return "%d 时 %d 分" % (minutes // 60, minutes % 60)


# --- report ---------------------------------------------------------------

def build_report(rows):
    if not rows:
        return "当前 TR 没有正在下载或排队中的任务。"
    lines = []
    for r in rows:
        src = {"comment": "种子自带链接", "magnet": "种子磁力链", "tracker": "种子 Tracker",
               "search": "站内检索", "cache": "本地缓存"}.get(r.get("source") or "", r.get("source") or "-")
        if r.get("hd_id"):
            if r.get("promo"):
                lines.append(
                    "· %s\n  进度 %.1f%%｜剩余免费时间 %s｜到期 %s｜来源：%s"
                    % (r["name"], r["pct"], fmt_minutes(r["remain"]),
                       r.get("expiry_text") or "-", src)
                )
            else:
                lines.append("· %s\n  进度 %.1f%%｜该种子当前无免费促销｜来源：%s"
                             % (r["name"], r["pct"], src))
        else:
            lines.append("· %s\n  进度 %.1f%%｜未找到对应的 HDSky 链接" % (r["name"], r["pct"]))
    return "\n".join(lines)


def maybe_report(rows):
    state = load_json_state("report_state.json", {})
    now = time.time()
    interval_sec = max(300.0, REPORT_INTERVAL_HOURS * 3600.0)
    last = float(state.get("last_report_ts") or 0)
    if last and (now - last) < interval_sec:
        return False
    if not rows and not REPORT_WHEN_IDLE:
        state["last_report_ts"] = now
        save_json_state("report_state.json", state)
        return False
    content = (
        "%s\n检查周期：每 %.1f 小时汇报一次\n汇报时间：%s"
        % (build_report(rows), REPORT_INTERVAL_HOURS, now_text())
    )
    ok = notify("HDSky 下载中种子免费时间汇报", content)
    state["last_report_ts"] = now
    save_json_state("report_state.json", state)
    log("REPORT every=%.2fh rows=%d sent=%s" % (REPORT_INTERVAL_HOURS, len(rows), ok))
    return ok


def save_runtime_state(rows):
    """Persist a per-round runtime snapshot for inspection."""
    items = []
    for r in rows:
        items.append({
            "name": r["name"],
            "pct": r["pct"],
            "hd_id": r["hd_id"],
            "promo": r["promo"],
            "remain_min": r["remain"],
            "source": r.get("source"),
            "expiry": r.get("expiry_text"),
        })
    save_json_state("runtime_state.json", {
        "updated_at": now_text(),
        "report_every_hours": REPORT_INTERVAL_HOURS,
        "cache_max_age_minutes": CACHE_MAX_AGE_MINUTES,
        "downloads": items,
    })


# --- daily site traffic stats ---------------------------------------------

def parse_traffic(page):
    """Read cumulative and monthly upload/download totals from userdetails.php."""
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))

    def pick(label):
        pattern = re.escape(label)
        if "本月" not in label:
            pattern += r"(?!\s*\()"
        m = re.search(pattern + r"\s*[:：]\s*([\d,]+(?:\.\d+)?)\s*(TB|GB|MB|KB|B)\b",
                      text, re.I)
        if not m:
            return None
        val = float(m.group(1).replace(",", ""))
        return val * TRAFFIC_UNITS[m.group(2).upper()] / (1024.0 ** 3)

    stats = {
        "total_up": pick("上传量"),
        "total_down": pick("下载量"),
        "month_up": pick("上传量(本月)"),
        "month_down": pick("下载量(本月)"),
    }
    if any(v is None for v in stats.values()):
        raise HdSkyError("parse_failed", "个人页流量字段解析失败")
    return stats


def daily_stats_step():
    """Take one midnight snapshot and push the previous day's delta at 9am."""
    if not DAILY_STATS:
        return
    now = datetime.datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    month_key = today[:7]
    state = load_json_state("daily_stats.json", {})
    prev = state.get("last_snapshot")
    last_date = state.get("last_snapshot_date") or ""
    last_report_date = state.get("last_report_date") or ""

    if last_date != today:
        try:
            page = hd_get("/userdetails.php?id=" + HD_UID)
            traffic = parse_traffic(page)
        except HdSkyError as exc:
            hd_alert(exc, "/userdetails.php?id=" + HD_UID)
            return
        except Exception as exc:
            hd_alert(HdSkyError("network_error", "%s %s" % (type(exc).__name__, str(exc)[:120])),
                     "/userdetails.php?id=" + HD_UID)
            return
        snap = {
            "date": today, "month": month_key, "at": now_text(),
            "total_up": traffic["total_up"], "total_down": traffic["total_down"],
            "month_up": traffic["month_up"], "month_down": traffic["month_down"],
        }
        yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
        basis = "本月流量差值，精度 0.01 GB"
        if prev and prev.get("month") == month_key:
            up = snap["month_up"] - prev["month_up"]
            down = snap["month_down"] - prev["month_down"]
        elif prev:
            up = snap["total_up"] - prev["total_up"]
            down = snap["total_down"] - prev["total_down"]
            basis = "累计流量差值（跨月），精度 1 GB"
        else:
            up = down = None
            basis = "首次建立快照，暂无日增量"
        basis += "；快照时间 %s" % now.strftime("%H:%M")
        if up is not None and down is not None and (up < -0.05 or down < -0.05):
            up = down = None
            basis = "站点数值回调，未生成增量；快照时间 %s" % now.strftime("%H:%M")
        if up is not None and down is not None:
            state["pending"] = {
                "date": yesterday, "up": max(0.0, up), "down": max(0.0, down),
                "basis": basis, "at": now_text(),
            }
        state["last_snapshot"] = snap
        state["last_snapshot_date"] = today
        save_json_state("daily_stats.json", state)
        log("DAILY_SNAPSHOT date=%s up=%.2fGB down=%.2fGB at=%s"
            % (today, snap["total_up"], snap["total_down"], now_text()))

    pending = state.get("pending")
    if pending and now.hour >= DAILY_STATS_HOUR and last_report_date != pending.get("date"):
        day = pending.get("date", "")
        if pending.get("up") is None:
            content = ("统计日期：%s\n新增上传量：数据异常，未生成增量\n新增下载量：数据异常，未生成增量\n"
                       "口径：%s\n记录时间：%s"
                       % (day, pending.get("basis", ""), pending.get("at", "")))
        else:
            content = ("统计日期：%s（0 点至 0 点）\n新增上传量：%.2f GB\n新增下载量：%.2f GB\n"
                       "口径：%s\n记录时间：%s"
                       % (day, pending["up"], pending["down"],
                          pending.get("basis", ""), pending.get("at", "")))
        ok = notify("HDSky 每日站点流量统计", content)
        state["last_report_date"] = day
        save_json_state("daily_stats.json", state)
        log("DAILY_REPORT date=%s sent=%s" % (day, ok))


# --- main cycle -----------------------------------------------------------

def collect_downloads():
    fields = ["id", "name", "percentDone", "status", "leftUntilDone",
              "comment", "magnetLink", "trackerList", "hashString"]
    tr = tr_rpc("torrent-get", {"fields": fields})
    torrents = tr.get("arguments", {}).get("torrents", [])
    return [t for t in torrents if t.get("status") in (3, 4)]


def fetch_and_store(torrent, row, key, hd_id, source, score):
    """Fetch one detail page, update the row and persist the cache entry."""
    time.sleep(REQUEST_GAP)
    try:
        detail = hd_get("/details.php?id=" + hd_id)
    except HdSkyError as exc:
        hd_alert(exc, "/details.php?id=" + hd_id)
        return False
    except Exception as exc:
        log("DETAIL_ERROR id=%s: %s %s" % (hd_id, type(exc).__name__, str(exc)[:80]))
        return False
    remain = parse_remaining(detail)
    now = time.time()
    entry = {"hd_id": hd_id, "promo": remain is not None, "fetched_at": now,
             "expiry_ts": (now + remain * 60) if remain is not None else None,
             "name": torrent.get("name", ""), "source": source}
    cache_put(key, entry)
    row["hd_id"] = hd_id
    row["promo"] = remain is not None
    row["remain"] = remain
    row["source"] = source
    if remain is not None:
        row["expiry_text"] = ts_text(entry["expiry_ts"])
        log("PROMO id=%s remain=%dmin source=%s score=%.2f %s"
            % (hd_id, remain, source, score, torrent.get("name", "")[:60]))
    else:
        log("NO_PROMO id=%s source=%s score=%.2f %s"
            % (hd_id, source, score, torrent.get("name", "")[:60]))
    mark_ok("hdsky", "HDSky 数据读取恢复正常。")
    return True


def run_once(first_run=False):
    try:
        downloads = collect_downloads()
    except Exception as exc:
        alert(
            "tr",
            ALERT_TITLES["tr_error"],
            "Transmission 接口调用失败：%s %s\n接口：%s\n发生时间：%s"
            % (type(exc).__name__, str(exc)[:140], TR_URL, now_text()),
        )
        return
    mark_ok("tr", "TR 任务列表读取恢复正常。")
    log("TR active downloads: %d" % len(downloads))

    rows = []
    pending = []
    for t in downloads:
        pct = round(t.get("percentDone", 0) * 100, 1)
        row = {"name": t.get("name", ""), "pct": pct, "hd_id": None,
               "promo": False, "remain": None, "source": None, "expiry_text": None}
        key = cache_key(t)
        pending.append((t, row, key))

        cached = cache_get(key)
        if cache_is_usable(cached):
            row["hd_id"] = cached.get("hd_id")
            row["promo"] = bool(cached.get("promo"))
            row["remain"] = remaining_from_cache(cached)
            row["source"] = "cache"
            if cached.get("expiry_ts"):
                row["expiry_text"] = ts_text(cached["expiry_ts"])
            log("CACHE_HIT %s remain=%s promo=%s" % (key[:18], row["remain"], row["promo"]))
            continue

        # Priority 1: use the link stored inside the torrent itself.
        hd_id, source = link_from_torrent(t)
        if hd_id is None:
            continue
        fetch_and_store(t, row, key, hd_id, source, 1.0)

    # Priority 2: torrents without their own link fall back to one shared
    # list lookup, then to a per-torrent title search.
    unresolved = [p for p in pending if p[1].get("hd_id") is None]
    if unresolved:
        try:
            time.sleep(REQUEST_GAP)
            items = site_user_list()
            log("HDSky fallback list: %d entries" % len(items))
            still = []
            for t, row, key in unresolved:
                hd_id, score = match_in_list(row["name"], items)
                if hd_id:
                    fetch_and_store(t, row, key, hd_id, "list", score)
                else:
                    still.append((t, row, key))
            unresolved = still
        except HdSkyError as exc:
            hd_alert(exc, "/getusertorrentlistajax.php")
            unresolved = []

    for t, row, key in unresolved:
        try:
            time.sleep(REQUEST_GAP)
            hd_id, score = site_search_id(t)
        except HdSkyError as exc:
            hd_alert(exc, "/torrents.php?search=")
            continue
        except Exception as exc:
            log("SEARCH_ERROR %s %s" % (type(exc).__name__, str(exc)[:100]))
            continue
        if hd_id is None:
            log("NO_HD_LINK %s" % t.get("name", "")[:80])
            continue
        fetch_and_store(t, row, key, hd_id, "search", score)

    # Report only torrents whose download is not complete. A queued or
    # verifying torrent can momentarily report 100% while still listed as
    # active by TR, so exclude fully downloaded items as well.
    rows = [row for _, row, _ in pending if row["pct"] < 100.0]

    # Emit warnings for every row that has a known remaining time.
    for t, row, key in pending:
        pct = row["pct"]
        if row["promo"] and row["remain"] is not None and row["remain"] < WARN_MINUTES and pct < 100.0:
            deleted = "NO (AUTO_DELETE off)"
            if AUTO_DELETE:
                try:
                    resp = tr_rpc("torrent-remove", {"ids": [t["id"]], "delete-local-data": True})
                    deleted = "YES（已删种并删除本地文件）" if resp.get("result") == "success" else "FAILED: " + str(resp.get("result"))
                except Exception as exc:
                    deleted = "FAILED: %s" % str(exc)[:80]
            alert(
                "warn:" + str(t.get("id")),
                "HDSky 免费剩余不足 %d 分钟" % WARN_MINUTES,
                "种子：%s\nHDSky ID：%s\n剩余时间：%d 分钟\nTR 进度：%s%%\n删种：%s\n发生时间：%s"
                % (t.get("name", ""), row["hd_id"], row["remain"], pct, deleted, now_text()),
            )

    if first_run:
        # Give the operator an immediate view instead of waiting a full cycle.
        state = load_json_state("report_state.json", {})
        if not state.get("last_report_ts"):
            notify("HDSky 下载中种子免费时间汇报", build_report(rows))
            state["last_report_ts"] = time.time()
            save_json_state("report_state.json", state)
    else:
        maybe_report(rows)
    save_runtime_state(rows)


def cleanup_stale_probe_files():
    """Remove leftover clock probe files from earlier debugging runs."""
    try:
        for name in os.listdir(STATE_DIR):
            if name.startswith("clock_"):
                try:
                    os.remove(os.path.join(STATE_DIR, name))
                    log("CLEANUP removed stale file %s" % name)
                except Exception:
                    pass
    except Exception:
        pass


def main():
    missing = [k for k, v in (("TR_USER", TR_USER), ("TR_PASS", TR_PASS), ("HD_COOKIE", HD_COOKIE), ("QYWX_SECRET_KEY", WX_KEY)) if not v]
    if missing:
        log("MISSING ENV: " + ", ".join(missing))
        sys.exit(1)
    effective = apply_config()
    cleanup_stale_probe_files()
    log("START interval=%ds warn=%dmin auto_delete=%s alert_repeat=%ds report_every=%.2fh"
        % (INTERVAL, WARN_MINUTES, AUTO_DELETE, ALERT_REPEAT, REPORT_INTERVAL_HOURS))
    notify(
        "HDSky 免费检测已启动",
        "监控已启动：每 %d 分钟检查 TR 下载任务与 HDSky 优惠剩余时间；自动删种=%s；异常提醒每 %d 秒最多一次；"
        "免费时间汇报每 %.1f 小时一次。\n%s\n调整方式：编辑 %s 后自动生效，无需重启。"
        % (INTERVAL, AUTO_DELETE, ALERT_REPEAT, REPORT_INTERVAL_HOURS,
           describe_config(effective), CONFIG_FILE),
    )
    first = True
    last_conf_mtime = config_mtime()
    while True:
        try:
            # The config file is re-read once per check cycle, so an edit
            # takes effect on the next cycle without a restart.
            mtime = config_mtime()
            if mtime != last_conf_mtime:
                last_conf_mtime = mtime
                new_effective = apply_config()
                notify(
                    "HDSky 监控参数已更新",
                    "%s\n生效时间：%s" % (describe_config(new_effective), now_text()),
                )
            try:
                daily_stats_step()
            except Exception as exc:
                log("DAILY_STATS_ERROR: %s %s" % (type(exc).__name__, str(exc)[:160]))
            try:
                run_once(first_run=first)
            except Exception as exc:
                log("ROUND_ERROR: %s %s" % (type(exc).__name__, str(exc)[:160]))
            first = False
        except Exception as exc:
            log("LOOP_ERROR: %s %s" % (type(exc).__name__, str(exc)[:160]))
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
