# -*- coding: utf-8 -*-
"""
股基盯盘 · 本地服务
零依赖：只用 Python 标准库（3.8+ 即可）。
功能：行情/K线/分时/资金流/基金 数据代理 + 规则引擎打分 + 可选大模型深度解读
启动：python server.py   （默认 http://127.0.0.1:8765）
"""
import json
import math
import os
import re
import hmac
import statistics
import sys
import threading
import time
import datetime
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
PORT = int(os.environ.get("PORT", "8765"))
HOST = os.environ.get("HOST", "127.0.0.1")
# 访问口令：留空 = 不需要（本地默认）；线上部署时用环境变量设一个
SITE_PASS = (os.environ.get("SITE_PASS") or "").strip()
# 线上部署（云函数）时文件系统只读，配置改由环境变量提供
READONLY_CONFIG = os.environ.get("CONFIG_FROM_ENV") == "1"
# 线上（云函数）有 3 秒硬超时：并发拉数据时最多等这么久，到点先返回已有的部分
ONLINE = HOST not in ("127.0.0.1", "localhost")
FETCH_BUDGET = 2.2 if ONLINE else None
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

DISCLAIMER = ("以上内容由程序根据公开行情数据自动计算生成，仅供参考，不构成任何投资建议。"
              "股市有风险，决策请结合自身情况并独立判断。")

# ---------------------------------------------------------------- 基础工具

_cache = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        val = fn()
    except Exception:
        if hit:  # 上游抖动：退回上一次的结果，别让页面直接报错
            return hit[1]
        raise
    if val:  # 空结果（限流/失败）不缓存，否则会把错误缓存住
        with _cache_lock:
            _cache[key] = (now + ttl, val)
        return val
    if hit:
        return hit[1]
    return val


def parallel(fns, deadline=None):
    """并发跑一组无参函数，按顺序返回结果；某个抛异常就记 None（不拖垮整条请求）。

    deadline（秒）给线上版用：到点还没回来的记 None，线程继续在后台跑并把结果写进缓存，
    下一次请求就能直接命中。线上云函数有 3 秒硬超时，宁可先给部分数据也别整条请求超时。
    """
    out = [None] * len(fns)

    def run(i, fn):
        try:
            out[i] = fn()
        except Exception:
            out[i] = None

    ths = [threading.Thread(target=run, args=(i, f), daemon=True) for i, f in enumerate(fns)]
    t0 = time.time()
    for t in ths:
        t.start()
    for t in ths:
        left = None if deadline is None else deadline - (time.time() - t0)
        if left is not None and left <= 0:
            break
        t.join(left)
    return out


def http_get(url, referer="https://finance.eastmoney.com/", timeout=12, encoding=None):
    headers = {"User-Agent": UA, "Referer": referer, "Accept": "*/*",
               "Accept-Language": "zh-CN,zh;q=0.9"}
    req = urllib.request.Request(url, headers=headers)
    last = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            break
        except Exception as e:  # noqa
            last = e
            time.sleep(0.4)
    else:
        raise last
    if encoding:
        return raw.decode(encoding, "ignore")
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def jget(url, referer=None, timeout=12):
    txt = http_get(url, referer=referer or "https://finance.eastmoney.com/", timeout=timeout).strip()
    m = re.match(r"^[a-zA-Z_$][\w$]*\((.*)\)\s*;?\s*$", txt, re.S)
    if m:
        txt = m.group(1)
    return json.loads(txt)


def fnum(x, default=None):
    try:
        if x is None:
            return default
        s = str(x).strip().replace(",", "").replace("%", "")
        if s in ("", "-", "--", "None", "null"):
            return default
        return float(s)
    except (TypeError, ValueError):
        return default


def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def pct_str(v, digits=2):
    if v is None:
        return "--"
    return ("%+." + str(digits) + "f%%") % v


# ---------------------------------------------------------------- 代码解析

def mk(uid, code, name, market, kind, secid=""):
    return {"uid": uid, "code": code, "name": name, "market": market,
            "kind": kind, "secid": secid or ""}


# 指数白名单：指数代码会和个股撞车（000001 既是上证指数也是平安银行），
# 所以必须优先按"市场前缀 + 代码"判定，不能走搜索。
INDEX_MAP = {
    "sh000001": ("000001", "上证指数", "SH", "1.000001"),
    "sz399001": ("399001", "深证成指", "SZ", "0.399001"),
    "sz399006": ("399006", "创业板指", "SZ", "0.399006"),
    "sh000300": ("000300", "沪深300", "SH", "1.000300"),
    "hkHSI": ("HSI", "恒生指数", "HK", "100.HSI"),
    "usIXIC": ("IXIC", "纳斯达克", "US", "100.NDX"),
}
INDEX_ALIAS = {}
for _u in INDEX_MAP:
    INDEX_ALIAS[_u] = _u
    INDEX_ALIAS[_u.lower()] = _u
    INDEX_ALIAS[_u.upper()] = _u


def index_info(uid):
    u = INDEX_ALIAS.get(uid or "")
    if not u:
        return None
    code, name, mkt, secid = INDEX_MAP[u]
    return mk(u, code, name, mkt, "index", secid)


def classify(it):
    """把东财搜索结果转成内部统一标识"""
    code = str(it.get("Code") or "").strip()
    name = str(it.get("Name") or "").strip()
    cls = str(it.get("Classify") or "")
    qid = str(it.get("QuoteID") or "")
    if not code or not name:
        return None
    if cls == "OTCFUND":
        return mk("of" + code, code, name, "OF", "fund", qid)
    if cls == "HK":
        c = code.zfill(5)
        return mk("hk" + c, c, name, "HK", "stock", qid or "116." + c)
    if cls == "UsStock":
        return mk("us" + code.upper(), code.upper(), name, "US", "stock", qid)
    if cls in ("AStock", "Fund", "Index", "Bond", "REITs"):
        mkt = qid.split(".")[0] if "." in qid else ""
        prefix = {"1": "sh", "0": "sz"}.get(mkt)
        if not prefix:
            prefix = "sh" if code[0] in "56" else "sz"
        if code[:2] in ("43", "82", "83", "87", "92") or code[0] == "4":
            prefix = "bj"
        kind = {"Index": "index", "Fund": "etf"}.get(cls, "stock")
        return mk(prefix + code, code, name, prefix.upper(), kind,
                  qid or (("1." if prefix == "sh" else "0.") + code))
    return None


def gold_matches(key):
    """搜索"黄金/白银"时把贵金属排在前面"""
    k = (key or "").strip().lower()
    if not k:
        return []
    words = ("黄金", "白银", "沪金", "沪银", "伦敦金", "纽约金", "纽约银", "现货金", "贵金属",
             "gold", "xau", "au9999", "ag9999", "gc00y", "si00y")
    if not any(w in k for w in words):
        return []
    out = []
    for uid, g in GOLD.items():
        if "银" in g["name"] and "银" not in k and "ag" not in k and "si" not in k:
            continue
        out.append(mk(uid, g["code"], g["name"], "GOLD", "gold", g.get("secid", "")))
    return out


def search(key, limit=10):
    key = (key or "").strip()
    if not key:
        return []

    def fetch():
        url = ("https://searchapi.eastmoney.com/api/suggest/get?input=%s&type=14&count=%d"
               % (urllib.parse.quote(key), limit))
        try:
            d = jget(url)
        except Exception:
            return gold_matches(key)
        items = (d.get("QuotationCodeTable") or {}).get("Data") or []
        out, seen = [], set()
        for it in items:
            info = classify(it)
            if info and info["uid"] not in seen:
                seen.add(info["uid"])
                out.append(info)
        return gold_matches(key) + out

    return cached("search:" + key.lower(), 180, fetch)


def resolve(sym):
    """把用户输入（代码/名称/带市场前缀）解析成内部标识"""
    sym = (sym or "").strip()
    if not sym:
        return None
    if sym in GOLD:
        g = GOLD[sym]
        return mk(sym, g["code"], g["name"], "GOLD", "gold", g.get("secid", ""))
    if sym in INDEX_ALIAS:
        return index_info(sym)
    low = sym.lower()
    m = re.match(r"^(sh|sz|bj)(\d{6})$", low)
    if m:
        p, c = m.group(1), m.group(2)
        for r in search(c):
            if r["code"] == c:
                return r
        return mk(p + c, c, c, p.upper(), "stock", ("1." if p == "sh" else "0.") + c)
    m = re.match(r"^hk(\d{5})$", low)
    if m:
        c = m.group(1)
        for r in search(c):
            if r["code"].zfill(5) == c:
                return r
        return mk("hk" + c, c, "港股" + c, "HK", "stock", "116." + c)
    m = re.match(r"^us([a-z][a-z.]*)$", low)
    if m:
        c = m.group(1).upper()
        for r in search(c):
            if r["code"].upper() == c:
                return r
        return mk("us" + c, c, c, "US", "stock", "105." + c)
    m = re.match(r"^of(\d{6})$", low)
    if m:
        c = m.group(1)
        for r in search(c):
            if r["code"] == c:
                return r
        return mk("of" + c, c, "基金" + c, "OF", "fund", "150." + c)
    if re.match(r"^\d{6}$", sym):
        res = search(sym)
        for r in res:
            if r["code"] == sym:
                return r
        return res[0] if res else None
    if re.match(r"^\d{5}$", sym):
        res = search(sym)
        for r in res:
            if r["market"] == "HK" and r["code"].zfill(5) == sym:
                return r
        return res[0] if res else None
    res = search(sym)
    return res[0] if res else None


def uid_market(uid):
    return uid[:2].lower()


# ---------------------------------------------------------------- 贵金属
# 实时报价：沪金/沪银走新浪 nf_（国内期货连续），伦敦金/纽约金银走腾讯 hf_
# K 线：新浪期货日线（沪金/沪银 InnerFutures，伦敦金/纽约金银 GlobalFutures），周/月线本地合成

GOLD = {
    "g_au0": {"uid": "g_au0", "name": "沪金主力", "code": "AU0", "unit": "元/克",
              "quote": ("sina_nf", "AU0"), "kline": ("inner", "AU0")},
    "g_xau": {"uid": "g_xau", "name": "伦敦金（现货）", "code": "XAU", "unit": "美元/盎司",
              "quote": ("tencent_hf", "hf_XAU"), "kline": ("global", "XAU")},
    "g_gc": {"uid": "g_gc", "name": "纽约黄金", "code": "GC", "unit": "美元/盎司",
             "quote": ("tencent_hf", "hf_GC"), "kline": ("global", "GC")},
    "g_ag0": {"uid": "g_ag0", "name": "沪银主力", "code": "AG0", "unit": "元/千克",
              "quote": ("sina_nf", "AG0"), "kline": ("inner", "AG0")},
    "g_si": {"uid": "g_si", "name": "纽约白银", "code": "SI", "unit": "美元/盎司",
             "quote": ("tencent_hf", "hf_SI"), "kline": ("global", "SI")},
}
GOLD_EXTRA = [{"uid": "sh518880", "name": "黄金ETF（华安）", "code": "518880", "unit": "元"}]


def tencent_hf(codes):
    if not codes:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    text = http_get(url, referer="https://gu.qq.com/", encoding="gbk")
    out = {}
    for m in re.finditer(r'v_([A-Za-z0-9_]+)="(.*?)";', text, re.S):
        key, f = m.group(1), m.group(2).split(",")
        if len(f) < 14:
            continue
        out[key] = {"price": fnum(f[0]), "pct": fnum(f[1]), "bid": fnum(f[2]), "ask": fnum(f[3]),
                    "high": fnum(f[4]), "low": fnum(f[5]), "time": f[6], "prev": fnum(f[7]),
                    "open": fnum(f[8]), "date": f[12], "name": f[13]}
    return out


def sina_nf(codes):
    """新浪国内期货连续合约实时行情"""
    if not codes:
        return {}
    url = "https://hq.sinajs.cn/list=" + ",".join("nf_" + c for c in codes)
    text = http_get(url, referer="https://finance.sina.com.cn/", encoding="gbk")
    out = {}
    for m in re.finditer(r'hq_str_nf_([A-Za-z0-9_]+)="(.*?)";', text, re.S):
        key, f = m.group(1), m.group(2).split(",")
        if len(f) < 18 or not f[0]:
            continue
        t = f[1]
        t = (t[:2] + ":" + t[2:4] + ":" + t[4:6]) if len(t) >= 6 else t
        out[key] = {"name": f[0], "date": f[17], "time": (f[17] + " " + t).strip(),
                    "open": fnum(f[2]), "high": fnum(f[3]), "low": fnum(f[4]),
                    "price": fnum(f[8]), "settle": fnum(f[9]) or None,
                    "prev": fnum(f[10]) or fnum(f[5]),
                    "bid": fnum(f[6]), "ask": fnum(f[7]),
                    "bid_v": fnum(f[11]), "ask_v": fnum(f[12]),
                    "volume": fnum(f[13]), "open_interest": fnum(f[14])}
    return out


def sina_kline(symbol, kind="inner"):
    if kind == "inner":
        url = ("https://stock.finance.sina.com.cn/futures/api/jsonp_v2.php/var%%20_%s=/"
               "InnerFuturesNewService.getDailyKLine?symbol=%s" % (symbol, symbol))
    else:
        url = ("https://stock.finance.sina.com.cn/futures/api/jsonp_v2.php/var%%20_%s=/"
               "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=%s" % (symbol, symbol))
    txt = http_get(url, referer="https://finance.sina.com.cn/", encoding="utf-8")
    m = re.search(r"=\s*\((\[.*\])\)", txt, re.S)
    if not m:
        return []
    try:
        rows = json.loads(m.group(1))
    except Exception:
        return []
    bars = []
    for r in rows or []:
        d = r.get("d") or r.get("date")
        c = fnum(r.get("c") or r.get("close"))
        if not d or not c:
            continue
        bars.append({"d": d, "o": fnum(r.get("o") or r.get("open")),
                     "c": c, "h": fnum(r.get("h") or r.get("high")),
                     "l": fnum(r.get("l") or r.get("low")),
                     "v": fnum(r.get("v") or r.get("volume")), "a": None})
    return bars


def resample(bars, period):
    """日线合成周线/月线"""
    if period == "day" or not bars:
        return bars

    def key(d):
        try:
            dt = datetime.date.fromisoformat(d)
        except Exception:
            return d[:7]
        if period == "week":
            return (dt - datetime.timedelta(days=dt.weekday())).isoformat()
        return d[:7]

    out, cur, k = [], None, None
    for b in bars:
        kk = key(b["d"])
        if kk != k:
            if cur:
                out.append(cur)
            cur = {"d": b["d"], "o": b["o"], "c": b["c"], "h": b["h"], "l": b["l"],
                   "v": b["v"] or 0, "a": None}
            k = kk
        else:
            cur["d"] = b["d"]
            cur["c"] = b["c"]
            cur["h"] = max(x for x in (cur["h"], b["h"]) if x is not None)
            cur["l"] = min(x for x in (cur["l"], b["l"]) if x is not None)
            cur["v"] = (cur["v"] or 0) + (b["v"] or 0)
    if cur:
        out.append(cur)
    return out


def gold_quote(uid, h=None):
    g = GOLD[uid]
    src, sym = g["quote"]
    q = {"uid": uid, "name": g["name"], "code": g["code"], "market": "GOLD", "kind": "gold",
         "currency": g["unit"], "unit": g["unit"], "bids": [], "asks": []}
    if h is None:  # 没给预取数据就自己拉一次
        h = (tencent_hf([sym]) if src == "tencent_hf" else sina_nf([sym])).get(sym) or {}
    if src == "tencent_hf":
        price, prev = h.get("price"), h.get("prev")
        q.update({"price": price, "prev": prev, "open": h.get("open"), "high": h.get("high"),
                  "low": h.get("low"), "pct": h.get("pct"), "date": h.get("date"),
                  "time": ((h.get("date") or "") + " " + (h.get("time") or "")).strip()})
        if price and prev:
            q["change"] = price - prev
        if h.get("bid"):
            q["bids"] = [[h["bid"], None]]
        if h.get("ask"):
            q["asks"] = [[h["ask"], None]]
    else:
        price, prev = h.get("price"), h.get("prev")
        q.update({"price": price, "prev": prev, "open": h.get("open"), "high": h.get("high"),
                  "low": h.get("low"), "date": h.get("date"), "time": h.get("time"),
                  "volume": h.get("volume"), "open_interest": h.get("open_interest"),
                  "settle": h.get("settle")})
        if price and prev:
            q["change"] = price - prev
            q["pct"] = (price / prev - 1) * 100
        if h.get("bid"):
            q["bids"] = [[h["bid"], h.get("bid_v")]]
        if h.get("ask"):
            q["asks"] = [[h["ask"], h.get("ask_v")]]
    return q


def gold_kline(uid, period="day", count=240):
    g = GOLD[uid]
    kind, sym = g["kline"]

    def fetch():
        bars = sina_kline(sym, kind)
        if not bars:
            return []
        if period == "day":
            bars = bars[-(count + 2):]
        else:
            need = count * (8 if period == "week" else 32)
            bars = resample(bars[-need:], period)[-(count + 2):]
        # 新浪日线要收盘后才补当天，这里用实时报价补一根"今天"
        try:
            q = gold_quote(uid)
            if q.get("price") and q.get("date") and bars and q["date"] > bars[-1]["d"]:
                p = q["price"]
                bars.append({"d": q["date"], "o": q.get("open") or p, "c": p,
                             "h": q.get("high") or p, "l": q.get("low") or p,
                             "v": q.get("volume"), "a": None})
        except Exception:
            pass
        return bars

    return cached("gk:%s:%s:%d" % (uid, period, count), 120, fetch)


# ---------------------------------------------------------------- 近期强势榜（发现标的用）

HOT_STOCK_METRICS = {"d5": "zdf_d5", "d20": "zdf_d20", "d60": "zdf_d60"}
FUND_RANK_SC = {"1m": "1yzf", "3m": "3yzf", "1y": "1nzf"}


def hot_stocks(metric="d5", limit=12):
    """从成交额最活跃的 A 股里，按近 5/20/60 日涨幅挑出走势最强的"""
    metric = metric if metric in HOT_STOCK_METRICS else "d5"
    key = HOT_STOCK_METRICS[metric]

    def fetch():
        url = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
               "?_appver=11.17.0&board_code=aStock&sort_type=turnover&direct=down"
               "&offset=0&count=150")
        try:
            d = jget(url, referer="https://gu.qq.com/")
        except Exception:
            return []
        rows = ((d.get("data") or {}).get("rank_list") or [])
        out = []
        for x in rows:
            code, name = x.get("code") or "", x.get("name") or ""
            if not code or not name:
                continue
            if "ST" in name.upper() or name.startswith(("C", "N")) or "退" in name:
                continue
            v = fnum(x.get(key))
            if v is None or v <= 0:
                continue
            r20 = fnum(x.get("zdf_d20"))
            if metric == "d5" and r20 is not None and r20 <= 0:
                continue          # 只要 5 日强、20 日还在跌的反弹票
            out.append({
                "uid": code, "code": code[2:], "name": name,
                "market": code[:2].upper(), "kind": "stock",
                "price": fnum(x.get("zxj")), "pct": fnum(x.get("zdf")),
                "ret": v, "metric": metric,
                "ret5": fnum(x.get("zdf_d5")), "ret20": r20,
                "ret60": fnum(x.get("zdf_d60")),
                "turnover": fnum(x.get("hsl")),
                "main_net": fnum(x.get("zljlr")),
                "float_mv": fnum(x.get("ltsz")),
            })
        out.sort(key=lambda r: r["ret"], reverse=True)
        return out[:limit]

    return cached("hot:stock:%s:%d" % (metric, limit), 120, fetch)


def hot_funds(metric="1m", limit=12):
    """东财基金排行，按近 1 月 / 3 月 / 1 年涨幅取前列"""
    sc = FUND_RANK_SC.get(metric, "1yzf")

    def fetch():
        url = ("https://fund.eastmoney.com/data/rankhandler.aspx?op=ph&dt=kf&ft=all&rs=&gs=0"
               "&sc=%s&st=desc&pi=1&pn=80&dx=1" % sc)
        try:
            txt = http_get(url, referer="https://fund.eastmoney.com/")
        except Exception:
            return []
        m = re.search(r"datas:\s*\[(.*?)\],\s*allRecords", txt, re.S)
        if not m:
            return []
        out, seen = [], set()
        for row in re.findall(r'"([^"]*)"', m.group(1)):
            p = row.split(",")
            if len(p) < 17 or not p[0] or not p[1]:
                continue
            code, name, py = p[0], p[1], p[2]
            base = (py or name).rstrip("AC") or (py or name)
            if base in seen:
                continue                     # A/C 类份额只留一个
            est = p[16]
            try:
                age = (datetime.date.today() - datetime.date.fromisoformat(est)).days
            except Exception:
                age = 9999
            if age < 180:
                continue                     # 成立不满半年的不参与排行
            r1m, r3m, r1y = fnum(p[8]), fnum(p[9]), fnum(p[11])
            if r1m is not None and r1m <= 0:
                continue                     # 至少近 1 月是涨的
            seen.add(base)
            out.append({
                "uid": "of" + code, "code": code, "name": name,
                "market": "OF", "kind": "fund",
                "nav": fnum(p[4]), "nav_date": p[3], "estab": est,
                "ret": {"1m": r1m, "3m": r3m, "1y": r1y}[metric], "metric": metric,
                "ret1w": fnum(p[7]), "ret1m": r1m, "ret3m": r3m,
                "ret6m": fnum(p[10]), "ret1y": r1y, "retYTD": fnum(p[14]),
            })
            if len(out) >= limit:
                break
        return out

    return cached("hot:fund:%s:%d" % (metric, limit), 300, fetch)


def gold_list():
    def fetch():
        hf_syms = [g["quote"][1] for g in GOLD.values() if g["quote"][0] == "tencent_hf"]
        nf_syms = [g["quote"][1] for g in GOLD.values() if g["quote"][0] == "sina_nf"]
        hf, nf, extra = parallel([
            lambda: tencent_hf(hf_syms),
            lambda: sina_nf(nf_syms),
            lambda: tencent_quotes([x["uid"] for x in GOLD_EXTRA]),
        ])
        hf, nf, extra = hf or {}, nf or {}, extra or {}
        out = []
        for uid, g in GOLD.items():
            src, sym = g["quote"]
            try:
                out.append(gold_quote(uid, h=(hf if src == "tencent_hf" else nf).get(sym) or {}))
            except Exception:
                continue
        for x in GOLD_EXTRA:
            q = extra.get(x["uid"])
            if q:
                q = dict(q)
                q["name"] = x["name"]
                q["unit"] = x["unit"]
                q["kind"] = "gold"
                out.append(q)
        return out

    return cached("gold:list", 15, fetch)


def secid_of(uid, hint=""):
    if hint:
        return hint
    m = uid_market(uid)
    code = uid[2:]
    if m == "sh":
        return "1." + code
    if m in ("sz", "bj"):
        return "0." + code
    if m == "hk":
        return "116." + code
    if m == "us":
        return "105." + code
    return ""


# ---------------------------------------------------------------- 行情

def parse_tencent(key, f):
    market = uid_market(key)
    d = {
        "uid": key, "name": f[1] if len(f) > 1 else "", "code": f[2] if len(f) > 2 else "",
        "price": fnum(f[3] if len(f) > 3 else None),
        "prev": fnum(f[4] if len(f) > 4 else None),
        "open": fnum(f[5] if len(f) > 5 else None),
        "volume": fnum(f[6] if len(f) > 6 else None),
        "time": f[30] if len(f) > 30 else "",
        "change": fnum(f[31] if len(f) > 31 else None),
        "pct": fnum(f[32] if len(f) > 32 else None),
        "high": fnum(f[33] if len(f) > 33 else None),
        "low": fnum(f[34] if len(f) > 34 else None),
        "amount": fnum(f[37] if len(f) > 37 else None),
        "turnover": fnum(f[38] if len(f) > 38 else None),
        "pe": fnum(f[39] if len(f) > 39 else None),
        "amp": fnum(f[43] if len(f) > 43 else None),
        "float_mv": fnum(f[44] if len(f) > 44 else None),
        "total_mv": fnum(f[45] if len(f) > 45 else None),
        "pb": None, "limit_up": None, "limit_down": None, "vol_ratio": None, "avg": None,
        "w52h": None, "w52l": None, "bids": [], "asks": [],
    }
    if market in ("sh", "sz", "bj"):
        d["currency"] = "CNY"
        d["amount_unit"] = "万"
        d["pb"] = fnum(f[46] if len(f) > 46 else None)
        d["limit_up"] = fnum(f[47] if len(f) > 47 else None)
        d["limit_down"] = fnum(f[48] if len(f) > 48 else None)
        d["vol_ratio"] = fnum(f[49] if len(f) > 49 else None)
        d["avg"] = fnum(f[51] if len(f) > 51 else None)
        for i in range(5):
            bp, bv = (9 + 2 * i), (10 + 2 * i)
            ap, av = (19 + 2 * i), (20 + 2 * i)
            if len(f) > av:
                d["bids"].append([fnum(f[bp]), fnum(f[bv])])
                d["asks"].append([fnum(f[ap]), fnum(f[av])])
    elif market == "hk":
        d["currency"] = "HKD"
        d["amount_unit"] = "元"
        d["w52h"] = fnum(f[48] if len(f) > 48 else None)
        d["w52l"] = fnum(f[49] if len(f) > 49 else None)
    else:  # us
        d["currency"] = "USD"
        d["amount_unit"] = "元"
        d["code"] = (f[2] or "").split(".")[0] or d["code"]
        d["w52h"] = fnum(f[48] if len(f) > 48 else None)
        d["w52l"] = fnum(f[49] if len(f) > 49 else None)
    # 盘前/停牌时现价为 0，用昨收兜底
    if not d["price"] and d["prev"]:
        d["price"] = d["prev"]
        d["change"] = 0.0
        d["pct"] = 0.0
        d["pre_open"] = True
    # 开盘前：今开/最高/最低/成交量都是 0
    if market in ("sh", "sz", "bj") and not d["open"] and not d["high"] and not d["volume"]:
        d["pre_open"] = True
    return d


def tencent_quotes(uids):
    uids = [u for u in uids if u and uid_market(u) in ("sh", "sz", "bj", "hk", "us")]
    if not uids:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(uids)
    text = http_get(url, referer="https://gu.qq.com/", encoding="gbk")
    out = {}
    for m in re.finditer(r'v_([A-Za-z0-9_.]+)="(.*?)";', text, re.S):
        key, body = m.group(1), m.group(2)
        f = body.split("~")
        if len(f) < 35:
            continue
        pre = key[:2].lower()
        uid = key.lower() if pre in ("sh", "sz", "bj", "hk") else key
        d = parse_tencent(uid, f)
        out[d["uid"]] = d
        if pre == "us":
            out[d["uid"]]["full_code"] = f[2]
    # 港股代码带字母（如 hkHSI），腾讯返回的键会被小写化，这里补回原始写法
    low = {u.lower(): u for u in uids}
    for k in list(out):
        orig = low.get(k.lower())
        if orig and orig not in out:
            out[orig] = out[k]
    return out


EM_FIELDS = ("f43,f44,f45,f46,f47,f48,f49,f50,f51,f52,f55,f57,f58,f60,f62,f71,f84,f85,f86,"
             "f92,f116,f117,f161,f162,f167,f168,f169,f170,f171,f177")


def em_detail(secid):
    if not secid:
        return {}
    url = ("https://push2.eastmoney.com/api/qt/stock/get?secid=%s&fields=%s" % (secid, EM_FIELDS))
    try:
        d = jget(url)
    except Exception:
        return {}
    data = d.get("data") or {}
    if not data:
        return {}
    return {
        "name": data.get("f58"), "code": data.get("f57"),
        "pe": (fnum(data.get("f162")) or 0) / 100 or None,
        "pb": (fnum(data.get("f167")) or 0) / 100 or None,
        "total_mv": (fnum(data.get("f116")) or 0) / 1e8 or None,
        "float_mv": (fnum(data.get("f117")) or 0) / 1e8 or None,
        "turnover": (fnum(data.get("f168")) or 0) / 100 or None,
        "vol_ratio": (fnum(data.get("f50")) or 0) / 100 or None,
        "amp": (fnum(data.get("f171")) or 0) / 100 or None,
        "net_asset": (fnum(data.get("f92")) or 0) / 100 or None,
        "ts": fnum(data.get("f86")),
    }


def moneyflow_sina(uid):
    """东财被限流时的备用：新浪个股资金流（按日，盘中可能滞后一天）"""
    if uid_market(uid) not in ("sh", "sz", "bj"):
        return None
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "MoneyFlow.ssl_qsfx_lscjfb?page=1&num=1&sort=opendate&asc=0&daima=%s" % uid)
    try:
        rows = json.loads(http_get(url, referer="https://finance.sina.com.cn/"))
    except Exception:
        return None
    if not rows:
        return None
    r = rows[0]

    def g(k):
        return fnum(r.get(k)) or 0.0

    main, super_net, big_net, mid_net, small_net = (g("netamount"), g("r0_net"),
                                                    g("r1_net"), g("r2_net"), g("r3_net"))
    if not any([main, super_net, big_net, mid_net, small_net]):
        return None
    total = g("r0") + g("r1") + g("r2") + g("r3")

    def pct(v):
        return (v / total * 100) if total else None

    return {
        "available": True, "source": "sina", "date": r.get("opendate"),
        "main": main, "main_pct": (fnum(r.get("ratioamount")) or 0) * 100,
        "super": super_net, "super_pct": pct(super_net),
        "big": big_net, "big_pct": pct(big_net),
        "mid": mid_net, "mid_pct": pct(mid_net),
        "small": small_net, "small_pct": pct(small_net),
    }


def moneyflow(secid, uid=""):
    if not secid:
        return None
    return cached("mf:%s" % secid, 45, lambda: _moneyflow_raw(secid, uid))


def _moneyflow_raw(secid, uid=""):
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=%s"
           "&fields=f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f64,f65,f70,f71,f76,f77,f82,f83,"
           "f164,f166,f168,f172" % secid)
    try:
        d = jget(url)
        diff = ((d.get("data") or {}).get("diff") or [])
        x = diff[0] if diff else None
    except Exception:
        x = None
    if not x:
        return moneyflow_sina(uid) if uid else None

    def g(k):
        return fnum(x.get(k)) or 0.0

    main = g("f62")
    if not main:
        main = (g("f64") - g("f65")) + (g("f70") - g("f71"))
    super_net = g("f66") or (g("f64") - g("f65"))
    big_net = g("f72") or (g("f70") - g("f71"))
    mid_net = g("f78") or (g("f76") - g("f77"))
    small_net = g("f84") or (g("f82") - g("f83"))
    if not any([main, super_net, big_net, mid_net, small_net]):
        return moneyflow_sina(uid) if uid else {"available": False}
    return {
        "available": True, "source": "eastmoney", "date": "",
        "main": main, "main_pct": g("f184"),
        "super": super_net, "super_pct": g("f69"),
        "big": big_net, "big_pct": g("f75"),
        "mid": mid_net, "mid_pct": g("f81"),
        "small": small_net, "small_pct": g("f87"),
    }


def kline(uid, period="day", count=240):
    period = period if period in ("day", "week", "month") else "day"
    market = uid_market(uid)
    if uid in GOLD:
        return cached("gkline:%s:%s:%d" % (uid, period, count), 120,
                      lambda: gold_kline(uid, period, count))

    def fetch():
        if market == "us":
            q = tencent_quotes([uid]).get(uid) or {}
            full = q.get("full_code") or (uid[2:] + ".OQ")
            param = "us" + full if not full.lower().startswith("us") else full
            url = ("https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param=%s,%s,,,%d,qfq"
                   % (param, period, count))
        else:
            url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,%s,,,%d,qfq"
                   % (uid, period, count))
        d = jget(url, referer="https://gu.qq.com/")
        data = d.get("data") or {}
        node = None
        for k, v in data.items():
            if k.lower().startswith(uid[:2].lower()) and isinstance(v, dict):
                node = v
                break
        if node is None and data:
            node = list(data.values())[0]
        bars = []
        if isinstance(node, dict):
            for key in ("qfq" + period, period, period + "qfq"):
                if key in node and isinstance(node[key], list):
                    bars = node[key]
                    break
        out = []
        for b in bars:
            if len(b) < 6:
                continue
            out.append({"d": b[0], "o": fnum(b[1]), "c": fnum(b[2]),
                        "h": fnum(b[3]), "l": fnum(b[4]), "v": fnum(b[5])})
        return out

    return cached("kline:%s:%s:%d" % (uid, period, count), 60, fetch)


def minute(uid):
    market = uid_market(uid)
    if market == "us" or uid in GOLD:
        return {"uid": uid, "supported": False, "points": []}

    def fetch():
        url = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=%s" % uid
        d = jget(url, referer="https://gu.qq.com/")
        node = ((d.get("data") or {}).get(uid) or {})
        data = node.get("data") or {}
        rows = data.get("data") or []
        qt = (node.get("qt") or {}).get(uid) or []
        prev = fnum(qt[4]) if len(qt) > 4 else None
        mult = 100 if market in ("sh", "sz", "bj") else 1
        pts = []
        for r in rows:
            p = r.split()
            if len(p) < 4:
                continue
            t = p[0]
            price, vol, amt = fnum(p[1]), fnum(p[2]), fnum(p[3])
            avg = None
            if vol and amt:
                avg = amt / (vol * mult)
            pts.append({"t": t[:2] + ":" + t[2:], "p": price, "v": vol, "avg": avg})
        return {"uid": uid, "supported": True, "date": data.get("date") or "",
                "prev": prev, "points": pts}

    return cached("minute:" + uid, 20, fetch)


# ---------------------------------------------------------------- 基金

FUND_REF = "https://fund.eastmoney.com/"
FUND_F10_REF = "https://fundf10.eastmoney.com/"


def fund_api(path, tries=2):
    """东财基金移动端接口，容易限流，失败返回 None"""
    for i in range(tries):
        try:
            d = jget("https://fundmobapi.eastmoney.com/FundMNewApi/" + path, referer=FUND_REF)
            if d.get("Datas"):
                return d["Datas"]
        except Exception:
            pass
        time.sleep(0.5 * (i + 1))
    return None


def clean_html(s):
    s = re.sub(r"<.*?>", "", s or "", flags=re.S)
    s = s.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", s).strip()


def fund_quotes(codes):
    """场外基金：最新净值 + 盘中估值"""
    codes = [c for c in codes if re.match(r"^\d{6}$", c or "")]
    if not codes:
        return {}

    def fetch():
        out = {}
        datas = fund_api("FundMNFInfo?pageIndex=1&pageSize=50&plat=Android&appType=ttjj"
                         "&product=EFund&Version=6.5.5&deviceid=1&Fcodes=" + ",".join(codes))
        for x in (datas or []):
            code = str(x.get("FCODE") or "")
            nav = fnum(x.get("NAV"))
            out[code] = {
                "uid": "of" + code, "code": code, "name": x.get("SHORTNAME") or "",
                "market": "OF", "kind": "fund", "currency": "CNY",
                "price": nav, "nav": nav, "acc_nav": fnum(x.get("ACCNAV")),
                "pct": fnum(x.get("NAVCHGRT")), "change": None,
                "nav_date": x.get("PDATE") or "",
                "est_nav": fnum(x.get("GSZ")), "est_pct": fnum(x.get("GSZZL")),
                "est_time": x.get("GZTIME") or "",
            }
        # 兜底：接口被限流时用净值接口
        for c in codes:
            if c in out:
                continue
            nav = fund_nav(c, 5)
            if not nav:
                continue
            last = nav[-1]
            out[c] = {"uid": "of" + c, "code": c, "name": fund_detail(c).get("name") or ("基金" + c),
                      "market": "OF", "kind": "fund", "currency": "CNY",
                      "price": last["nav"], "nav": last["nav"], "acc_nav": last["acc"],
                      "pct": last["pct"], "change": None, "nav_date": last["d"],
                      "est_nav": None, "est_pct": None, "est_time": ""}
        return out

    return cached("fundq:" + ",".join(sorted(codes)), 45, fetch)


def fund_detail(code):
    def fetch():
        d = fund_api("FundMNDetailInformation?FCODE=%s&deviceid=1&plat=Android"
                     "&product=EFund&Version=6.5.5" % code)
        if d:
            return {
                "code": d.get("FCODE"), "name": d.get("SHORTNAME"), "full_name": d.get("FULLNAME"),
                "type": d.get("FTYPE"), "estab_date": d.get("ESTABDATE"),
                "scale": fnum(d.get("ENDNAV")), "scale_date": d.get("FEGMRQ"),
                "risk_level": d.get("RISKLEVEL"), "risk_level_sz": d.get("RLEVEL_SZ"),
                "company": d.get("JJGS"), "manager": d.get("JJJL"), "custodian": d.get("TGYH"),
                "bench": d.get("BENCH"), "target": d.get("INVTGT"),
                "mgmt_fee": d.get("MGREXP"), "trust_fee": d.get("TRUSTEXP"),
                "sales_fee": d.get("SALESEXP"), "source": "api",
            }
        return fund_detail_html(code)

    return cached("fundd:" + code, 3600, fetch)


def fund_detail_html(code):
    """兜底：基金概况网页"""
    try:
        html = http_get("https://fundf10.eastmoney.com/jbgk_%s.html" % code, referer=FUND_F10_REF)
    except Exception:
        return {}
    m = re.search(r'<table class="info w790">(.*?)</table>', html, re.S)
    if not m:
        return {}
    pairs = re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)(?=<th|</tr>|$)", m.group(1), re.S)
    info = {clean_html(k): clean_html(v) for k, v in pairs}

    def g(k):
        return info.get(k) or None

    estab = g("成立日期/规模") or ""
    estab_date = estab.split("/")[0].strip().replace("年", "-").replace("月", "-").replace("日", "")
    scale_raw = g("净资产规模") or ""
    sm = re.search(r"([\d.]+)\s*亿元", scale_raw)
    scale = float(sm.group(1)) * 1e8 if sm else None
    dm = re.search(r"截止至：\s*([0-9\-年月日]+)", scale_raw)
    scale_date = dm.group(1).replace("年", "-").replace("月", "-").replace("日", "") if dm else None
    return {
        "code": code, "name": g("基金简称"), "full_name": g("基金全称"),
        "type": g("基金类型"), "estab_date": estab_date or None,
        "scale": scale, "scale_date": scale_date,
        "risk_level": None, "risk_level_sz": None,
        "company": g("基金管理人"), "manager": g("基金经理人"), "custodian": g("基金托管人"),
        "bench": g("业绩比较基准"), "target": None,
        "mgmt_fee": g("管理费率"), "trust_fee": g("托管费率"), "sales_fee": g("销售服务费率"),
        "source": "html",
    }


def fund_nav(code, size=260):
    def fetch():
        b = fund_bundle(code)
        if b.get("nav"):
            return b["nav"][-size:]
        return fund_nav_lsjz(code, max(1, min(13, size // 20)))

    return cached("fundnav:%s:%d" % (code, size), 600, fetch)


def fund_nav_lsjz(code, pages=13):
    """兜底：净值接口单页最多 20 条，分页拉取"""
    out = []
    for i in range(1, pages + 1):
        url = ("https://api.fund.eastmoney.com/f10/lsjz?fundCode=%s&pageIndex=%d&pageSize=20"
               % (code, i))
        try:
            d = jget(url, referer=FUND_F10_REF)
        except Exception:
            break
        rows = ((d.get("Data") or {}).get("LSJZList") or [])
        if not rows:
            break
        for r in rows:
            out.append({"d": r.get("FSRQ"), "nav": fnum(r.get("DWJZ")),
                        "acc": fnum(r.get("LJJZ")), "pct": fnum(r.get("JZZZL"))})
        if len(rows) < 20:
            break
    out.reverse()
    return out


def _js_var(t, name):
    m = re.search(r"var\s+%s\s*=" % name, t)
    if not m:
        return None
    start = m.end()
    nxt = len(t)
    for pat in ("\nvar ", "/*", ";\n"):
        i = t.find(pat, start)
        if i != -1:
            nxt = min(nxt, i)
    seg = t[start:nxt].strip().rstrip(";").strip()
    try:
        return json.loads(seg)
    except Exception:
        return None


def fund_bundle(code):
    """东财基金走势数据文件：一次拿到净值全历史、经理、资产配置、规模变动"""
    def fetch():
        try:
            t = http_get("https://fund.eastmoney.com/pingzhongdata/%s.js" % code,
                         referer=FUND_REF, timeout=20)
        except Exception:
            return {}
        navs = _js_var(t, "Data_netWorthTrend") or []
        accs = _js_var(t, "Data_ACWorthTrend") or []
        acc_map = {a[0]: a[1] for a in accs if isinstance(a, list) and len(a) >= 2}
        nav = []
        for p in navs[-500:]:
            x, y = p.get("x"), p.get("y")
            if x is None or y is None:
                continue
            try:
                d = time.strftime("%Y-%m-%d", time.localtime(x / 1000))
            except Exception:
                continue
            nav.append({"d": d, "nav": fnum(y), "acc": fnum(acc_map.get(x)),
                        "pct": fnum(p.get("equityReturn"))})
        managers = []
        for m in (_js_var(t, "Data_currentFundManager") or []):
            power = m.get("power") or {}
            managers.append({"name": m.get("name"), "work_time": m.get("workTime"),
                             "fund_size": m.get("fundSize"), "score": fnum(power.get("avr")),
                             "star": m.get("star")})
        alloc = _js_var(t, "Data_assetAllocation") or {}
        alloc_series = {}
        for s in (alloc.get("series") or []):
            if s.get("name") and s.get("data"):
                alloc_series[s["name"]] = s["data"]
        scale = _js_var(t, "Data_fluctuationScale") or {}
        holder = _js_var(t, "Data_holderStructure") or {}
        return {
            "name": _js_var(t, "fS_name"), "code": _js_var(t, "fS_code"),
            "nav": nav, "managers": managers,
            "alloc": alloc_series, "alloc_dates": alloc.get("categories") or [],
            "scale_series": scale.get("series") or [], "scale_dates": scale.get("categories") or [],
            "holder": holder,
            "stock_codes": _js_var(t, "stockCodesNew") or _js_var(t, "stockCodes") or [],
        }

    return cached("fundb:" + code, 1800, fetch)


PERIOD_LABEL = {"Z": "近1周", "Y": "近1月", "3Y": "近3月", "6Y": "近6月", "1N": "近1年",
                "2N": "近2年", "3N": "近3年", "5N": "近5年", "JN": "今年来", "LN": "成立来"}
LABEL_KEY = {v: k for k, v in PERIOD_LABEL.items()}


def fund_period(code):
    def fetch():
        datas = fund_api("FundMNPeriodIncrease?FCODE=%s&deviceid=1&plat=Android"
                         "&product=EFund&Version=6.5.5&RANGE=y" % code)
        out = []
        for r in (datas or []):
            t = r.get("title")
            out.append({"title": t, "label": PERIOD_LABEL.get(t, t),
                        "syl": fnum(r.get("syl")), "avg": fnum(r.get("avg")),
                        "hs300": fnum(r.get("hs300")), "rank": fnum(r.get("rank")),
                        "sc": fnum(r.get("sc"))})
        if out:
            return out
        return fund_period_html(code)

    return cached("fundp:" + code, 1800, fetch)


def fund_period_html(code):
    """兜底：阶段涨幅网页"""
    try:
        x = http_get("https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jdzf&code=%s"
                     "&topline=10" % code, referer=FUND_F10_REF)
    except Exception:
        return []
    out = []
    for u in re.findall(r"<ul[^>]*>(.*?)</ul>", x, re.S):
        lis = [clean_html(li) for li in re.findall(r"<li[^>]*>(.*?)</li>", u, re.S)]
        if len(lis) < 5:
            continue
        key = LABEL_KEY.get(lis[0])
        if not key:
            continue
        rank = sc = None
        if "|" in lis[4]:
            a, b = lis[4].split("|")[:2]
            rank, sc = fnum(a), fnum(b)
        out.append({"title": key, "label": lis[0], "syl": fnum(lis[1]),
                    "avg": fnum(lis[2]), "hs300": fnum(lis[3]),
                    "rank": rank, "sc": sc})
    return out


def fund_holdings(code):
    def fetch():
        url = ("https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code=%s"
               "&topline=10&year=&month=" % code)
        try:
            html = http_get(url, referer=FUND_F10_REF)
        except Exception:
            return []
        out = []
        for tr in re.findall(r"<tr>(.*?)</tr>", html, re.S):
            cells = [re.sub(r"<.*?>", "", c).strip() for c in re.findall(r"<td.*?>(.*?)</td>", tr, re.S)]
            if len(cells) < 9 or not re.match(r"^\d+$", cells[0] or ""):
                continue
            secid = ""
            m = re.search(r"unify/r/([\d.]+)", tr)
            if m:
                secid = m.group(1)
            out.append({
                "no": int(cells[0]), "code": cells[1], "name": cells[2],
                "weight": fnum(cells[6]), "shares": fnum(cells[7]),
                "mv": fnum(cells[8]), "secid": secid,
            })
            if len(out) >= 10:
                break
        return out

    return cached("fundh:" + code, 3600, fetch)


def uid_from_secid(secid):
    if not secid or "." not in secid:
        return None
    mkt, code = secid.split(".", 1)
    if mkt == "1":
        return "sh" + code
    if mkt == "0":
        if code[:2] in ("43", "82", "83", "87", "92") or code[0] == "4":
            return "bj" + code
        return "sz" + code
    if mkt == "116":
        return "hk" + code.zfill(5)
    if mkt in ("105", "106", "107"):
        return "us" + code.upper()
    return None


def holdings_realtime(holdings):
    """用前十大持仓的实时涨跌，估算基金盘中涨跌"""
    uids = []
    for h in holdings:
        u = uid_from_secid(h.get("secid"))
        if u:
            uids.append(u)
    if not uids:
        return None
    try:
        quotes = tencent_quotes(list(dict.fromkeys(uids)))
    except Exception:
        return None
    total_w, acc, detail = 0.0, 0.0, []
    for h in holdings:
        u = uid_from_secid(h.get("secid"))
        q = quotes.get(u) if u else None
        if q:
            h["price"] = q.get("price")
            h["pct"] = q.get("pct")
        if q and q.get("pct") is not None and h.get("weight"):
            total_w += h["weight"]
            acc += h["weight"] * q["pct"]
            detail.append({"code": h["code"], "name": h["name"],
                           "weight": h["weight"], "pct": q["pct"]})
    if total_w <= 0:
        return None
    return {"pct": acc / total_w, "coverage": total_w, "detail": detail}


def fund_overview(code):
    code = re.sub(r"\D", "", code or "")
    if not re.match(r"^\d{6}$", code):
        raise ValueError("基金代码应为 6 位数字")
    # 六个数据源并发拉取（原来是串行，线上容易撞 3 秒超时）
    detail, q, bundle, nav, period, holdings = parallel([
        lambda: fund_detail(code),
        lambda: fund_quotes([code]).get(code) or {},
        lambda: fund_bundle(code),
        lambda: fund_nav(code),
        lambda: fund_period(code),
        lambda: fund_holdings(code),
    ], deadline=FETCH_BUDGET)
    partial = any(x is None for x in (detail, q, bundle, nav, period, holdings))
    detail, q, bundle = detail or {}, q or {}, bundle or {}
    nav, period, holdings = nav or [], period or [], holdings or []
    if not detail and not bundle and not nav:
        raise ValueError("没查到这只基金的数据（代码可能不存在或数据源暂时不可用）")
    est = holdings_realtime(holdings)
    name = (detail.get("name") or q.get("name") or bundle.get("name") or ("基金" + code))
    if not detail.get("name"):
        detail["name"] = name
    if not detail.get("manager") and bundle.get("managers"):
        detail["manager"] = "、".join(m["name"] for m in bundle["managers"] if m.get("name"))
    return {
        "code": code, "uid": "of" + code, "name": name, "kind": "fund",
        "partial": partial,
        "detail": detail, "quote": q, "nav": nav, "period": period,
        "holdings": holdings, "est_from_holdings": est,
        "managers": bundle.get("managers") or [],
        "alloc": bundle.get("alloc") or {}, "alloc_dates": bundle.get("alloc_dates") or [],
        "scale_series": bundle.get("scale_series") or [],
        "scale_dates": bundle.get("scale_dates") or [],
        "stock_codes": bundle.get("stock_codes") or [],
    }


# ---------------------------------------------------------------- 大盘 / 榜单

INDEX_LIST = [(u, v[1]) for u, v in INDEX_MAP.items()]


def index_perf(uid):
    """指数的区间表现（直接从日K算，不依赖外部榜单）"""
    try:
        bars = kline(uid, "day", 250)
    except Exception:
        return None
    closes = [b["c"] for b in bars if b.get("c")]
    if len(closes) < 25:
        return None

    def r(n):
        if len(closes) <= n or not closes[-1 - n]:
            return None
        return round((closes[-1] / closes[-1 - n] - 1) * 100, 2)

    hi, lo = max(closes), min(closes)
    return {"ret5": r(5), "ret20": r(20), "ret60": r(60), "ret120": r(120),
            "hi250": round(hi, 2), "lo250": round(lo, 2),
            "pos250": round((closes[-1] - lo) / (hi - lo) * 100, 1) if hi > lo else 50.0,
            "bars": len(closes), "last": closes[-1]}


def indices():
    def fetch():
        uids = [u for u, _ in INDEX_LIST]
        try:
            quotes = tencent_quotes(uids)
        except Exception:
            quotes = {}
        out = []
        for u, label in INDEX_LIST:
            q = quotes.get(u)
            if q and q.get("price"):
                out.append({"uid": u, "name": q.get("name") or label, "price": q["price"],
                            "pct": q.get("pct"), "change": q.get("change")})
        if len(out) < len(INDEX_LIST):
            try:
                secids = "1.000001,0.399001,0.399006,1.000300,100.HSI,100.NDX"
                d = jget("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids=%s"
                         "&fields=f1,f2,f3,f4,f12,f13,f14" % secids)
                have = {x["uid"] for x in out}
                for x in ((d.get("data") or {}).get("diff") or []):
                    uid = None
                    if x.get("f13") == 1:
                        uid = "sh" + str(x.get("f12"))
                    elif x.get("f13") == 0:
                        uid = "sz" + str(x.get("f12"))
                    elif x.get("f13") == 100:
                        uid = "hk" + str(x.get("f12")) if str(x.get("f12")) == "HSI" else "us" + str(x.get("f12"))
                    if uid and uid not in have and fnum(x.get("f2")):
                        out.append({"uid": uid, "name": x.get("f14"),
                                    "price": fnum(x.get("f2")), "pct": fnum(x.get("f3")),
                                    "change": fnum(x.get("f4"))})
            except Exception:
                pass
        return out

    return cached("indices", 15, fetch)


RANK_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def rank(kind="up", limit=20):
    fid, po = {"up": ("f3", 1), "down": ("f3", 0), "amount": ("f6", 1),
               "turnover": ("f8", 1)}.get(kind, ("f3", 1))

    def fetch():
        url = ("https://push2.eastmoney.com/api/qt/clist/get?ut=bd1d9ddb04089700cf9c27f6f7426281"
               "&pn=1&pz=%d&po=%d&np=1&fltt=2&invt=2&fid=%s&fs=%s"
               "&fields=f2,f3,f4,f5,f6,f8,f9,f12,f13,f14,f20,f21,f23" % (limit, po, fid, RANK_FS))
        try:
            d = jget(url)
        except Exception:
            return []
        out = []
        for x in ((d.get("data") or {}).get("diff") or []):
            code = str(x.get("f12") or "")
            mkt = x.get("f13")
            prefix = "sh" if mkt == 1 else "sz"
            if code[:2] in ("43", "82", "83", "87", "92") or code[:1] == "4":
                prefix = "bj"
            out.append({"uid": prefix + code, "code": code, "name": x.get("f14"),
                        "price": fnum(x.get("f2")), "pct": fnum(x.get("f3")),
                        "change": fnum(x.get("f4")), "volume": fnum(x.get("f5")),
                        "amount": fnum(x.get("f6")), "turnover": fnum(x.get("f8")),
                        "pe": fnum(x.get("f9")), "total_mv": fnum(x.get("f20")),
                        "pb": fnum(x.get("f23"))})
        return out

    return cached("rank:%s:%d" % (kind, limit), 30, fetch)


# ---------------------------------------------------------------- 技术指标

def sma(vals, n):
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    s = sum(vals[:n])
    out[n - 1] = s / n
    for i in range(n, len(vals)):
        s += vals[i] - vals[i - n]
        out[i] = s / n
    return out


def ema(vals, n):
    out = []
    k = 2 / (n + 1)
    prev = None
    for v in vals:
        prev = v if prev is None else v * k + prev * (1 - k)
        out.append(prev)
    return out


def macd(closes, fast=12, slow=26, sig=9):
    if len(closes) < slow:
        return None, None, None
    ef, es = ema(closes, fast), ema(closes, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema(dif, sig)
    hist = [(d - s) * 2 for d, s in zip(dif, dea)]
    return dif, dea, hist


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        gains.append(max(ch, 0))
        losses.append(max(-ch, 0))
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
    if al == 0:
        return 100.0
    rs = ag / al
    return 100 - 100 / (1 + rs)


def kdj(highs, lows, closes, n=9):
    if len(closes) < n:
        return None, None, None
    k = d = 50.0
    k_list, d_list, j_list = [], [], []
    for i in range(len(closes)):
        lo = min(lows[max(0, i - n + 1):i + 1])
        hi = max(highs[max(0, i - n + 1):i + 1])
        rsv = 50.0 if hi == lo else (closes[i] - lo) / (hi - lo) * 100
        k = (2 / 3) * k + (1 / 3) * rsv
        d = (2 / 3) * d + (1 / 3) * k
        k_list.append(k)
        d_list.append(d)
        j_list.append(3 * k - 2 * d)
    return k_list[-1], d_list[-1], j_list[-1]


def boll(closes, n=20, k=2):
    if len(closes) < n:
        return None, None, None
    seg = closes[-n:]
    mid = sum(seg) / n
    sd = statistics.pstdev(seg)
    return mid - k * sd, mid, mid + k * sd


def max_drawdown(vals):
    if len(vals) < 2:
        return 0.0
    peak, mdd = vals[0], 0.0
    for v in vals:
        peak = max(peak, v)
        if peak:
            mdd = min(mdd, (v - peak) / peak)
    return abs(mdd) * 100


def annual_vol(closes):
    if len(closes) < 20:
        return None
    rets = [(closes[i] / closes[i - 1] - 1) for i in range(1, len(closes)) if closes[i - 1]]
    if len(rets) < 15:
        return None
    return statistics.pstdev(rets) * math.sqrt(244) * 100


def sharpe(closes, rf=0.02):
    if len(closes) < 30:
        return None
    rets = [(closes[i] / closes[i - 1] - 1) for i in range(1, len(closes)) if closes[i - 1]]
    if len(rets) < 20:
        return None
    sd = statistics.pstdev(rets)
    if sd == 0:
        return None
    ann = (sum(rets) / len(rets)) * 244
    return (ann - rf) / (sd * math.sqrt(244))


def ret_pct(closes, n):
    if len(closes) <= n or not closes[-n - 1]:
        return None
    return (closes[-1] / closes[-n - 1] - 1) * 100


# ---------------------------------------------------------------- 规则引擎：股票

def analyze_stock(uid):
    is_gold = uid in GOLD
    is_index = uid in INDEX_ALIAS
    if is_gold:
        g = GOLD[uid]
        info = mk(uid, g["code"], g["name"], "GOLD", "gold", g.get("secid", ""))
        q = gold_quote(uid)
        bars = kline(info["uid"], "day", 250)
        em, mf = {}, None
    else:
        info = resolve(uid) or mk(uid, uid[2:], uid, uid_market(uid).upper(), "stock", "")
        q = tencent_quotes([info["uid"]]).get(info["uid"]) or {}
        bars = kline(info["uid"], "day", 250)
    if len(bars) < 30:
        raise ValueError("历史数据不足，无法分析（可能停牌或代码有误）")
    closes = [b["c"] for b in bars if b["c"]]
    highs = [b["h"] or b["c"] for b in bars]
    lows = [b["l"] or b["c"] for b in bars]
    vols = [b["v"] or 0 for b in bars]
    price = q.get("price") or closes[-1]
    secid = secid_of(info["uid"], info.get("secid"))
    if not is_gold:
        if is_index:
            em = {}
            mf = moneyflow(secid, info["uid"]) if uid_market(info["uid"]) in ("sh", "sz", "bj") else None
        else:
            em = em_detail(secid) if uid_market(info["uid"]) in ("sh", "sz", "bj", "hk", "us") else {}
            mf = moneyflow(secid, info["uid"]) if uid_market(info["uid"]) in ("sh", "sz", "bj") else None

    ma5, ma10, ma20, ma60 = (sma(closes, n)[-1] for n in (5, 10, 20, 60))
    dif, dea, hist = macd(closes)
    r = rsi(closes)
    k, d, j = kdj(highs, lows, closes)
    bl, bm, bu = boll(closes)
    vol5, vol20 = sma(vols, 5)[-1], sma(vols, 20)[-1]
    vol_ratio_calc = (vol5 / vol20) if (vol5 and vol20) else None
    mdd60 = max_drawdown(closes[-60:])
    vol_ann = annual_vol(closes[-120:])
    r5, r20, r60 = ret_pct(closes, 5), ret_pct(closes, 20), ret_pct(closes, 60)
    hi52, lo52 = max(closes[-244:]), min(closes[-244:])
    pos52 = (price - lo52) / (hi52 - lo52) * 100 if hi52 > lo52 else 50
    pe = q.get("pe") or em.get("pe")
    pb = q.get("pb") or em.get("pb")
    turnover = q.get("turnover") or em.get("turnover")
    amp = q.get("amp") or em.get("amp")

    bullets, risks = [], []

    # ---- 技术面
    tech = 50.0
    if ma5 and ma20 and ma60:
        if ma5 > ma20 > ma60:
            tech += 18
            bullets.append("均线多头排列（MA5>MA20>MA60），中期趋势偏强")
        elif ma5 < ma20 < ma60:
            tech -= 18
            bullets.append("均线空头排列（MA5<MA20<MA60），中期趋势偏弱")
        else:
            bullets.append("均线交织，趋势方向尚不明确")
    if ma20 and price:
        dev = (price / ma20 - 1) * 100
        if dev > 12:
            tech -= 8
            risks.append("股价偏离20日均线 %.1f%%，短线有回归压力" % dev)
        elif dev < -12:
            tech += 5
            bullets.append("股价低于20日均线 %.1f%%，处于回调低位" % abs(dev))
        elif dev > 0:
            tech += 5
    if dif and dea and hist:
        if dif[-1] > dea[-1]:
            tech += 8
            bullets.append("MACD 处于多头区间（DIF 在 DEA 上方）")
            if hist[-1] > hist[-2]:
                tech += 4
                bullets.append("MACD 红柱放大，短线动能增强")
        else:
            tech -= 8
            bullets.append("MACD 处于空头区间（DIF 在 DEA 下方）")
    if r is not None:
        if r > 75:
            tech -= 8
            risks.append("RSI(14)=%.1f，进入超买区，短线追高风险偏大" % r)
        elif r < 30:
            tech += 6
            bullets.append("RSI(14)=%.1f，进入超卖区，存在技术性反弹可能" % r)
        elif 45 <= r <= 65:
            tech += 4
    if k is not None and d is not None:
        if k > d and k < 80:
            tech += 4
        elif k < d and k > 20:
            tech -= 4
    if bl and bu and bm:
        if price > bu:
            tech -= 5
            risks.append("股价突破布林上轨，短线波动可能加剧")
        elif price < bl:
            tech += 4
            bullets.append("股价触及布林下轨，超跌明显")
    tech = clamp(tech)

    # ---- 估值
    val_parts, val_notes = [], []
    pe_label = "指数市盈率" if is_index else "市盈率"
    if pe is not None and pe > 0:
        if pe < 15:
            s = 85
            val_notes.append("%s %.1f 倍，估值偏低" % (pe_label, pe))
        elif pe < 25:
            s = 74
            val_notes.append("%s %.1f 倍，估值相对合理" % (pe_label, pe))
        elif pe < 40:
            s = 60
            val_notes.append("%s %.1f 倍，估值中等偏高" % (pe_label, pe))
        elif pe < 70:
            s = 45
            val_notes.append("%s %.1f 倍，估值偏高" % (pe_label, pe))
        else:
            s = 30
            risks.append("%s高达 %.1f 倍，估值风险较大" % (pe_label, pe))
        val_parts.append((s, 0.45))
    elif pe is not None and pe <= 0 and not is_index:
        val_parts.append((32, 0.45))
        risks.append("公司当前处于亏损状态（PE 为负）")
    if pb is not None and pb > 0:
        if pb < 1:
            s = 80
            val_notes.append("市净率 %.2f 倍，破净状态" % pb)
        elif pb < 2:
            s = 72
        elif pb < 5:
            s = 60
        elif pb < 10:
            s = 45
        else:
            s = 32
            risks.append("市净率 %.1f 倍，账面溢价很高" % pb)
        val_parts.append((s, 0.25))
    if pos52 is not None:
        if pos52 < 30:
            s = 76
            val_notes.append("股价位于近一年区间低位（%.0f%% 分位）" % pos52)
        elif pos52 < 60:
            s = 66
        elif pos52 < 85:
            s = 50
        else:
            s = 36
            risks.append("股价处于近一年高位（%.0f%% 分位），安全边际较低" % pos52)
        val_parts.append((s, 0.35))
    if val_parts:
        tw = sum(w for _, w in val_parts)
        val = sum(s * w for s, w in val_parts) / tw
    else:
        val = 50.0
        val_notes.append("贵金属没有市盈率/市净率等估值指标，估值项按中性处理" if is_gold
                         else "缺少估值数据（PE/PB 不可用），该项按中性处理")
    bullets.extend(val_notes)
    val = clamp(val)

    # ---- 资金面
    money = 50.0
    mfl = "成分股主力资金" if is_index else "主力资金"
    if mf and mf.get("available"):
        mp = mf.get("main_pct") or 0
        md = ("（%s 收盘数据）" % mf["date"][5:]) if mf.get("date") else ""
        if mp > 5:
            money += 25
            bullets.append("%s净流入 %.2f 亿元（占成交额 %.1f%%），资金明显介入%s"
                           % (mfl, mf["main"] / 1e8, mp, md))
        elif mp > 1:
            money += 12
            bullets.append("%s小幅净流入 %.2f 亿元%s" % (mfl, mf["main"] / 1e8, md))
        elif mp < -5:
            money -= 25
            risks.append("%s净流出 %.2f 亿元（占比 %.1f%%），抛压较重%s"
                         % (mfl, abs(mf["main"]) / 1e8, abs(mp), md))
        elif mp < -1:
            money -= 12
            risks.append("%s小幅净流出 %.2f 亿元%s" % (mfl, abs(mf["main"]) / 1e8, md))
        else:
            bullets.append("%s基本持平，多空力量接近" % mfl + md)
    else:
        bullets.append("贵金属无主力资金流数据，资金面按量能与波动判断" if is_gold
                       else ("该指数暂无资金流数据，资金面按量能与波动判断" if is_index
                             else "当前无实时资金流数据（仅交易时段可得），资金面按量能判断"))
    vr = q.get("vol_ratio") or vol_ratio_calc
    if vr:
        if 1.2 <= vr <= 2.5:
            money += 8
        elif vr > 3.5:
            money -= 6
            risks.append("量比 %.1f，成交极度放大，短线分歧加大" % vr)
        elif vr < 0.7:
            money -= 4
            bullets.append("成交萎缩（量比 %.2f），市场关注度下降" % vr)
    if turnover:
        if 1 <= turnover <= 8:
            money += 6
        elif turnover > 18:
            money -= 10
            risks.append("换手率 %.1f%%，交投过热" % turnover)
        elif turnover < 0.4:
            money -= 3
    money = clamp(money)

    # ---- 情绪 / 风险
    mood = 60.0
    pct = q.get("pct")
    if pct is not None:
        if pct > 9:
            mood -= 22
            risks.append("今日涨幅 %.1f%%，%s，追高需谨慎"
                         % (pct, "短线情绪过热" if is_index else "接近涨停"))
        elif pct > 4:
            mood -= 8
        elif pct < -7:
            mood -= 12
            risks.append("今日跌幅 %.1f%%，市场情绪偏悲观" % abs(pct))
        elif pct < -3:
            mood -= 5
        else:
            mood += 4
    if amp:
        if amp > 7:
            mood -= 12
            risks.append("日内振幅 %.1f%%，波动剧烈" % amp)
        elif amp > 4:
            mood -= 5
        else:
            mood += 4
    if vol_ann:
        if vol_ann < 25:
            mood += 8
        elif vol_ann < 40:
            mood += 2
        elif vol_ann < 60:
            mood -= 8
        else:
            mood -= 16
            risks.append("年化波动率 %.0f%%，价格波动很大" % vol_ann)
    if mdd60:
        if mdd60 > 30:
            mood -= 12
            risks.append("近60日最大回撤 %.1f%%，趋势稳定性差" % mdd60)
        elif mdd60 < 15:
            mood += 6
    mood = clamp(mood)

    weights = [("技术面", tech, 0.40), ("估值", val, 0.25), ("资金面", money, 0.20), ("情绪与风险", mood, 0.15)]
    total = sum(s * w for _, s, w in weights)

    if total >= 72:
        level, tone = "值得重点关注", "good"
        conclusion = "多项指标偏积极：趋势和资金配合较好，可纳入重点观察，回调时分批布局更稳妥。"
    elif total >= 62:
        level, tone = "可以考虑", "ok"
        conclusion = "整体偏中性偏多，没有明显硬伤，但也不宜重仓追高，适合逢低分批、设好止损。"
    elif total >= 50:
        level, tone = "观望为主", "mid"
        conclusion = "多空信号混杂，缺乏明确优势，建议先观察，等趋势或估值出现更清晰的信号。"
    else:
        level, tone = "暂不建议", "bad"
        conclusion = "风险因素偏多（趋势偏弱或估值/波动风险较高），现阶段不建议追入，已持有可考虑控制仓位。"

    dims = []
    for name, s, w in weights:
        dims.append({"name": name, "score": round(s), "weight": int(w * 100)})

    if is_gold:
        bullets = [b.replace("股价", "价格") for b in bullets]
        risks = [r.replace("股价", "价格") for r in risks]
    if is_index:
        bullets = [b.replace("股价", "指数") for b in bullets]
        risks = [r.replace("股价", "指数") for r in risks]
        conclusion += "（指数不能直接买卖，想参与可以买对应的 ETF 或指数基金）"

    indicators = {
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "macd_dif": dif[-1] if dif else None, "macd_dea": dea[-1] if dea else None,
        "macd_hist": hist[-1] if hist else None,
        "rsi14": r, "kdj_k": k, "kdj_d": d, "kdj_j": j,
        "boll_low": bl, "boll_mid": bm, "boll_up": bu,
        "vol_ratio": vr, "turnover": turnover, "amp": amp, "pe": pe, "pb": pb,
        "ret5": r5, "ret20": r20, "ret60": r60,
        "mdd60": mdd60, "vol_ann": vol_ann, "pos52": pos52,
        "hi52": hi52, "lo52": lo52,
    }
    return {
        "ok": True, "kind": "index" if is_index else "stock", "uid": info["uid"], "code": info["code"],
        "is_gold": is_gold, "is_index": is_index,
        "unit": GOLD[uid]["unit"] if is_gold else None,
        "name": q.get("name") or info.get("name") or info["code"],
        "market": info.get("market"), "price": price, "pct": pct,
        "score": round(total), "level": level, "tone": tone, "conclusion": conclusion,
        "dimensions": dims, "bullets": bullets[:8], "risks": risks[:6],
        "indicators": indicators, "moneyflow": mf, "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------- 规则引擎：基金

def analyze_fund(code):
    ov = fund_overview(code)
    nav = ov["nav"]
    if len(nav) < 20:
        raise ValueError("基金净值数据不足，无法分析")
    closes = [x["nav"] for x in nav if x["nav"]]
    price = closes[-1]
    detail = ov["detail"]
    period = {p["title"]: p for p in ov["period"]}
    holdings = ov["holdings"]
    est = ov.get("est_from_holdings")

    ma20, ma60 = sma(closes, 20)[-1], sma(closes, 60)[-1] if len(closes) >= 60 else None
    dif, dea, hist = macd(closes)
    r = rsi(closes)
    vol_ann = annual_vol(closes[-120:])
    mdd = max_drawdown(closes[-120:])
    sh = sharpe(closes[-250:])
    r20, r60 = ret_pct(closes, 20), ret_pct(closes, 60)

    bullets, risks = [], []

    # ---- 收益能力
    earn = 50.0
    y1 = period.get("1N") or {}
    if y1.get("syl") is not None and y1.get("hs300") is not None:
        ex = y1["syl"] - y1["hs300"]
        earn += clamp(ex * 1.2, -20, 20)
        if ex > 5:
            bullets.append("近1年收益 %.1f%%，跑赢沪深300 %.1f 个百分点" % (y1["syl"], ex))
        elif ex < -5:
            risks.append("近1年收益 %.1f%%，跑输沪深300 %.1f 个百分点" % (y1["syl"], abs(ex)))
        else:
            bullets.append("近1年收益 %.1f%%，与沪深300 基本同步" % y1["syl"])
    if y1.get("rank") and y1.get("sc"):
        rank_pct = y1["rank"] / y1["sc"] * 100
        if rank_pct <= 30:
            earn += 8
            bullets.append("近1年同类排名 %d/%d（前列）" % (y1["rank"], y1["sc"]))
        elif rank_pct >= 70:
            earn -= 8
            risks.append("近1年同类排名 %d/%d（靠后）" % (y1["rank"], y1["sc"]))
    for key, label in (("3Y", "近3月"), ("6Y", "近6月"), ("JN", "今年来")):
        p = period.get(key)
        if p and p.get("syl") is not None:
            earn += clamp(p["syl"] * 0.5, -5, 5)
    earn = clamp(earn)

    # ---- 风险控制
    risk = 60.0
    if vol_ann:
        if vol_ann < 12:
            risk += 15
            bullets.append("年化波动率 %.1f%%，净值走势平稳" % vol_ann)
        elif vol_ann < 22:
            risk += 6
        elif vol_ann < 32:
            risk -= 8
        else:
            risk -= 20
            risks.append("年化波动率 %.1f%%，净值波动较大" % vol_ann)
    if mdd:
        if mdd < 10:
            risk += 10
        elif mdd < 20:
            risk += 2
        elif mdd < 30:
            risk -= 8
        else:
            risk -= 18
            risks.append("近半年最大回撤 %.1f%%，回撤幅度偏大" % mdd)
    if sh is not None:
        if sh > 1:
            risk += 10
            bullets.append("夏普比率 %.2f，风险调整后收益较好" % sh)
        elif sh < 0:
            risk -= 8
            risks.append("夏普比率 %.2f，承担风险后收益为负" % sh)
    risk = clamp(risk)

    # ---- 趋势
    trend = 50.0
    if ma20 and price:
        if price > ma20:
            trend += 10
        else:
            trend -= 8
    if ma20 and ma60:
        if ma20 > ma60:
            trend += 10
            bullets.append("净值站上20日与60日均线，中期趋势向上")
        else:
            trend -= 10
            bullets.append("净值位于60日均线下方，中期趋势偏弱")
    if dif and dea:
        trend += 8 if dif[-1] > dea[-1] else -8
    if r is not None:
        if r > 75:
            trend -= 8
            risks.append("净值 RSI=%.1f，短期涨幅偏快" % r)
        elif r < 30:
            trend += 5
    if r20 is not None:
        trend += clamp(r20 * 1.2, -8, 8)
    trend = clamp(trend)

    # ---- 持仓与运作
    hold = 60.0
    if holdings:
        top = sum(h.get("weight") or 0 for h in holdings)
        if top > 75:
            hold -= 14
            risks.append("前十大持仓占比 %.1f%%，持仓高度集中" % top)
        elif top < 45:
            hold += 8
            bullets.append("前十大持仓占比 %.1f%%，分散度较好" % top)
        else:
            bullets.append("前十大持仓占比 %.1f%%，集中度适中" % top)
    scale = detail.get("scale")
    if scale:
        yi = scale / 1e8
        if yi < 2:
            hold -= 15
            risks.append("基金规模仅 %.2f 亿元，存在清盘与流动性风险" % yi)
        elif yi < 100:
            hold += 8
        elif yi > 300:
            hold -= 6
            bullets.append("基金规模 %.0f 亿元，体型偏大，调仓灵活度受限" % yi)
    if detail.get("estab_date"):
        try:
            years = (time.time() - time.mktime(time.strptime(detail["estab_date"], "%Y-%m-%d"))) / 31536000
            if years >= 5:
                hold += 8
                bullets.append("基金成立 %.0f 年，运作时间较长" % years)
            elif years < 2:
                hold -= 10
                risks.append("基金成立不足 2 年，业绩参考价值有限")
        except Exception:
            pass
    if detail.get("manager"):
        bullets.append("基金经理：%s" % detail["manager"])
    alloc = ov.get("alloc") or {}
    stock_pos = (alloc.get("股票占净比") or [None])[-1]
    if stock_pos is not None:
        if stock_pos > 85:
            hold -= 6
            bullets.append("股票仓位 %.1f%%，接近满仓，净值弹性大" % stock_pos)
        elif stock_pos < 40:
            hold += 6
            bullets.append("股票仓位 %.1f%%，仓位偏防守" % stock_pos)
        else:
            bullets.append("股票仓位 %.1f%%" % stock_pos)
    mgrs = ov.get("managers") or []
    if mgrs and mgrs[0].get("score"):
        msc = mgrs[0]["score"]
        if msc >= 70:
            hold += 8
            bullets.append("现任基金经理综合评分 %.0f（%s）" % (msc, mgrs[0].get("work_time") or ""))
        elif msc < 50:
            hold -= 8
            risks.append("现任基金经理综合评分 %.0f，能力评分偏低" % msc)
    ss = ov.get("scale_series") or []
    if ss:
        mom = str(ss[-1].get("mom") or "")
        try:
            momv = float(mom.replace("%", ""))
        except Exception:
            momv = None
        if momv is not None and momv < -20:
            risks.append("最新规模变动 %s，份额持续流出" % mom)
        elif momv is not None and momv > 20:
            bullets.append("最新规模变动 %s，资金持续流入" % mom)
    if est and est.get("pct") is not None:
        bullets.append("按前十大持仓实时估算，今日净值约 %s（覆盖仓位 %.1f%%）"
                       % (pct_str(est["pct"]), est.get("coverage") or 0))
    hold = clamp(hold)

    weights = [("收益能力", earn, 0.35), ("风险控制", risk, 0.25), ("净值趋势", trend, 0.20),
               ("持仓与运作", hold, 0.20)]
    total = sum(s * w for _, s, w in weights)

    if total >= 72:
        level, tone = "值得重点关注", "good"
        conclusion = "长期业绩与风控表现较好，趋势也不弱，适合作为核心仓位分批或定投配置。"
    elif total >= 62:
        level, tone = "可以考虑", "ok"
        conclusion = "整体表现中上，没有明显短板，可以小仓位试配或定投，注意跟踪同类排名变化。"
    elif total >= 50:
        level, tone = "观望为主", "mid"
        conclusion = "业绩与同类相比没有突出优势，建议先观察，等净值趋势或排名改善再考虑。"
    else:
        level, tone = "暂不建议", "bad"
        conclusion = "收益或风控表现偏弱，现阶段不建议新增配置，已持有可考虑逐步减仓换基。"

    dims = [{"name": n, "score": round(s), "weight": int(w * 100)} for n, s, w in weights]
    return {
        "ok": True, "kind": "fund", "uid": "of" + code, "code": code, "name": ov["name"],
        "market": "OF", "price": price, "pct": (ov["quote"] or {}).get("pct"),
        "score": round(total), "level": level, "tone": tone, "conclusion": conclusion,
        "dimensions": dims, "bullets": bullets[:8], "risks": risks[:6],
        "indicators": {"ma20": ma20, "ma60": ma60, "rsi14": r, "vol_ann": vol_ann,
                       "mdd": mdd, "sharpe": sh, "ret20": r20, "ret60": r60,
                       "stock_pos": stock_pos},
        "detail": detail, "period": ov["period"], "holdings": holdings,
        "est_from_holdings": est, "managers": mgrs,
        "alloc": alloc, "alloc_dates": ov.get("alloc_dates") or [],
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------- 大模型

AI_PRESETS = [
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com",
     "model": "deepseek-chat", "key_url": "https://platform.deepseek.com/api_keys"},
    {"id": "doubao", "name": "豆包（火山引擎）", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
     "model": "", "key_url": "https://console.volcengine.com/ark"},
    {"id": "openai", "name": "OpenAI 兼容接口", "base_url": "https://api.openai.com/v1",
     "model": "gpt-4o-mini", "key_url": ""},
]


def load_config():
    cfg = {"ai": {"enabled": True, "base_url": "https://api.deepseek.com", "api_key": "",
                  "model": "deepseek-chat"}, "refresh_seconds": 8}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update(data)
            if not isinstance(cfg.get("ai"), dict):
                cfg["ai"] = {}
            for k, v in {"enabled": True, "base_url": "https://api.deepseek.com",
                         "api_key": "", "model": "deepseek-chat"}.items():
                cfg["ai"].setdefault(k, v)
    except Exception:
        pass
    # 环境变量优先（线上部署用：云函数里没有可写磁盘）
    ai = cfg.setdefault("ai", {})
    for env_key, k in (("AI_API_KEY", "api_key"), ("AI_BASE_URL", "base_url"),
                       ("AI_MODEL", "model")):
        v = (os.environ.get(env_key) or "").strip()
        if v:
            ai[k] = v
    if (os.environ.get("AI_ENABLED") or "").strip().lower() in ("0", "false", "off"):
        ai["enabled"] = False
    rs = (os.environ.get("REFRESH_SECONDS") or "").strip()
    if rs.isdigit():
        cfg["refresh_seconds"] = max(3, min(120, int(rs)))
    return cfg


def save_config(cfg):
    if READONLY_CONFIG:
        return False
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return True


def mask_key(k):
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return k[:4] + "*" * (len(k) - 8) + k[-4:]


SYS_PROMPT = ("你是一名严谨的证券与基金分析助手。你只能基于用户提供的实时数据进行分析，"
              "不得编造数据或预测具体价格。输出要求：1）先给结论（1句话）；2）再给 3-5 条理由，"
              "每条都要引用给出的数据；3）最后给风险提示。用中文，控制在 400 字以内，"
              "不要使用夸张措辞，不要承诺收益。")


def build_prompt(a, question=""):
    lines = ["标的：%s（%s）" % (a.get("name"), a.get("code")),
             "类型：%s" % ("场外基金" if a.get("kind") == "fund" else "股票/ETF"),
             "最新价/净值：%s，涨跌幅：%s" % (a.get("price"), pct_str(a.get("pct"))),
             "规则引擎综合评分：%s/100（%s）" % (a.get("score"), a.get("level")),
             "分项：" + "；".join("%s %s分(权重%s%%)" % (d["name"], d["score"], d["weight"])
                                for d in a.get("dimensions", []))]
    if a.get("bullets"):
        lines.append("积极信号：" + "；".join(a["bullets"]))
    if a.get("risks"):
        lines.append("风险信号：" + "；".join(a["risks"]))
    ind = {k: (round(v, 3) if isinstance(v, float) else v)
           for k, v in (a.get("indicators") or {}).items() if v is not None}
    if ind:
        lines.append("技术指标：" + json.dumps(ind, ensure_ascii=False))
    if a.get("kind") == "fund":
        d = a.get("detail") or {}
        lines.append("基金信息：类型 %s，规模 %s 元，基金经理 %s，成立日 %s"
                     % (d.get("type"), d.get("scale"), d.get("manager"), d.get("estab_date")))
    q = question.strip() or "请判断当前是否值得投入，并说明理由与风险。"
    lines.append("用户问题：" + q)
    lines.append("请基于以上数据回答，最后附一句风险提示。")
    return "\n".join(lines)


def call_llm(a, question=""):
    cfg = load_config()["ai"]
    if not cfg.get("api_key"):
        return {"ok": False, "error": "还没有配置大模型 API Key。可在右上角「设置」里填入 DeepSeek 或豆包的 key。"}
    base = (cfg.get("base_url") or "").rstrip("/")
    model = (cfg.get("model") or "").strip()
    if not base or not model:
        return {"ok": False, "error": "大模型配置不完整（缺少接口地址或模型名）。"}
    url = base + "/chat/completions"
    body = {"model": model, "temperature": 0.4, "max_tokens": 1200,
            "messages": [{"role": "system", "content": SYS_PROMPT},
                         {"role": "user", "content": build_prompt(a, question)}]}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["api_key"], "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        text = d["choices"][0]["message"]["content"]
        return {"ok": True, "text": text, "model": model}
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            detail = ""
        return {"ok": False, "error": "大模型接口返回错误 %s：%s" % (e.code, detail)}
    except Exception as e:
        return {"ok": False, "error": "调用大模型失败：%s" % e}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "GuJiDingPan/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("DEBUG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path):
        if not os.path.isfile(path):
            self.send_json({"ok": False, "error": "not found"}, 404)
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8", "ignore"))
        except Exception:
            return {}

    # ---- 访问口令
    PUBLIC_API = ("/api/health", "/api/auth")

    def pass_ok(self):
        if not SITE_PASS:
            return True
        got = (self.headers.get("X-Site-Pass") or "").strip()
        if not got:
            m = re.search(r"(?:^|;\s*)gj_pass=([^;]+)", self.headers.get("Cookie") or "")
            if m:
                got = urllib.parse.unquote(m.group(1)).strip()
        if not got:
            return False
        try:
            return hmac.compare_digest(got, SITE_PASS)
        except Exception:
            return False

    def need_pass(self):
        return self.send_json({"ok": False, "need_pass": True,
                               "error": "需要访问口令"}, 401)

    # ---- 路由
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        q = lambda k, d=None: (qs.get(k) or [d])[0]
        try:
            if path in ("/", "/index.html"):
                return self.send_file(os.path.join(WEB_DIR, "index.html"))
            if path.startswith("/api/"):
                if path not in self.PUBLIC_API and not self.pass_ok():
                    return self.need_pass()
                return self.api_get(path, q)
            rel = path.lstrip("/").replace("..", "")
            return self.send_file(os.path.join(WEB_DIR, rel))
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self.send_json({"ok": False, "error": str(e)}, 500)
            except Exception:
                pass

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        body = self.read_body()
        try:
            if path == "/api/auth":
                p = str(body.get("password") or "").strip()
                if not SITE_PASS or (p and hmac.compare_digest(p, SITE_PASS)):
                    return self.send_json({"ok": True, "need_pass": bool(SITE_PASS)})
                return self.send_json({"ok": False, "error": "口令不对"}, 401)
            if path.startswith("/api/") and not self.pass_ok():
                return self.need_pass()
            if path == "/api/ai":
                uid = str(body.get("uid") or "")
                question = str(body.get("question") or "")
                if uid.startswith("of"):
                    a = analyze_fund(uid[2:])
                else:
                    a = analyze_stock(uid)
                res = call_llm(a, question)
                if res.get("ok"):
                    res["disclaimer"] = DISCLAIMER
                return self.send_json(res)
            if path == "/api/config":
                cfg = load_config()
                ai = cfg.get("ai") or {}
                if "api_key" in body:
                    ai["api_key"] = str(body.get("api_key") or "").strip()
                if "base_url" in body:
                    ai["base_url"] = str(body.get("base_url") or "").strip()
                if "model" in body:
                    ai["model"] = str(body.get("model") or "").strip()
                if "enabled" in body:
                    ai["enabled"] = bool(body.get("enabled"))
                if "refresh_seconds" in body:
                    try:
                        cfg["refresh_seconds"] = max(3, min(120, int(body["refresh_seconds"])))
                    except Exception:
                        pass
                cfg["ai"] = ai
                if not save_config(cfg):
                    return self.send_json({"ok": False,
                                           "error": "线上版配置由服务端环境变量管理，不能在页面上改"}, 400)
                return self.send_json({"ok": True, "ai": {
                    "enabled": ai.get("enabled", True), "base_url": ai.get("base_url"),
                    "model": ai.get("model"), "has_key": bool(ai.get("api_key")),
                    "key_masked": mask_key(ai.get("api_key")),
                }, "refresh_seconds": cfg.get("refresh_seconds", 8)})
            return self.send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)}, 500)

    def api_get(self, path, q):
        if path == "/api/health":
            return self.send_json({"ok": True, "time": time.time(),
                                   "need_pass": bool(SITE_PASS)})
        if path == "/api/config":
            cfg = load_config()
            ai = cfg.get("ai") or {}
            return self.send_json({"ok": True, "presets": AI_PRESETS,
                                   "readonly": READONLY_CONFIG,
                                   "refresh_seconds": cfg.get("refresh_seconds", 8),
                                   "ai": {"enabled": ai.get("enabled", True),
                                          "base_url": ai.get("base_url"),
                                          "model": ai.get("model"),
                                          "has_key": bool(ai.get("api_key")),
                                          "key_masked": mask_key(ai.get("api_key"))}})
        if path == "/api/indices":
            return self.send_json({"ok": True, "items": indices()})
        if path == "/api/search":
            items = search(q("key", ""), 12)
            return self.send_json({"ok": True, "items": items})
        if path == "/api/resolve":
            r = resolve(q("sym", ""))
            return self.send_json({"ok": bool(r), "item": r})
        if path == "/api/quotes":
            uids = [x.strip() for x in (q("uids") or "").split(",") if x.strip()]
            stock_uids = [u for u in uids if not u.startswith("of") and u not in GOLD]
            gold_uids = [u for u in uids if u in GOLD]
            fund_codes = [u[2:] for u in uids if u.startswith("of")]
            items = []
            try:
                qs = tencent_quotes(stock_uids) if stock_uids else {}
            except Exception:
                qs = {}
            for u in stock_uids:
                if u in qs:
                    items.append(qs[u])
            for u in gold_uids:
                try:
                    items.append(gold_quote(u))
                except Exception:
                    pass
            if fund_codes:
                fq = fund_quotes(fund_codes)
                for c in fund_codes:
                    if c in fq:
                        items.append(fq[c])
            return self.send_json({"ok": True, "items": items, "ts": time.time()})
        if path == "/api/gold":
            return self.send_json({"ok": True, "items": gold_list(), "ts": time.time()})
        if path == "/api/hot":
            kind = q("kind", "stock")
            if kind == "fund":
                metric = q("metric", "1m")
                return self.send_json({"ok": True, "kind": "fund", "metric": metric,
                                       "items": hot_funds(metric), "ts": time.time()})
            metric = q("metric", "d5")
            return self.send_json({"ok": True, "kind": "stock", "metric": metric,
                                   "items": hot_stocks(metric), "ts": time.time()})
        if path == "/api/detail":
            uid = q("uid", "")
            if uid.startswith("of"):
                ov = fund_overview(uid[2:])
                return self.send_json({"ok": True, "kind": "fund", "fund": ov})
            if uid in GOLD:
                g = GOLD[uid]
                qd = gold_quote(uid)
                info = mk(uid, g["code"], g["name"], "GOLD", "gold", g.get("secid", ""))
                return self.send_json({"ok": True, "kind": "gold", "quote": qd, "extra": {},
                                       "moneyflow": None, "info": info})
            info = resolve(uid) or mk(uid, uid[2:], uid, uid_market(uid).upper(), "stock", "")
            real = info["uid"]
            is_idx = info.get("kind") == "index"
            secid = secid_of(real, info.get("secid"))
            # 行情 / 盘口 / 资金流 / 区间表现 并发拉取
            qd, em, mf, perf = parallel([
                lambda: tencent_quotes([real]).get(real) or {},
                lambda: {} if is_idx else em_detail(secid),
                lambda: moneyflow(secid, real) if uid_market(real) in ("sh", "sz", "bj") else None,
                lambda: index_perf(real) if is_idx else None,
            ])
            qd, em = qd or {}, em or {}
            for k in ("pe", "pb", "turnover", "vol_ratio", "amp", "total_mv", "float_mv"):
                if qd.get(k) in (None, 0) and em.get(k):
                    qd[k] = em[k]
            if em.get("name") and not qd.get("name"):
                qd["name"] = em["name"]
            qd["kind"] = info.get("kind")
            qd["market"] = info.get("market")
            return self.send_json({"ok": True, "kind": info.get("kind"), "quote": qd,
                                   "extra": em, "moneyflow": mf, "info": info, "perf": perf})
        if path == "/api/kline":
            uid, period = q("uid", ""), q("period", "day")
            count = int(fnum(q("count", "240"), 240) or 240)
            bars = kline(uid, period, max(30, min(800, count)))
            return self.send_json({"ok": True, "uid": uid, "period": period, "bars": bars})
        if path == "/api/minute":
            return self.send_json(dict({"ok": True}, **minute(q("uid", ""))))
        if path == "/api/moneyflow":
            uid = q("uid", "")
            if uid in GOLD:
                return self.send_json({"ok": True, "moneyflow": None})
            info = resolve(uid) or mk(uid, uid[2:], uid, uid_market(uid).upper(), "stock", "")
            return self.send_json({"ok": True, "moneyflow": moneyflow(secid_of(info["uid"], info.get("secid")), info["uid"])})
        if path == "/api/fund":
            return self.send_json(dict({"ok": True}, **fund_overview(q("code", ""))))
        if path == "/api/rank":
            return self.send_json({"ok": True, "items": rank(q("type", "up"), 20)})
        if path == "/api/analyze":
            uid = q("uid", "")
            if uid.startswith("of"):
                return self.send_json(analyze_fund(uid[2:]))
            return self.send_json(analyze_stock(uid))
        return self.send_json({"ok": False, "error": "unknown api"}, 404)


def _warm_up():
    """线上版：启动后把首页默认要用的数据先拉一遍，避免第一位访客撞冷启动超时。"""
    time.sleep(0.5)
    for fn in (indices, gold_list, lambda: hot_stocks("d5"), lambda: hot_funds("1m")):
        try:
            fn()
        except Exception:
            pass


def main():
    os.makedirs(WEB_DIR, exist_ok=True)
    if not READONLY_CONFIG and not os.path.exists(CONFIG_PATH):
        try:
            save_config(load_config())
        except Exception:
            pass
    ThreadingHTTPServer.allow_reuse_address = True
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        if HOST != "127.0.0.1":
            raise
        print("=" * 46)
        print("  启动失败：端口 %d 已被占用（%s）" % (PORT, e))
        print("  解决办法：用记事本打开 启动.bat，把 PORT=8765 改成别的数字，")
        print("  比如 PORT=8790，然后重新双击启动。")
        print("=" * 46)
        input("按回车键关闭…")
        return
    url = "http://127.0.0.1:%d" % PORT
    if HOST == "127.0.0.1":
        print("=" * 46)
        print("  股基盯盘 已启动")
        print("  打开浏览器访问： %s" % url)
        print("  关闭这个窗口即可停止服务")
        if SITE_PASS:
            print("  访问口令：已启用")
        print("=" * 46)
        if os.environ.get("NO_BROWSER") != "1":
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    else:
        sys.stderr.write("guji-api listening on %s:%d (pass=%s)\n"
                         % (HOST, PORT, "on" if SITE_PASS else "off"))
        threading.Thread(target=_warm_up, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
