#!/usr/bin/env python3
"""韩股 + 美股实时行情网页的本地数据服务。

浏览器不能直接跨域请求这些行情接口，这个脚本负责转发、整理数据并提供 index.html。
除雅虎请求用到 curl_cffi（装在项目 .venv）外只用 Python 标准库。

数据来源（除雅虎外都能在国内直接访问）:
  - 实时报价（含盘前/盘后/NXT 报价）: Naver 财经，KRX 和美股都标明 0 延迟
  - 韩股分钟线、日线 / 美股日线: Naver 财经
  - 美股分钟线: 雅虎（含盘前/盘后，经本机 Clash 代理）；不可用时用腾讯（仅正常时段）
  - 股票搜索（中文名）: 东方财富
  - 韩股 NXT 盘前分钟走势（以及雅虎不可用时的美股盘前/盘后）: 没有可用接口，
    由本服务在运行期间每 15 秒记录一次报价，存在 data/ext/ 下

用法:
    python3 server.py            # 默认端口 8765
    python3 server.py 9000       # 指定端口
然后打开 http://127.0.0.1:8765/?code=000660 （美股如 ?code=MU.O，对比 &vs=SKHY.O）
"""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
EXT_DIR = HERE / "data" / "ext"
NAMES_FILE = HERE / "data" / "names.json"
BJ = ZoneInfo("Asia/Shanghai")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://m.stock.naver.com/",
}

# 各市场的交易时段（当地时间）。id: pre 盘前 / reg 盘中 / after 盘后
MARKETS = {
    "KR": {"tz": "Asia/Seoul", "currency": "KRW",
           "sessions": [("pre", "08:00", "08:50"), ("reg", "09:00", "15:30"), ("after", "15:30", "20:00")]},
    "US": {"tz": "America/New_York", "currency": "USD",
           "sessions": [("pre", "04:00", "09:30"), ("reg", "09:30", "16:00"), ("after", "16:00", "20:00")]},
}
KR_RE = re.compile(r"^\d{6}$")
US_RE = re.compile(r"^[A-Z][A-Z0-9\-]{0,9}\.(O|N|K)$")   # Naver 路透代码: .O 纳斯达克 .N 纽交所 .K 美国交易所
EM_MARKET = {"O": 105, "N": 106, "K": 107}               # 东方财富 secid 市场号
EM_SUFFIX = {v: k for k, v in EM_MARKET.items()}
SIGN = {"1": 1, "2": 1, "3": 0, "4": -1, "5": -1}         # Naver 涨跌代码: 1 涨停 2 上涨 3 平盘 4 跌停 5 下跌
SESSION_MAP = {"PRE_MARKET": "pre", "REGULAR_MARKET": "reg", "AFTER_MARKET": "after"}

_cache = {}


def fetch_json(url, ttl):
    """带缓存的 GET。

    从国内访问这些接口偶尔会卡住或代理报 502，所以超时较短并重试一次；
    仍失败时如果有旧缓存就返回旧数据，页面不至于断掉。
    """
    now = time.time()
    hit = _cache.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            _cache[url] = (time.time(), data)
            return data
        except Exception as exc:
            if attempt == 1:
                if hit:
                    sys.stderr.write(f"[stale] {url}: {exc}\n")
                    return hit[1]
                raise


def num(value):
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def signed(sign, value):
    v = num(value)
    return None if v is None else sign * abs(v)


def market_of(sym):
    if KR_RE.match(sym):
        return "KR"
    if US_RE.match(sym):
        return "US"
    raise ValueError("bad symbol")


def naver_code(sym):
    """Naver 的代码：纽交所股票不带后缀（IBM），纳斯达克 .O，美国交易所 .K。"""
    return sym[:-2] if sym.endswith(".N") else sym


def tz_of(market):
    return ZoneInfo(MARKETS[market]["tz"])


def iso_epoch(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:   # 小数秒位数不规范时去掉小数部分
        return datetime.fromisoformat(re.sub(r"\.\d+", "", text)).timestamp()


# ---------------- 名称 / 搜索 ----------------

def _load_names():
    try:
        return json.loads(NAMES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_names = _load_names()
_names_lock = threading.Lock()


def em_suggest(q, count=12):
    url = ("https://searchapi.eastmoney.com/api/suggest/get?input=" + urllib.parse.quote(q) +
           f"&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count={count}")
    rows = (fetch_json(url, 3600).get("QuotationCodeTable") or {}).get("Data") or []
    out = []
    for r in rows:
        mkt = str(r.get("MktNum"))
        if mkt == "177" and KR_RE.match(r.get("Code", "")):
            out.append({"sym": r["Code"], "code": r["Code"], "name": r["Name"], "market": "KR", "label": "韩股"})
        elif mkt.isdigit() and int(mkt) in EM_SUFFIX:
            sym = f"{r['Code']}.{EM_SUFFIX[int(mkt)]}"
            if US_RE.match(sym):
                out.append({"sym": sym, "code": r["Code"], "name": r["Name"], "market": "US", "label": "美股"})
    with _names_lock:   # 顺手记住中文名
        changed = False
        for item in out:
            if _names.get(item["sym"]) != item["name"]:
                _names[item["sym"]] = item["name"]
                changed = True
        if changed:
            NAMES_FILE.parent.mkdir(parents=True, exist_ok=True)
            NAMES_FILE.write_text(json.dumps(_names, ensure_ascii=False), encoding="utf-8")
    return out


def cn_name(sym):
    if sym in _names:
        return _names[sym]
    try:
        em_suggest(sym.split(".")[0], 20)
    except Exception:
        pass
    return _names.get(sym)


# ---------------- 报价 ----------------

def quote(sym):
    market = market_of(sym)
    kind = "domestic" if market == "KR" else "worldstock"
    raw = fetch_json(f"https://polling.finance.naver.com/api/realtime/{kind}/stock/{naver_code(sym)}", 3)
    d = raw["datas"][0]
    sign = SIGN.get(str((d.get("compareToPreviousPrice") or {}).get("code")), 0)
    price = num(d.get("closePriceRaw") or d.get("closePrice"))
    change = signed(sign, d.get("compareToPreviousClosePriceRaw") or d.get("compareToPreviousClosePrice"))
    exchange = d.get("stockExchangeType") or {}
    out = {
        "sym": sym,
        "market": market,
        "currency": MARKETS[market]["currency"],
        "tz": MARKETS[market]["tz"],
        "name": cn_name(sym) or d.get("stockNameEng") or d.get("stockName") or sym,
        "nameLocal": d.get("stockName"),
        "exchange": exchange.get("nameEng") or exchange.get("name"),
        "delaySec": exchange.get("delayTime"),
        "price": price,
        "change": change,
        "changePct": signed(sign, d.get("fluctuationsRatioRaw") or d.get("fluctuationsRatio")),
        "prevClose": price - change if price is not None and change is not None else None,
        "open": num(d.get("openPriceRaw") or d.get("openPrice")),
        "high": num(d.get("highPriceRaw") or d.get("highPrice")),
        "low": num(d.get("lowPriceRaw") or d.get("lowPrice")),
        "volume": num(d.get("accumulatedTradingVolumeRaw") or d.get("accumulatedTradingVolume")),
        "value": num(d.get("accumulatedTradingValueRaw")),
        "marketCap": num(d.get("marketValueFullRaw")),
        "marketStatus": d.get("marketStatus"),
        "tradedAt": d.get("localTradedAt"),
        "fetchedAt": datetime.now(BJ).isoformat(timespec="seconds"),
    }
    over = d.get("overMarketPriceInfo")
    if over and num(over.get("overPrice")):
        s = SIGN.get(str((over.get("compareToPreviousPrice") or {}).get("code")), 0)
        out["ext"] = {   # 韩股是 NXT 报价，美股是盘前/盘后报价
            "session": SESSION_MAP.get(over.get("tradingSessionType"), "reg"),
            "status": over.get("overMarketStatus"),
            "price": num(over.get("overPrice")),
            "change": signed(s, over.get("compareToPreviousClosePrice")),
            "changePct": signed(s, over.get("fluctuationsRatio")),
            "tradedAt": over.get("localTradedAt"),
        }
    return out


# ---------------- 盘前/盘后记录 ----------------

_active = {}          # 最近被页面请求过的股票 -> 时间戳
_ext = {}             # (sym, 当地日期) -> [[epoch, price], ...]
_ext_lock = threading.Lock()


def _ext_file(sym, day):
    return EXT_DIR / f"{sym}_{day}.json"


def ext_ticks(sym, day):
    key = (sym, day)
    with _ext_lock:
        if key not in _ext:
            try:
                _ext[key] = json.loads(_ext_file(sym, day).read_text())
            except (OSError, ValueError):
                _ext[key] = []
        return list(_ext[key])


def ext_days(sym):
    return sorted(p.stem.split("_")[-1] for p in EXT_DIR.glob(f"{sym}_*.json"))


def record_ext(q):
    """在盘前/盘后交易进行中时，把最新报价记下来。韩股 NXT 盘后已有分钟线，不用记。"""
    e = q.get("ext")
    if not e or e.get("status") != "OPEN" or e.get("session") not in ("pre", "after") or not e.get("price"):
        return
    if q["market"] == "KR" and e["session"] == "after":
        return
    t = iso_epoch(e.get("tradedAt"))
    if not t:
        return
    day = datetime.fromtimestamp(t, tz_of(q["market"])).strftime("%Y%m%d")
    ext_ticks(q["sym"], day)   # 确保已从文件加载
    with _ext_lock:
        ticks = _ext[(q["sym"], day)]
        if ticks and t <= ticks[-1][0]:
            return
        ticks.append([t, e["price"]])
        EXT_DIR.mkdir(parents=True, exist_ok=True)
        _ext_file(q["sym"], day).write_text(json.dumps(ticks))


def recorder_loop():
    while True:
        now = time.time()
        for sym, seen in list(_active.items()):
            if now - seen > 1800:   # 半小时没人看就停止记录
                _active.pop(sym, None)
                continue
            try:
                record_ext(quote(sym))
            except Exception as exc:
                sys.stderr.write(f"[recorder] {sym}: {exc}\n")
        time.sleep(15)


# ---------------- 走势 ----------------

def daily_rows(sym, months):
    market = market_of(sym)
    now = datetime.now(tz_of(market))
    start = (now - timedelta(days=months * 31 + 7)).strftime("%Y%m%d")
    kind = "domestic" if market == "KR" else "foreign"
    url = (f"https://api.stock.naver.com/chart/{kind}/item/{naver_code(sym)}/day"
           f"?startDateTime={start}&endDateTime={now:%Y%m%d}")
    return [
        {"d": r["localDate"], "p": r["closePrice"], "o": r["openPrice"],
         "h": r["highPrice"], "l": r["lowPrice"], "v": r["accumulatedTradingVolume"]}
        for r in fetch_json(url, 120)
    ]


def kr_minute_day(code, day, ttl):
    url = (f"https://api.stock.naver.com/chart/domestic/item/{code}/minute"
           f"?startDateTime={day}0800&endDateTime={day}2359")
    tz = tz_of("KR")
    return [
        {"t": datetime.strptime(r["localDateTime"][:12], "%Y%m%d%H%M").replace(tzinfo=tz).timestamp(),
         "p": r["currentPrice"], "v": r.get("accumulatedTradingVolume") or 0}
        for r in fetch_json(url, ttl) if r.get("currentPrice")
    ]


TX_SUFFIX = {"O": "OQ", "N": "N", "K": "AM"}   # 腾讯美股代码后缀


def us_minute(sym, ndays):
    """腾讯美股分钟线，只有正常交易时段；时间是美东时间，成交量是累计值。"""
    ticker, suffix = sym.split(".")
    code = f"us{ticker}.{TX_SUFFIX[suffix]}"
    base = "https://web.ifzq.gtimg.cn/appstock/app"
    if ndays == 1:
        body = fetch_json(f"{base}/UsMinute/query?code={code}", 15)
        days = [next(iter(body["data"].values()))["data"]]
    else:
        body = fetch_json(f"{base}/dayus/query?code={code}", 60)
        days = next(iter(body["data"].values()))["data"]
    tz = tz_of("US")
    pts = []
    for day in sorted(days, key=lambda x: x["date"]):
        prev = 0.0
        for row in day["data"]:
            hm, price, cum = row.split()
            t = datetime.strptime(day["date"] + hm, "%Y%m%d%H%M").replace(tzinfo=tz).timestamp()
            pts.append({"t": t, "p": float(price), "v": max(0.0, float(cum) - prev)})
            prev = float(cum)
    return pts


# 雅虎是唯一能拿到美股盘前/盘后分钟线的来源，但在大陆被屏蔽，只有它走本机 Clash 代理。
# 雅虎会按 TLS 指纹拒绝非浏览器请求（返回 429），所以用 curl_cffi 模拟 Chrome（装在项目 .venv 里）。
# 没装 curl_cffi、代理没开或雅虎出错时冷却一段时间，期间退回 腾讯正常时段 + 本机记录。
try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None
YAHOO_PROXY = os.environ.get("YAHOO_PROXY", "http://127.0.0.1:7897")
YAHOO_COOLDOWN = 600
_yahoo = {"down_until": 0.0, "last_error": None}


def yahoo_get(url, ttl):
    now = time.time()
    hit = _cache.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]
    resp = cffi_requests.get(url, impersonate="chrome", timeout=15,
                             proxies={"http": YAHOO_PROXY, "https": YAHOO_PROXY})
    resp.raise_for_status()
    data = resp.json()
    _cache[url] = (now, data)
    return data


def yahoo_minute(sym, ndays):
    """雅虎 1 分钟线，含盘前和盘后；不可用时返回 None。"""
    if cffi_requests is None or time.time() < _yahoo["down_until"]:
        return None
    ticker = sym.split(".")[0]
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
           f"?interval=1m&range={'1d' if ndays == 1 else '5d'}&includePrePost=true")
    try:
        res = yahoo_get(url, 20)["chart"]["result"][0]
    except Exception as exc:
        _yahoo.update(down_until=time.time() + YAHOO_COOLDOWN, last_error=str(exc))
        sys.stderr.write(f"[yahoo] {sym}: {exc}，{YAHOO_COOLDOWN // 60} 分钟内改用腾讯 + 本机记录\n")
        return None
    _yahoo["last_error"] = None
    q = res["indicators"]["quote"][0]
    return [{"t": t, "p": round(c, 4), "v": v or 0}
            for t, c, v in zip(res.get("timestamp") or [], q.get("close") or [], q.get("volume") or [])
            if c is not None]


def session_windows(market, day):
    tz = tz_of(market)
    base = datetime.strptime(day, "%Y%m%d")
    out = []
    for sid, a, b in MARKETS[market]["sessions"]:
        start = base.replace(hour=int(a[:2]), minute=int(a[3:]), tzinfo=tz).timestamp()
        end = base.replace(hour=int(b[:2]), minute=int(b[3:]), tzinfo=tz).timestamp()
        out.append({"id": sid, "start": start, "end": end})
    return out


def session_of(windows, t):
    for w in windows:
        if w["start"] <= t < w["end"] or (w["id"] == "reg" and t == w["end"]):
            return w["id"]
    return "reg"


def series(sym, rng):
    market = market_of(sym)
    tz = tz_of(market)
    if rng in ("1m", "6m", "1y"):
        rows = daily_rows(sym, {"1m": 1, "6m": 6, "1y": 12}[rng])
        return {"kind": "day", "sym": sym, "market": market, "tz": MARKETS[market]["tz"], "points": rows}

    days = 1 if rng == "1d" else 5
    daily = daily_rows(sym, 1)   # 交易日历 + 前收
    if market == "KR":
        today = datetime.now(tz).strftime("%Y%m%d")
        trade_days = [r["d"] for r in daily][-days:]
        with ThreadPoolExecutor(max_workers=5) as pool:
            chunks = pool.map(lambda d: kr_minute_day(sym, d, 15 if d == today else 3600), trade_days)
        pts = [p for chunk in chunks for p in chunk]
        ext_source = "record"
    else:
        pts = yahoo_minute(sym, days)
        ext_source = "yahoo" if pts else "record"
        if not pts:
            pts = us_minute(sym, days)
    local_day = lambda t: datetime.fromtimestamp(t, tz).strftime("%Y%m%d")

    # 正常时段的交易日 + 本机记录过盘前/盘后的日子（例如今天开盘前），取最近 days 个
    reg_days = sorted({local_day(p["t"]) for p in pts})
    floor = reg_days[0] if reg_days else "0"
    show_days = sorted(set(reg_days) | {d for d in ext_days(sym) if d >= floor})[-days:]
    pts = [p for p in pts if local_day(p["t"]) in show_days]

    windows = {d: session_windows(market, d) for d in show_days}
    # 雅虎已覆盖盘前/盘后时，本机记录只用来补雅虎最后一根之后的最新几笔
    covered_until = pts[-1]["t"] + 60 if ext_source == "yahoo" and pts else 0
    for d in show_days:
        per_min = {}
        for t, price in ext_ticks(sym, d):   # 同一分钟只保留最后一笔
            if t >= covered_until:
                per_min[int(t // 60)] = (t, price)
        pts += [{"t": t, "p": price, "v": 0, "rec": 1} for t, price in per_min.values()]
    pts.sort(key=lambda p: p["t"])
    for p in pts:
        p["s"] = session_of(windows[local_day(p["t"])], p["t"])

    prev = [r for r in daily if show_days and r["d"] < show_days[0]]
    return {
        "kind": "minute", "sym": sym, "market": market, "tz": MARKETS[market]["tz"],
        "days": show_days, "sessions": windows, "extSource": ext_source,
        "prevClose": prev[-1]["p"] if prev else None,
        "points": pts,
    }


# ---------------- 桌面浮窗开关 ----------------

FLOAT_UNIT = "stock-float.service"
FLOAT_UNIT_FILE = HERE / FLOAT_UNIT   # 用绝对路径启用：disable 会连同链接一起删掉，下次必须重新链接
FLOAT_LOCK = Path.home() / ".config" / "stock-float" / "lock"


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=20)


def float_pid():
    """浮窗把自己的 PID 写在锁文件里；进程还在且确实是浮窗才算在运行。"""
    try:
        pid = int(FLOAT_LOCK.read_text().strip())
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return None
    return pid if b"float_widget.py" in cmd else None


def float_status():
    return {
        "running": float_pid() is not None,
        "autostart": systemctl("is-enabled", FLOAT_UNIT).stdout.strip() == "enabled",
        "desktop": systemctl("is-active", "graphical-session.target").stdout.strip() == "active",
    }


def float_set(on):
    if on:
        if systemctl("is-active", "graphical-session.target").stdout.strip() != "active":
            raise RuntimeError("桌面还没登录，浮窗无法显示")
        r = systemctl("enable", "--now", str(FLOAT_UNIT_FILE))
    else:
        r = systemctl("disable", "--now", FLOAT_UNIT)
        pid = float_pid()   # 不是由服务启动的浮窗（比如手动运行的）也一并关掉
        if pid:
            os.kill(pid, signal.SIGTERM)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "systemctl 执行失败")
    for _ in range(30):   # 等浮窗真正出现/退出，最多 3 秒
        if (float_pid() is not None) == on:
            break
        time.sleep(0.1)
    return float_status()


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        try:
            if url.path == "/api/float":
                return self._json(200, float_status())
            if url.path == "/api/search":
                text = q.get("q", [""])[0].strip()[:30]
                return self._json(200, em_suggest(text) if text else [])
            sym = (q.get("sym") or q.get("code") or ["000660"])[0].strip().upper()
            market_of(sym)
            if url.path == "/api/quote":
                _active[sym] = time.time()
                data = quote(sym)
                record_ext(data)
            elif url.path == "/api/series":
                rng = q.get("range", ["1d"])[0]
                if rng not in ("1d", "5d", "1m", "6m", "1y"):
                    raise ValueError("bad range")
                data = series(sym, rng)
            else:
                return self._json(404, {"error": "not found"})
        except ValueError:
            return self._json(400, {"error": "参数错误：韩股用 6 位代码（如 000660），美股用 代码.O/.N/.K（如 MU.O）"})
        except Exception as exc:  # 上游超时、网络错误、格式变化
            sys.stderr.write(f"[upstream] {self.path}: {exc}\n")
            return self._json(502, {"error": f"上游数据获取失败: {exc}"})
        self._json(200, data)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/api/float":
            return self._json(404, {"error": "not found"})
        # 只接受本页面发来的请求：别的网站可以让浏览器往本机端口发 POST，但带不上这里的 Origin，
        # 而 JSON 的 Content-Type 会触发跨域预检，本服务不响应预检
        host, port = self.server.server_address[:2]
        allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        if self.headers.get("Origin") not in allowed or "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._json(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            return self._json(200, float_set(bool(body.get("on"))))
        except RuntimeError as exc:
            return self._json(409, {"error": str(exc)})
        except Exception as exc:
            sys.stderr.write(f"[float] {exc}\n")
            return self._json(500, {"error": f"操作失败: {exc}"})

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _send(self, status, body, ctype):
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器已关闭或切换了范围，丢弃即可

    def log_message(self, fmt, *args):  # 轮询很频繁，只记录错误
        if args and str(args[1])[:1] in ("4", "5"):
            super().log_message(fmt, *args)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    threading.Thread(target=recorder_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"股票实时行情: http://127.0.0.1:{port}   (Ctrl+C 退出)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
