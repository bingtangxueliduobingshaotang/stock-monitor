# -*- coding: utf-8 -*-
r"""
策略池监控推送脚本（GitHub Actions 部署版，自包含无需其他依赖）

用法: python stock_monitor.py [intraday|close|monitor]
  intraday - 10:30 / 14:30 盘中对策（现价/成本/浮盈亏/触发/动作+理由）
  close    - 16:00 收盘复盘 + 明日预案
  monitor  - 盘中每 10 分钟检查，仅在触发买/卖信号或关键位时推送（当天同信号去重）

配置: config.json（策略池标的、成本、关键位，随时可改）
推送: PushPlus（token 取自环境变量 PUSHPLUS_TOKEN，或 config.json 的 pushplus_token）
"""
import json
import random
import time
import os
import sys
import urllib.request
import base64
import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
# 配置来源（2026-11-12 为「转 public」改造）：
#   优先读环境变量 CONFIG_JSON（GitHub Secret，仓库公开后别人也看不到）
#   没有则退回同目录 config.json（本地调试用；公开前必须删掉）
_cj = os.environ.get("CONFIG_JSON")
if _cj and _cj.strip():
    CFG = json.loads(_cj)
else:
    CFG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
TOKEN = os.environ.get("PUSHPLUS_TOKEN") or CFG.get("pushplus_token", "")
POOL = CFG["pool"]
STATE_FILE = os.path.join(BASE, "state", "last_alerts.json")
BJ = datetime.timezone(datetime.timedelta(hours=8))


# ---------------- 数据层 ----------------
def http_get(url, gbk=False):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=20).read()
    return raw.decode("gbk", errors="ignore") if gbk else raw.decode("utf-8", errors="ignore")


def realtime(codes):
    """腾讯实时行情 -> {code: dict}"""
    out = {}
    raw = http_get("https://qt.gtimg.cn/q=" + ",".join(codes), gbk=True)
    for line in raw.strip().split(";"):
        if '="' not in line:
            continue
        code = line.split("=")[0].split("_")[-1]
        p = line.split('="')[1].strip('"').split("~")
        if len(p) < 40:
            continue
        try:
            out[code] = {
                "name": p[1], "price": float(p[3]), "prev": float(p[4]),
                "open": float(p[5]), "high": float(p[33]), "low": float(p[34]),
                "chg": float(p[32]),
                "vol": float(p[6]) if p[6] else 0.0,      # 手
                "amt": float(p[37]) if p[37] else 0.0,    # 万元
                "vr": float(p[49]) if len(p) > 49 and p[49] else 0.0,   # 量比
            }
        except Exception:
            continue
    return out


def kline(code, n=140):
    """日线 -> [[date,open,close,high,low,vol], ...]（腾讯为主，失败自动切新浪；盘中最后一根为动态）"""
    try:
        url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq"
               % (code, n))
        j = json.loads(http_get(url))
        d = j["data"][code]
        bars = d.get("qfqday") or d.get("day")
        out = [[b[0], float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])] for b in bars]
        out = [b for b in out if b[5] > 0]
        if len(out) > 60:
            return out
    except Exception:
        pass
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           "?symbol=%s&scale=240&ma=no&datalen=%d" % (code, n))
    arr = json.loads(http_get(url))
    out = []
    for it in arr:
        try:
            out.append([str(it["day"]), float(it["open"]), float(it["close"]),
                        float(it["high"]), float(it["low"]), float(it.get("volume", 0))])
        except Exception:
            continue
    return [b for b in out if b[5] > 0]


def is_trading_day():
    """A股交易日自检：上证指数实时行情的最后成交时间是否今天（自动识别节假日，零维护）
    FORCE_TRADING=1 仅供本地回归测试绕过（2026-10-24 加）"""
    if os.environ.get("FORCE_TRADING") == "1":
        return True
    try:
        raw = http_get("https://qt.gtimg.cn/q=sh000001", gbk=True)
        p = raw.split('="')[1].split("~")
        ts = p[30] if len(p) > 30 else ""
        return ts.startswith(datetime.datetime.now(BJ).strftime("%Y%m%d"))
    except Exception:
        return True


def in_window(mode, t=None):
    """有效时段守卫（北京时间）：防止延迟触发的班次在盘后乱推（误导性信号）。
    用户 2026-10-20 定（最终版）：monitor 窗口=9:15-11:30 或 13:00-15:00（A股+集合竞价，午休静默）；
    intraday 对策照旧 9:25-15:05；close: 15:00-23:59；其余一律静默。"""
    if t is None:
        _n = datetime.datetime.now(BJ)
        t = _n.hour * 100 + _n.minute
    if mode == "morning":
        return 925 <= t <= 940
    if mode == "monitor":
        return (925 <= t <= 1130) or (1300 <= t <= 1500)   # 9:25 起（20 分前可撤单，25 分才是定价）
    if mode == "intraday":
        return 925 <= t <= 1505
    if mode == "fast":
        # 分钟级告警：只在连续竞价时段（9:30-11:30 / 13:00-15:00）
        return (930 <= t <= 1130) or (1300 <= t <= 1500)
    if mode == "close":
        return 1500 <= t <= 1800
    return True


def market_line():
    """大盘概况一行"""
    try:
        raw = http_get("https://qt.gtimg.cn/q=sh000001,sz399001,sz399006", gbk=True)
        out = []
        for line in raw.strip().split(";"):
            if '="' not in line:
                continue
            p = line.split('="')[1].strip('"').split("~")
            out.append("%s %s（%s%%）" % (p[1], p[3], p[32]))
        return "**大盘**： " + " ｜ ".join(out) if out else ""
    except Exception:
        return ""


def ma(a, n, i):
    if i + 1 < n:
        return None
    return sum(a[i + 1 - n:i + 1]) / float(n)


# ---------------- 信号层（与手册 V4.0 / 同花顺公式同阈值） ----------------
def signals(bars):
    o = [b[1] for b in bars]
    c = [b[2] for b in bars]
    h = [b[3] for b in bars]
    l = [b[4] for b in bars]
    v = [b[5] for b in bars]
    i = len(bars) - 1
    m5, m20, m60 = ma(c, 5, i), ma(c, 20, i), ma(c, 60, i)
    m5p, m20p, m60p = ma(c, 5, i - 1), ma(c, 20, i - 1), ma(c, 60, i - 1)
    vm5p = ma(v, 5, i - 1)
    _now = datetime.datetime.now(BJ)
    _t = _now.hour * 60 + _now.minute
    if _t < 570:
        _r = 1.0   # 盘前/凌晨：按最近完整交易日算（避免量比被折算放大）
    else:
        _r = min(max((max(0, min(_t, 690) - 570) + max(0, min(_t, 900) - 780)) / 240.0, 0.05), 1.0)
    vr = (v[i] / vm5p / _r) if vm5p else 0
    if not (m5 and m20 and m60 and vm5p and m5p and m20p and m60p):
        return None
    zf = c[i] / c[i - 1] - 1
    st = h[i] - l[i]
    sy = min(o[i], c[i]) - l[i]
    sy2 = h[i] - max(o[i], c[i])
    kong = m5 < m20 < m60
    hh20p = max(h[i - 20:i])
    ll20p = min(l[i - 20:i])
    hv60 = max(v[i - 59:i + 1]) if i >= 59 else max(v[:i + 1])
    # 昨日的单针形态（供今日 B4 确认）
    sty, syy = h[i - 1] - l[i - 1], min(o[i - 1], c[i - 1]) - l[i - 1]
    prev_b4 = sty > 0 and syy / sty >= 0.5 and l[i - 1] <= m20p * 1.02 and c[i - 1] >= c[i - 2] * 0.97

    hits = []
    if zf >= 0.05 and vr >= 1.8 and c[i - 1] <= m20p < c[i]:
        hits.append(("B1", "标志性大阳线（放量+5%站上20日线）"))
    if c[i] > hh20p and vr >= 1.8:
        hits.append(("B2", "放量真突破（破20日高+量比1.8）"))
    if c[i] > hh20p and c[i - 1] > max(h[i - 21:i - 1]):
        hits.append(("B3", "两天确认（连续站上20日高）"))
    if prev_b4 and c[i] >= c[i - 1]:
        hits.append(("B4", "底分型确认（昨日单针+今日收红）"))
    if c[i] < ll20p * 0.98 and c[i - 1] >= ll20p:
        hits.append(("S1", "箱体下沿失守"))
    if c[i] < m5 and c[i - 1] >= m5p:
        hits.append(("S2", "破5日线（短线生命线）"))
    if c[i] < m20 * 0.98 and c[i - 1] >= m20p:
        hits.append(("S3", "破20日线（波段分界）"))
    if c[i] < m60 and c[i - 1] >= m60p:
        hits.append(("S4", "破60日线（中线分界）"))
    if v[i] >= hv60 and st > 0 and sy2 / st >= 0.30 and zf < 0.03:
        hits.append(("S5", "天量见顶（60日天量+长上影+滞涨）"))
    return {"hits": hits, "kong": kong, "close": c[i], "m5": m5, "m20": m20, "m60": m60,
            "zf": zf * 100, "vr": round(vr, 2), "date": bars[i][0]}


def ma_price(code, n):
    """算 N 日均线价（给 config 里的 {"ma":5} 动态关键位用）
    为什么需要：写死的"5日线 6.90"每天都会变，硬编码第二天就失效。
    """
    try:
        ks = kline(code, n + 4)
        if len(ks) < n:
            return None
        return sum(b[2] for b in ks[-n:]) / float(n)
    except Exception:
        return None


def level_price(code, lv):
    """取关键位的实际价格：写了 ma 就现算，否则用 price"""
    if lv.get("ma"):
        _p = ma_price(code, int(lv["ma"]))
        if _p:
            return _p
    return lv.get("price")


def level_status(price, lv):
    """关键位状态"""
    p = lv.get("_px") or lv["price"]
    if lv["type"] == "down":
        if price < p:
            return "跌破", True
        if price <= p * 1.02:
            return "临近", False
    else:
        if price >= p:
            return "触及", True
        if price >= p * 0.98:
            return "临近", False
    return None, False


def _today_levels(code, price, item, max_pct=8.0):
    """只给今天还有意义的档位：现价上方最近 1 个压力、下方最近 1 个支撑（±8% 内）"""
    ups, dns = [], []
    if not price:
        return []
    for lv in item.get("levels", []):
        px = level_price(code, lv)
        if not px:
            continue
        dist = (px / price - 1) * 100
        if lv["type"] == "up" and 0 < dist <= max_pct:
            ups.append((lv, px, dist))
        elif lv["type"] == "down" and -max_pct <= dist < 0:
            dns.append((lv, px, dist))
    ups.sort(key=lambda x: x[2])
    dns.sort(key=lambda x: -x[2])
    return ups[:1] + dns[:1]


def position_layers(sg, hits, broke_half, broke_full, level_touch):
    """目标仓位（0-10 层，10=该票满配）。v2：
    基础档 空头=2（持有观察）/ 中性=4 / 多头=6；
    减半级破位 -2（下限1）；全清级破位 → 0；S类触发 -1（下限1）；B类(非空头) +3；上破 +1"""
    if not sg:
        return None, ""
    m5, m20, m60 = sg["m5"], sg["m20"], sg["m60"]
    if m5 > m20 > m60:
        base, why = 6, "多头排列"
    elif sg["kong"]:
        base, why = 2, "空头·持有观察"
    else:
        base, why = 4, "趋势中性"
    sell = any(n.startswith("S") for n, _ in hits)
    buy = any(n.startswith("B") for n, _ in hits)
    if broke_full:
        base = 0
        why += "·破全清线"
    elif broke_half:
        base = max(1, base - 2)
        why += "·破减半线"
    elif sell:
        base = max(1, base - 1)
        why += "·卖出信号"
    if buy and not sg["kong"]:
        base = min(10, base + 3)
        why += "·买入信号"
    if level_touch and base > 0:
        base = min(10, base + 1)
        why += "·上破关键位"
    return base, why


# ---------------- 推送层 ----------------
# ===== 灵活性与动态门槛（2026-10-23 用户要求："灵活一点、举一反三"）=====
# 量能口径（2026-10-23 用户纠正：不能按点位线性外推，只能跟学习者积累样本）
# 样本来源见 stock_helper/量能口径库.md；这里只放"最近一次学到的口径"
_VOL_SAMPLES = [
    # (点位档, 及格, 达标, 确认, 来源)
    (3700, 1.8, 1.9, 2.0, "老刘10-23(1.8起码/2万很好)+小寒/教主"),
]


def vol_threshold(price):
    """当前点位对应的"及格"量能（万亿）。取点位上下 150 点内最近样本；无样本则用最近档并标注"""
    if not price:
        return 1.7
    best = None
    for p, ok, good, conf, src in _VOL_SAMPLES:
        d = abs(price - p)
        if d <= 150 and (best is None or d < best[0]):
            best = (d, ok)
    if best:
        return best[1]
    # 无同档样本：用最近档，不臆造
    near = min(_VOL_SAMPLES, key=lambda x: abs(price - x[0]))
    return near[1]


def vol_ref(price):
    """返回 (及格, 达标, 确认, 来源, 是否同档) —— 推送文案直接引用，不自己算"""
    if not price:
        return 1.7, 1.8, 1.9, "默认", False
    for p, ok, good, conf, src in _VOL_SAMPLES:
        if abs(price - p) <= 150:
            return ok, good, conf, src, True
    near = min(_VOL_SAMPLES, key=lambda x: abs(price - x[0]))
    return near[1], near[2], near[3], near[4], False


_CACHE = {}


def _cached(key, ttl, fn):
    """简单缓存（同一次运行内避免重复网络请求，2026-10-25 加）"""
    import time as _t
    now = _t.time()
    v = _CACHE.get(key)
    if v and now - v[0] < ttl:
        return v[1]
    r = fn()
    _CACHE[key] = (now, r)
    return r


def market_amount():
    return _cached("amount", 55, _market_amount_raw)


def _market_amount_raw():
    """两市成交额（万亿）"""
    try:
        raw = http_get("https://qt.gtimg.cn/q=sh000001,sz399001", gbk=True)
        amt = 0.0
        for line in raw.strip().split(";"):
            if '="' not in line:
                continue
            p = line.split('="')[1].strip('"').split("~")
            if len(p) > 37:
                try:
                    amt += float(p[37]) * 10000
                except Exception:
                    pass
        return amt / 1000000000000.0 if amt else None
    except Exception:
        return None


# ===== 市场状态机（2026-10-23：七阶段 + 迁移条件）=====
REGIME = {
    1: ("单边下跌·阴跌段", "不猜底，等极端", 2),
    2: ("单边下跌·极端段", "看情绪和缺口，第 3 个缺口才动手", 2),
    3: ("情绪反扑", "敢上，但打一波就走", 6),
    4: ("反弹修复", "回踩买，破 5 日线减", 7),
    5: ("上涨趋势·健康", "拿住，别乱动", 10),
    6: ("上涨趋势·过热", "分批止盈，不追", 5),
    7: ("高位做头/滞涨", "清仓，等下一轮", 3),
}


# ===== 反趋势特例（2026-10-23 用户：指数空头但个别票很强，这种特例能赚大钱）=====
def reverse_strong(code):
    """逆势走强判定：指数近 10 日跌 ≥3%，该票近 10 日不跌（≥0%），且站在 5 日线上
    返回 (是否成立, 说明)"""
    try:
        idx = kline("sh000001", 16)
        ks = kline(code, 16)
        if len(idx) < 11 or len(ks) < 11:
            return False, ""
        idx_ret = (idx[-1][2] / idx[-11][2] - 1) * 100
        stk_ret = (ks[-1][2] / ks[-11][2] - 1) * 100
        ma5 = sum(b[2] for b in ks[-5:]) / 5.0
        price = ks[-1][2]
        if idx_ret <= -3 and stk_ret >= 0 and price > ma5:
            return True, "指数10日 %+.1f%%，该票 %+.1f%%（逆势）且站上5日线" % (idx_ret, stk_ret)
        return False, ""
    except Exception:
        return False, ""


# ===== 量能节奏预警（2026-10-23 用户问：量以后会预警吗）=====
# ===== 分钟级脉冲放量（用户 2026-10-23：最重要的是一两分钟内的快速放量）=====
def minute_bars(code="sh000001"):
    """抓当日分时：[(HHMM, 价格, 每分钟成交量股, 每分钟成交额元)]"""
    try:
        raw = http_get("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + code)
        j = json.loads(raw)
        arr = j["data"][code]["data"]["data"]
        out, prev_v, prev_a = [], 0.0, 0.0
        for row in arr:
            p = row.split()
            if len(p) < 4:
                continue
            t, price, cum_v, cum_a = p[0], float(p[1]), float(p[2]), float(p[3])
            if t > "1500":                     # 排除收盘集合竞价
                break
            out.append((t, price, cum_v - prev_v, cum_a - prev_a))
            prev_v, prev_a = cum_v, cum_a
        return out
    except Exception:
        return []


# ===== 龙头异动（2026-10-23 用户：宁王/华天/中信这些龙头的异动也是信号）=====
LEADERS = [
    # 权重/指数锚
    ("sz300750", "宁德时代", "创业板+新能源锚"),
    ("sh600519", "贵州茅台", "白酒/消费"),
    ("sh601318", "中国平安", "保险/大金融"),
    ("sh600036", "招商银行", "银行"),
    # 成长主线
    ("sh603259", "药明康德", "创新药/CXO"),
    ("sh600276", "恒瑞医药", "创新药/龙头"),
    ("sz002371", "北方华创", "半导体设备"),
    ("sz002185", "华天科技", "半导体封测"),
    ("sz300502", "新易盛", "光模块"),
    ("sz300308", "中际旭创", "光模块/算力"),
    ("sh601138", "工业富联", "AI服务器"),
    # 机器人/新能源
    ("sz300124", "汇川技术", "机器人/工控"),
    ("sz002050", "三花智控", "机器人/汽零"),
    ("sh601689", "拓普集团", "机器人/汽零"),
    ("sz002594", "比亚迪", "新能源车"),
    # 金融/周期/其他
    ("sh600030", "中信证券", "券商旗手"),
    ("sz300059", "东方财富", "券商/散户情绪"),
    ("sh601899", "紫金矿业", "有色/黄金"),
    ("sh601088", "中国神华", "煤炭/红利"),
    ("sh600031", "三一重工", "工程机械"),
]


def leader_move(lookback=12, mult=8.0, spike=3.0):
    """龙头异动：最近 lookback 分钟内 ①单分钟额 ≥ 前20分钟均额 mult 倍 或 ②5 分钟涨跌 ≥ spike%
    返回 [(名称, 方向, 说明, 时刻, 倍数, 该分钟额亿, 5分钟涨跌%)]"""
    out = []
    for code, name, tag in LEADERS:
        try:
            bars = minute_bars(code)
            if len(bars) < 25:
                continue
            n = len(bars)
            start = max(20, n - lookback)
            for i in range(start, n):
                base_amt = sum(b[3] for b in bars[i - 20:i]) / 20.0
                if base_amt <= 0:
                    continue
                ratio = bars[i][3] / base_amt
                chg5 = 0.0
                if i >= 5 and bars[i - 5][1]:
                    chg5 = (bars[i][1] / bars[i - 5][1] - 1) * 100
                if ratio >= mult or abs(chg5) >= spike:
                    direction = "拉升" if chg5 >= 0 else "跳水"
                    out.append((name, direction, tag, "%s:%s" % (bars[i][0][:2], bars[i][0][2:]),
                                round(ratio, 1), bars[i][3] / 1e8, round(chg5, 2)))
                    break
        except Exception:
            continue
    return out


def volume_pulse(lookback=12, mult=3.5):
    """检测最近 lookback 分钟内的脉冲：单分钟量 ≥ 前 20 分钟均量 mult 倍，或连续 2 分钟 ≥ 2.5 倍
    返回 [(HH:MM, 倍数, 该分钟成交额亿, 价格, 当分钟涨跌%)]"""
    bars = minute_bars()
    if len(bars) < 25:
        return []
    hits = []
    n = len(bars)
    start = max(20, n - lookback)
    for i in range(start, n):
        base_slice = bars[i - 20:i]
        base = sum(b[2] for b in base_slice) / 20.0
        if base <= 0:
            continue
        cur = bars[i][2]
        ratio = cur / base
        prev_price = bars[i - 1][1]
        chg = (bars[i][1] / prev_price - 1) * 100 if prev_price else 0
        ok = ratio >= mult
        if not ok and i > 0:
            prev_ratio = bars[i - 1][2] / base
            ok = (ratio >= 2.5 and prev_ratio >= 2.5)      # 连续两分钟
        if ok:
            hits.append(("%s:%s" % (bars[i][0][:2], bars[i][0][2:]),
                         round(ratio, 1), bars[i][3] / 1e8, bars[i][1], round(chg, 2)))
    return hits


# ===== 策略池量能同比 + 板块对比（2026-10-23 用户要求）=====
# 板块篮子：策略池标的 → (板块名, [同板块代表股3只], 龙头)
# 用同板块多只代表股的等权均值作为"板块涨跌"（东财板块接口不稳定，2026-10-25 改）
# 开盘分歧判定用的**板块参照标的**（2026-11-09 用户实例催生）
# 为什么需要：2026-11-05 上证低开 -1.07%、科创50 低开 -2.33%、588710 低开 -3.66%，
# 但 159516 却高开 +1.9% —— 按个股判会得出"高开不能买"，按板块判是"大分歧可打底仓"，结论相反。
# 规则：个股"一致(高开)"但板块"分歧(低开)" → 以板块为准，标 🟢(板块)
SECTOR_ETF_REF = {
    "sz159516": ("sh588710", "科创半导体"),     # 半导体设备ETF → 科创半导体ETF
}

SECTOR_BASKET = {
    "sz000425": ("工程机械", ["sh600031", "sz000528", "sz000157"], "sh600031"),   # 三一/柳工/中联，龙头三一
    "sh600469": ("轮胎汽零", ["sh601966", "sh601058", "sz002984"], "sh601966"),   # 玲珑/赛轮/森麒麟
    "sh520700": ("创新药", ["sh600276", "sh603259", "sh688235"], "sh600276"),     # 恒瑞/药明/百济
    "sz159516": ("半导体设备", ["sz002371", "sh688012", "sh688072"], "sz002371"), # 北方华创/中微/拓荆
    "sh512880": ("券商", ["sh600030", "sz300059", "sh601688"], "sh600030"),       # 中信/东财/华泰
    "sz159559": ("机器人", ["sz300124", "sz002050", "sh601689"], "sz300124"),     # 汇川/三花/拓普
    "sz002738": ("有色锂", ["sh601899", "sz002460", "sz002466"], "sh601899"),     # 紫金/赣锋/天齐
    "sh515880": ("通信", ["sz300308", "sz300502", "sz300394"], "sz300308"),      # 中际旭创/新易盛/天孚通信
    "sh588710": ("半导体设备", ["sz159516"], "sz159516"),                           # 对照半导体设备ETF
}


def _progress():
    """已过交易时间占比"""
    now = datetime.datetime.now(BJ)
    hm = now.hour * 60 + now.minute
    if 9 * 60 + 30 <= hm <= 11 * 60 + 30:
        p = hm - (9 * 60 + 30)
    elif 13 * 60 <= hm <= 15 * 60:
        p = 120 + (hm - 13 * 60)
    elif hm > 15 * 60:
        p = 240
    else:
        p = 1
    return max(1, min(240, p)) / 240.0


def pool_volume_pace():
    """策略池 7 只：今日额、较昨日同期增减%、预计全天额
    口径：今日量(手)×100 股 / (昨日全天量(股) × 进度)"""
    prog = _progress()
    codes = [i["code"] for i in POOL]
    rt = realtime(codes)
    rows = []
    for item in POOL:
        code, name = item["code"], item["name"]
        r = rt.get(code)
        if not r:
            continue
        try:
            ks = kline(code, 6)
            if len(ks) < 2:
                continue
            yest_shares = ks[-2][5]
            today_shares = r["vol"] * 100
            ratio = today_shares / (yest_shares * prog) if yest_shares and prog else None
            amt_yi = r["amt"] / 10000.0                    # 万元 → 亿元
            est = amt_yi / prog if prog > 0 else None
            rows.append((name, amt_yi, (ratio - 1) * 100 if ratio else None, est))
        except Exception:
            continue
    return rows


def pool_vs_peer():
    """策略池三层对比（用户 2026-10-25 要求）：个股 vs 所属板块均值 vs 板块龙头
    返回 [(名称, 个股chg, 板块名, 板块chg, 龙头名, 龙头chg, 结论)]"""
    need = list(dict.fromkeys([i["code"] for i in POOL] +
                             [c for _, (_, basket, ld) in SECTOR_BASKET.items() for c in basket] +
                             [ld for _, (_, _, ld) in SECTOR_BASKET.items()]))
    rt = {}
    for i in range(0, len(need), 40):
        rt.update(realtime(need[i:i + 40]))
    out = []
    for item in POOL:
        code, name = item["code"], item["name"]
        pack = SECTOR_BASKET.get(code)
        if not pack or code not in rt:
            continue
        sector, basket, leader = pack
        chgs = [rt[c]["chg"] for c in basket if c in rt]
        if not chgs:
            continue
        s_chg = sum(chgs) / len(chgs)
        l_chg = rt[leader]["chg"] if leader in rt else None
        c_chg = rt[code]["chg"]
        vs_sector = c_chg - s_chg
        if vs_sector >= 1.0 and (l_chg is None or c_chg >= l_chg):
            verdict = "**板块内最强**（强于板块 %.1f 个点，不弱于龙头）" % vs_sector
        elif vs_sector >= 1.0:
            verdict = "**强于板块** %.1f 个点，但龙头更强" % vs_sector
        elif vs_sector <= -1.0:
            verdict = "**弱于板块** %.1f 个点（拖后腿）" % abs(vs_sector)
        else:
            verdict = "跟随板块"
        out.append((name, c_chg, sector, s_chg,
                    (rt[leader]["name"] if leader in rt else "龙头"), l_chg, verdict))
    return out


def _week_ret(code, monday):
    """周涨跌%：以周一前一个交易日收盘为基准（避免原 6 根 K 线在周二/周三算错区间）"""
    try:
        ks = kline(code, 20)
        base = last = None
        for b in ks:
            if b[0] < monday:
                base = b[2]
            else:
                last = b[2]
        if base and last:
            return (last / base - 1) * 100
    except Exception:
        pass
    return None


def pool_week_peer(monday):
    """周度板块对比：给策略池本周表现每行补一句结论"""
    need = []
    for it in POOL:
        need.append(it["code"])
        pack = SECTOR_BASKET.get(it["code"])
        if pack:
            need += list(pack[1]) + [pack[2]]
    rets = {}
    for c in dict.fromkeys(need):
        r = _week_ret(c, monday)
        if r is not None:
            rets[c] = r
    out = {}
    for it in POOL:
        code = it["code"]
        w = rets.get(code)
        pack = SECTOR_BASKET.get(code)
        if w is None or not pack:
            continue
        sector, basket, leader = pack
        vals = [rets[c] for c in basket if c in rets]
        if not vals:
            continue
        diff = w - sum(vals) / len(vals)
        lw = rets.get(leader)
        if diff >= 2.0:
            if lw is None or w >= lw:
                out[code] = "**独立于板块走强**（强于板块均值 %.1f 个点）" % diff
            else:
                out[code] = "**板块内强势**（强于板块均值 %.1f 个点，但弱于龙头）" % diff
        elif diff <= -2.0:
            out[code] = "**弱于板块**（%.1f 个点）" % abs(diff)
        else:
            out[code] = "**跟随板块**"
    return out


def day_progress():
    """当前时刻的「已成交量占比」（A股日内分布曲线，非时间进度）"""
    now = datetime.datetime.now(BJ)
    hm = now.hour * 60 + now.minute
    if 9 * 60 + 30 <= hm <= 11 * 60 + 30:
        passed = hm - (9 * 60 + 30)
    elif 13 * 60 <= hm <= 15 * 60:
        passed = 120 + (hm - 13 * 60)
    elif hm > 15 * 60:
        passed = 240
    else:
        passed = 1
    passed = max(1, min(240, passed))
    _CURVE = [(15, 0.11), (30, 0.22), (45, 0.29), (60, 0.38), (75, 0.42),
              (90, 0.46), (105, 0.50), (120, 0.55), (135, 0.60), (150, 0.65),
              (165, 0.70), (180, 0.76), (195, 0.82), (210, 0.88), (225, 0.94), (240, 1.0)]
    for _m, _p in _CURVE:
        if passed <= _m:
            return _p
    return 1.0


def vs_yesterday(code, r=None):
    """今日累计量 vs 昨日同期（昨日全天量 × 日内占比）→ 放量/缩量百分比
    返回 (pct, 昨日同期量说明) ；pct>0 放量，<0 缩量"""
    try:
        r = r or (realtime([code]).get(code) or {})
        today_shares = (r.get("vol") or 0) * 100
        if not today_shares:
            return None
        ks = kline(code, 8)
        _today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
        hist = [b for b in ks if b[0] != _today]
        if not hist:
            return None
        yest = hist[-1][5]
        prog = day_progress()
        expect = yest * prog
        if expect <= 0:
            return None
        return (today_shares / expect - 1) * 100
    except Exception:
        return None


def vol_pace():
    """当前量能 vs 过去 5 日"同进度"量能，返回 (比值, 当前万亿, 推算全天万亿, 进度%)
    盘中任意时刻可用：已过交易分钟 / 240 作为进度"""
    try:
        now = datetime.datetime.now(BJ)
        hm = now.hour * 60 + now.minute
        # 交易分钟：9:30-11:30 = 120 分钟；13:00-15:00 = 120 分钟
        if 9 * 60 + 30 <= hm <= 11 * 60 + 30:
            passed = hm - (9 * 60 + 30)
        elif 13 * 60 <= hm <= 15 * 60:
            passed = 120 + (hm - 13 * 60)
        elif hm > 15 * 60:
            passed = 240
        else:
            passed = 1
        passed = max(1, min(240, passed))
        # 日内成交量分布（A股经验：开盘/尾盘集中，非均匀）
        # 累计占比表：分钟数 → 已成交量占比
        _CURVE = [(15, 0.11), (30, 0.22), (45, 0.29), (60, 0.38), (75, 0.42),
                  (90, 0.46), (105, 0.50), (120, 0.55), (135, 0.60), (150, 0.65),
                  (165, 0.70), (180, 0.76), (195, 0.82), (210, 0.88), (225, 0.94), (240, 1.0)]
        prog = 0.01
        for _m, _p in _CURVE:
            if passed <= _m:
                prog = _p
                break
        else:
            prog = 1.0
        amt = market_amount()
        if not amt:
            return None, None, None, prog * 100
        # 今日量用实时成交量（kline 盘中不含今日，2026-10-26 修正）
        rts = realtime(["sh000001"]).get("sh000001") or {}
        today_shares = (rts.get("vol") or 0) * 100
        ks = kline("sh000001", 8)
        _today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
        hist = [b for b in ks if b[0] != _today][-5:]
        if not hist or not today_shares:
            return None, amt, None, prog * 100
        avg_vol = sum(b[5] for b in hist) / float(len(hist))
        expect = avg_vol * prog
        ratio = today_shares / expect if expect > 0 else None
        return ratio, amt, amt / prog if prog > 0 else None, prog * 100
    except Exception:
        return None, None, None, 0


# ===== 通知分级（2026-10-23 用户问：怎么优化通知）=====
P0_TAGS = ("regime", "sent|ice", "sent|hot", "nt", "gap", "pt", "volpace", "adv", "pulse", "leader")
P2_TAGS = ("broker", "cyb", "ningde", "small", "bank", "vol|tier", "sent|sector")


def alert_level(tag):
    """P0=决策级（必推）；P2=参考级（限额）；其余 P1=执行级"""
    t = tag or ""
    if t in P0_TAGS or t.startswith(P0_TAGS):
        return "P0"
    if t in P2_TAGS or t.startswith(P2_TAGS):
        return "P2"
    return "P1"


def attack_advice():
    """大盘状态 + 攻防建议（用户 2026-10-23：预警里每天要有"该防守还是进攻"）"""
    try:
        n, name, tip, pos, ev = regime()
        if not n:
            return ""
        if pos <= 3:
            mode, adv = "防守", "防守为主：不加仓、不追高；有票的按关键位减，空仓的等信号"
        elif pos <= 6:
            mode, adv = "试探进攻", "可试探进攻：分批上、单票不重仓；涨一波先减，不恋战"
        else:
            mode, adv = "进攻", "进攻：趋势成立，回踩就买、拿住不动；只在跌破关键位时减"
        return "**📍 大盘状态：%d·%s（%s）**｜仓位上限 %d 成\n> 今日对策：%s" % (n, name, mode, pos, adv)
    except Exception:
        return ""


def vp_tag(r, code=None):
    """量价判读（用户 2026-10-25：不能只看涨幅，要看量比）
    返回 (标签, 提示)"""
    try:
        chg = r.get("chg", 0.0)
        vr = r.get("vr", 0.0)
        if not vr:
            return "", ""
        if chg > 0 and vr >= 2.0:
            return "放量上涨", "量价配合（强，可持续）"
        if chg > 0 and vr <= 0.6:
            return "缩量上涨", "**量价背离：虚涨，随时回落**"
        if chg < 0 and vr >= 2.0:
            return "放量下跌", "**有资金在出，别接**"
        if chg < 0 and vr <= 0.6:
            return "缩量下跌", "抛压不大，可能是洗盘"
        if abs(chg) < 0.3 and vr >= 1.8:
            return "放量滞涨", "**量放着但涨不动 = 有人在派**"
        return "", ""
    except Exception:
        return "", ""


def structure_signal():
    """底部结构识别（2026-11-09 自建：只看价格与量能，不复述任何人的话）
    launch = 放量启动后回踩中（买点）；hold = 启动后走强；none = 无结构
    """
    try:
        ks = kline("sh000001", 40)
        if len(ks) < 25:
            return "none", ""
        lows = [float(b[4]) for b in ks]
        closes = [float(b[2]) for b in ks]
        vols = [float(b[5]) for b in ks]
        n = len(ks)
        win_low = min(lows[-20:])
        tests = sum(1 for x in lows[-20:] if x <= win_low * 1.015)
        launch_i = None
        for i in range(n - 12, n):
            if i < 6:
                continue
            v5 = sum(vols[i-5:i]) / 5.0
            chg = (closes[i] / closes[i-1] - 1) * 100 if closes[i-1] else 0
            if vols[i] > v5 * 1.15 and chg > 1.5:
                launch_i = i
        if tests < 2 or launch_i is None:
            return "none", ""
        dev = (closes[-1] / closes[launch_i] - 1) * 100
        detail = "近20日%d次探%.0f不破｜放量启动收%.0f｜现价距启动%+.1f%%" % (tests, win_low, closes[launch_i], dev)
        if dev > 2:
            return "hold", detail
        if dev > -3:
            return "launch", detail
        return "none", detail
    except Exception:
        return "none", ""


def regime():
    """返回 (阶段号, 名称, 一句话, 仓位上限成数, 判定证据)"""
    try:
        sh = realtime(["sh000001"]).get("sh000001")
        ks = kline("sh000001", 30)
        if not sh or len(ks) < 21:
            return 0, "未知", "", 0, ""
        closes = [b[2] for b in ks]
        _st, _dt = structure_signal()
        if _st == "hold":
            return 7, "反弹确认·走强", "放量启动后已站上启动位", 7, _dt
        if _st == "launch":
            _m5 = sum(closes[-5:]) / 5.0
            _pos = "站在5日线" if sh["price"] >= _m5 else "略破5日线"
            return 6, "反弹确认·回踩", "放量启动后回踩，" + _pos + "；回踩是买点不是卖点", 5, _dt
        ma5 = sum(closes[-5:]) / 5.0
        ma10 = sum(closes[-10:]) / 10.0
        ma20 = sum(closes[-20:]) / 20.0
        c = sh["price"]
        amt = market_amount() or 0
        se = sentiment()
        zt, dt, lb = se.get("zt"), se.get("dt"), se.get("max_lb", 0)
        gn, _ = gap_rule()
        # 连涨连跌
        up_days = down_days = 0
        for i in range(len(ks) - 1, 0, -1):
            if ks[i][2] > ks[i - 1][2]:
                if down_days:
                    break
                up_days += 1
            elif ks[i][2] < ks[i - 1][2]:
                if up_days:
                    break
                down_days += 1
            else:
                break
        # 5 日跌幅
        d5 = (closes[-1] / closes[-6] - 1) * 100 if len(closes) >= 6 else 0
        # 放量滞涨
        stall = False
        if len(ks) >= 2 and ks[-2][5] > 0:
            stall = (ks[-1][5] / ks[-2][5] - 1 >= 0.30) and sh["chg"] < 0.2
        ev = "MA5 %.0f/MA10 %.0f/MA20 %.0f｜量 %.2f万亿｜涨停 %s/跌停 %s/连板 %s｜连涨%d连跌%d｜5日%+.1f%%" % (
            ma5, ma10, ma20, amt, zt, dt, lb, up_days, down_days, d5)
        # —— 判定（从极端到常规）——
        if zt is not None and (zt >= 100 or lb >= 7 or up_days >= 5):
            n = 6
        elif stall and c > ma20:
            n = 7
        elif (dt is not None and dt >= 40) or gn == 3 or d5 <= -6:
            # 极端段；若同时"放量达标 + 当日拉起" → 反扑（第 3 缺口/冰点都算极端触发）
            _need = vol_threshold(c)
            if amt and amt >= _need and sh["chg"] >= 0.3:
                n = 3
            else:
                n = 2
        elif amt and sh["chg"] >= 0.3 and (dt is None or dt < 40) and c > ma5 and up_days >= 1 and ma5 < ma10 < ma20:
            n = 4
        elif ma5 > ma10 > ma20 and c > ma20:
            n = 5
        elif c < ma20 and ma5 < ma10 < ma20:
            n = 1
        else:
            n = 4 if c > ma5 else 1
        name, tip, pos = REGIME[n]
        return n, name, tip, pos, ev
    except Exception:
        return 0, "未知", "", 0, ""


def market_mode():
    """市场状态（2026-10-23 用户校正）：
    strong  = 趋势级强势（量达标 + 指数走强 + 不是从冰点刚爬起来）
    rebound = 情绪反扑（冰点/连跌之后放量拉起）——**这时候不必要求均线多头**，
              因为连续大跌后本来必然空头排列；但要做的是"反弹交易"而非"趋势交易"
    weak    = 缩量下跌
    normal  = 其它
    """
    try:
        rs = realtime(["sh000001", "sz399006"])
        sh, cy = rs.get("sh000001"), rs.get("sz399006")
        amt = market_amount()
        need = vol_threshold(sh["price"]) if sh else 1.7
        if not sh or amt is None:
            return "normal", ""
        # 情绪冰点判定（跌停多 / 涨停少 / 当天曾大幅下探后拉回）
        _se = {}
        try:
            _se = sentiment()
        except Exception:
            pass
        _zt, _dt = _se.get("zt"), _se.get("dt")
        _ice = (_dt is not None and _dt >= 40) or (_zt is not None and _zt <= 20)
        _big_dip = bool(sh.get("low") and sh.get("prev") and sh["low"] <= sh["prev"] * 0.985)   # 盘中曾跌 1.5%
        if (amt >= need) and sh["chg"] >= 0.3 and (cy and cy["chg"] >= 0.5):
            if _ice or _big_dip:
                return "rebound", "情绪反扑（量 %.2f 万亿达标，但今天是从冰点/大跌里拉起来的）" % amt
            return "strong", "趋势级强势（量 %.2f 万亿 ≥ 所需 %.2f，上证 %+.2f%%）" % (amt, need, sh["chg"])
        if (amt < need * 0.8) and sh["chg"] <= -0.3:
            return "weak", "缩量下跌（量能不足所需 %.2f 万亿）" % need
        return "normal", ""
    except Exception:
        return "normal", ""


def market_surge():
    """全市场同步异动（用户 10-23：今天 13:00 一开盘所有板块一起往上拉，这种特殊要播报）"""
    try:
        codes = ["sh000001", "sz399001", "sz399006", "sh000688", "sh000852"]
        rs = realtime(codes)
        up = [(c, r) for c, r in rs.items() if r and r["chg"] >= 0.4]
        if len(up) >= 4:
            seg = " ｜ ".join("%s %+.2f%%" % (NAMES.get(c, c), r["chg"]) for c, r in up[:4])
            return seg, len(up)
        return None, 0
    except Exception:
        return None, 0


# ===== 国家队入场监测（2026-10-23 用户要求：宽基 ETF 突然放量 = 国家队在买）=====
ETF_WATCH = [("sh510300", "沪深300ETF"), ("sh510050", "上证50ETF"), ("sh510500", "中证500ETF"),
             ("sz159915", "创业板ETF"), ("sh588000", "科创50ETF")]


def etf_flow():
    """返回 [(名称, 今日成交额亿, 倍数, 涨跌%)] —— 倍数 = 今日额 / 近5日均额"""
    out = []
    try:
        raw = http_get("https://qt.gtimg.cn/q=" + ",".join(c for c, _ in ETF_WATCH), gbk=True)
        today = {}
        for line in raw.strip().split(";"):
            if '="' not in line:
                continue
            p = line.split('="')[1].strip('"').split("~")
            if len(p) > 37:
                code = ("sh" if p[2].startswith(("5", "6")) else "sz") + p[2]
                try:
                    today[code] = (float(p[37]) / 10000.0, float(p[32]) if p[32] else 0.0)
                except Exception:
                    pass
        for code, name in ETF_WATCH:
            if code not in today:
                continue
            amt, chg = today[code]
            try:
                ks = kline(code, 12)
                hist = ks[:-1][-5:]
                if len(hist) >= 5:
                    avg = sum(b[5] * (b[2] + b[3] + b[4]) / 3 / 1e8 for b in hist) / 5.0  # 量(股)×均价→元→亿
                    mult = amt / avg if avg > 0 else 0
                else:
                    mult = 0
            except Exception:
                mult = 0
            out.append((name, amt, mult, chg))
    except Exception:
        pass
    return out


def national_team():
    """两级判定（用户 10-23：突然放量就要报）：
    confirm = ≥2 只宽基 ETF 达近 5 日均额 2.5 倍 → 疑似国家队真金白银进场
    warn    = ≥2 只达 1.8 倍，且指数当日由跌转涨/大涨 → 资金明显异动（先预警）
    """
    rows = etf_flow()
    strong = [r for r in rows if r[2] >= 2.5]
    mid = [r for r in rows if r[2] >= 1.8]
    sh = None
    try:
        sh = realtime(["sh000001"]).get("sh000001")
    except Exception:
        pass
    up = bool(sh and sh.get("chg", 0) >= 0.3)
    if len(strong) >= 2:
        seg = " ｜ ".join("%s %.0f亿(%.1f倍)" % (n, a, m) for n, a, m, c in strong[:4])
        return "confirm", seg, rows
    if len(mid) >= 2 and up:
        seg = " ｜ ".join("%s %.0f亿(%.1f倍)" % (n, a, m) for n, a, m, c in mid[:4])
        return "warn", seg, rows
    return None, None, rows


# ===== 跳空缺口计数（周老师"缺口三定律"：第1个逃、第2个等、第3个加）=====
def gap_count(days=20):
    """统计【当前这一波下跌】里的向下缺口（用户 2026-10-23 校正口径）：
    - 只看最近 20 个交易日
    - 严格缺口（今高<昨低）或开盘跳空 ≥0.5%
    - **波段重置**：中途出现单日涨 ≥3%（大反弹）就清空重数
    返回 [(日期, 缺口点数, 类型)]
    """
    out = []
    try:
        ks = kline("sh000001", days + 10)
        seg = ks[-days:] if len(ks) > days else ks
        prev_low = None
        for i in range(1, len(seg)):
            prev, cur = seg[i - 1], seg[i]
            if prev_low is None:
                prev_low = prev[4]
            # 大反弹 → 波段重置
            if prev[2] and cur[2] / prev[2] - 1 >= 0.03:
                out = []
                prev_low = cur[4]
                continue
            _min_gap = prev_low * 0.003          # 只算 ≥0.3% 的缺口（用户 10-23：小的不算，数出来才对）
            if cur[3] < prev_low and (prev_low - cur[3]) >= _min_gap:
                out.append((cur[0], round(prev_low - cur[3], 1), "严格"))
            elif cur[1] < prev_low * 0.995 and (prev_low - cur[1]) >= _min_gap:
                out.append((cur[0], round(prev_low - cur[1], 1), "开盘"))
            prev_low = cur[4]
    except Exception:
        pass
    return out


def gap_rule():
    """返回 (第几个, 提示语) —— 最近一个缺口在整段里的序号"""
    gs = gap_count()
    if not gs:
        return None, None
    n = len(gs)
    tip = ("第 1 个 → **要逃**（破位缺口，不接）" if n == 1 else
           "第 2 个 → **继续等**（加速缺口，还有低点）" if n == 2 else
           "第 3 个 → **可以加**（衰竭缺口，抄底时机）" if n == 3 else
           "第 %d 个 → 已超过三个，规律失效，按情绪/资金判断" % n)
    return n, tip


# ===== 止盈 / 不参与（2026-10-23 用户要求：行情好要提醒止盈，末期要提醒别追）=====
def profit_signal():
    """返回 [(级别, 文案)] —— 止盈与"别参与"的提醒
    A. 情绪过热（涨停≥100 或 连板≥7）→ 分批止盈
    B. 放量滞涨（量增≥30% 但指数涨幅<0.2%）→ 钱在出
    C. 指数连涨≥4 天 → 逢高减
    D. 极端过热（涨停≥120 且 连板≥8）→ 别参与
    """
    out = []
    try:
        sh = realtime(["sh000001"]).get("sh000001")
        amt = market_amount()
        se = sentiment()
        zt, lb = se.get("zt"), se.get("max_lb", 0)
        # 指数连涨天数
        days_up = 0
        try:
            ks = kline("sh000001", 12)
            for i in range(len(ks) - 1, 0, -1):
                if ks[i][2] > ks[i - 1][2]:
                    days_up += 1
                else:
                    break
        except Exception:
            pass
        vol_grow = None
        try:
            ks2 = kline("sh000001", 6)
            if len(ks2) >= 2 and ks2[-2][5] > 0:
                vol_grow = ks2[-1][5] / ks2[-2][5] - 1
        except Exception:
            pass
        if zt is not None and (zt >= 100 or lb >= 7):
            out.append(("hot", "🔥 【情绪过热】涨停 %d 家 / 最高 %d 连板 → **分批止盈**：涨得最猛的先减 1/3（s2）" % (zt, lb)))
        if vol_grow is not None and sh and vol_grow >= 0.30 and sh["chg"] < 0.2:
            grow = vol_grow
            if True:
                out.append(("stall", "⚠️ 【放量滞涨】量增 %.0f%% 但指数只涨 %.2f%% → **钱在出，不是钱在进**：逢高兑现，别加仓" % (grow * 100, sh["chg"])))
        if days_up >= 4:
            out.append(("run", "📈 【连涨 %d 天】→ **逢高减一档**：连涨越久越要防回踩（s2）" % days_up))
        if zt is not None and zt >= 120 and lb >= 8:
            out.append(("avoid", "🚫 【极端过热】涨停 %d 家 / %d 连板 → **这种时候不要参与**：热闹是给接盘的人看的，等回落再说" % (zt, lb)))
    except Exception:
        pass
    return out


def sentiment():
    """情绪指标（2026-10-23 建）：涨停/跌停家数 + 最高连板 + 涨停板块集中度
    数据源：东财涨停池/跌停池（push2ex），一次请求拿全"""
    import collections
    ut = "7eea3edcaed734bea9cbfc24409ed989"
    d = datetime.datetime.now(BJ).strftime("%Y%m%d")
    out = {"zt": None, "dt": None, "max_lb": 0, "top_sector": None, "top_sector_n": 0}
    try:
        u = ("https://push2ex.eastmoney.com/getTopicZTPool?ut=%s&dpt=wz.ztzt"
             "&Pageindex=0&pagesize=200&sort=fbt%%3Aasc&date=%s&_=%d"
             % (ut, d, int(datetime.datetime.now().timestamp() * 1000)))
        j = json.loads(http_get(u))
        dd = j.get("data") or {}
        out["zt"] = dd.get("tc")
        pool = dd.get("pool") or []
        out["max_lb"] = max([x.get("lbc") or 0 for x in pool] or [0])
        cnt = collections.Counter([x.get("hybk") for x in pool if x.get("hybk")])
        if cnt:
            sec, n = cnt.most_common(1)[0]
            out["top_sector"], out["top_sector_n"] = sec, n
    except Exception:
        pass
    try:
        u = ("https://push2ex.eastmoney.com/getTopicDTPool?ut=%s&dpt=wz.ztzt"
             "&Pageindex=0&pagesize=200&sort=fund%%3Aasc&date=%s&_=%d"
             % (ut, d, int(datetime.datetime.now().timestamp() * 1000)))
        j = json.loads(http_get(u))
        out["dt"] = (j.get("data") or {}).get("tc")
    except Exception:
        pass
    return out


def breadth():
    """市场宽度（用户 2026-12-29 要求）：涨停/跌停家数 + 涨超7%/跌超7%家数"""
    out = {"zt": None, "dt": None, "up7": None, "dn7": None}
    try:
        _se = sentiment()
        out["zt"], out["dt"] = _se.get("zt"), _se.get("dt")
    except Exception:
        pass

    def _cnt(asc, th):
        n = 0
        for pn in range(1, 16):
            url = ("http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData?page=%d&num=100&sort=changepercent&asc=%d"
                   "&node=hs_a&symbol=&_s_r_a=page" % (pn, asc))
            try:
                rows = json.loads(http_get(url))
            except Exception:
                break
            if not rows:
                break
            stop = False
            for r in rows:
                try:
                    v = float(r.get("changepercent") or 0)
                except Exception:
                    continue
                if (asc == 0 and v >= th) or (asc == 1 and v <= -th):
                    n += 1
                else:
                    stop = True
                    break
            if stop:
                break
        return n

    try:
        out["up7"] = _cnt(0, 7.0)
    except Exception:
        pass
    try:
        out["dn7"] = _cnt(1, 7.0)
    except Exception:
        pass
    return out


def _ref_ok(state, limit=2):
    """参考类信号（银行/券商/创业板/宁德/中证1000）当日降噪：每天最多 limit 条（用户 2026-10-21 定）"""
    n = state.get("ref_cnt", 0)
    if n >= limit:
        return False
    state["ref_cnt"] = n + 1
    return True


def save_archive(kind, content):
    """复盘存档（用户 2026-10-21 要求）。
    方案：①本地写 复盘归档/日期_类型.md ②在 Actions 里把正文打进日志（带标记，日志保留 90 天可回捞）。
    注：直接写 repo 需要 workflow 写权限，当前 PAT 无该权限，故用此方案。"""
    day = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
    fn = "%s_%s.md" % (day, kind)
    try:
        d = os.path.join(os.path.dirname(os.path.dirname(STATE_FILE)), "复盘归档")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, fn), "w", encoding="utf-8") as f:
            f.write("# %s %s\n\n%s\n" % (day, kind, content))
        print("ARCHIVE LOCAL OK:", fn)
    except Exception as e:
        print("ARCHIVE LOCAL FAIL:", str(e)[:60])
    print("===ARCHIVE-BODY-BEGIN %s===" % fn)
    print(content)
    print("===ARCHIVE-BODY-END %s===" % fn)


# 主线关键词（带权重：越能说明"这波在炒什么"的权重越高）
THEME_KW = [("算力", 10), ("昇腾", 10), ("智算", 10), ("IDC", 9), ("数据中心", 9),
            ("华为", 9), ("国产替代", 9), ("自主可控", 9), ("CPO", 8), ("光模块", 8),
            ("HBM", 8), ("PCB", 7), ("存储", 7), ("先进封装", 7), ("AI应用", 6),
            ("机器人", 6), ("固态电池", 6), ("创新药", 6), ("量子", 6), ("低空", 5),
            ("军工", 5), ("稀土", 5), ("数据要素", 5), ("证券", 4), ("银行", 4),
            ("消费", 3), ("电力", 3), ("煤炭", 3), ("光伏", 3), ("储能", 3)]


def stock_themes(code):
    """查个股的概念标签（东财 f129），只挑命中主线关键词的

    2026-11-18 用户要求："告诉我大盘现在带领它的是什么——是华为系、达链，还是国产替代逻辑"
    → 板块名只说"通信服务"，f129 才能说出"算力租赁/华为概念/数据中心"。
    """
    secid = ("1." if code[:1] in ("6", "5") else "0.") + code
    tags = []
    for _i in range(3):                      # 东财偶发断连，重试
        try:
            d = json.loads(http_get("https://push2.eastmoney.com/api/qt/stock/get?secid=%s&fields=f129" % secid))
            tags = ((d.get("data") or {}).get("f129") or "").split(",")
            if tags and tags[0]:
                break
        except Exception:
            pass
        import time as _t
        _t.sleep(1.2)
    scored = []
    for t in tags:
        if not t:
            continue
        for k, w in THEME_KW:
            if k in t:
                scored.append((w, t))
                break
    scored.sort(key=lambda x: -x[0])          # 权重高的在前（算力 > 华为 > 光伏）
    out, seen = [], set()
    for _, t in scored:
        if t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= 3:
            break
    return out


# ===== 主线归组（回答"这波是什么在带"）=====
# 板块名 -> 大类。用户 2026-11-18："券商和金融科技一起拉，你得知道它们是同一条线"
SECTOR_GROUP = [
    ("金融", ["证券", "券商", "银行", "保险", "多元金融", "金融科技", "互联网金融"]),
    ("AI算力", ["通信", "光模块", "CPO", "算力", "数据中心", "IDC", "PCB", "服务器", "印制电路"]),
    ("半导体", ["半导体", "芯片", "集成电路", "存储", "封测", "电子元件", "光学光电子", "消费电子"]),
    ("新能源", ["光伏", "储能", "电池", "锂", "风电", "新能源", "电力设备", "电网"]),
    ("医药", ["创新药", "医药", "医疗", "中药", "生物制品", "CXO", "化学制药"]),
    ("军工", ["军工", "航空", "航天", "船舶", "国防"]),
    ("资源", ["稀土", "有色", "煤炭", "石油", "贵金属", "化学", "钢铁", "小金属"]),
    ("消费", ["白酒", "食品", "家电", "旅游", "酒店", "商业百货", "纺织", "农牧", "饮料"]),
    ("地产基建", ["房地产", "建筑", "水泥", "建材", "工程", "装修"]),
    ("AI应用", ["传媒", "游戏", "影视", "文化", "互联网服务", "软件", "计算机"]),
]


def sector_group(name):
    for g, kws in SECTOR_GROUP:
        if any(k in name for k in kws):
            return g
    return "其他"


def _num(v, d=0.0):
    """东财接口偶发把数值字段返回成字符串（停牌股的 f3='-'），
    直接参与 >= / max() 比较会炸：
        TypeError: '>=' not supported between instances of 'str' and 'int'
    2026-12-07 的 14:00 / 14:50 / 16:30 三班全红就是这一行爆的。
    所有"从接口拿数字直接比较"的地方一律先过这里。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def sector_raw(min_pct=2.0, top=8):
    """取异动板块的结构化数据：[(板块名, 涨幅, 龙头名, 龙头代码, 龙头涨幅, 龙头成交额亿, 标签)]"""
    rows = []
    try:
        u = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=200&po=1&np=1&fltt=2&invt=2"
             "&fid=f3&fs=m:90+t:2&fields=f3,f12,f14")
        d = json.loads(http_get(u))
        items = (d.get("data") or {}).get("diff") or []
    except Exception:
        return rows
    cand = [x for x in items if _num(x.get("f3")) >= min_pct][:top]
    for x in cand:
        bk, nm, pct = x.get("f12"), x.get("f14"), _num(x.get("f3"))
        if not bk:
            continue
        mem = []
        for _ in range(2):
            try:
                d2 = json.loads(http_get("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=10&po=1&np=1"
                                         "&fltt=2&invt=2&fid=f3&fs=b:%s&fields=f2,f3,f12,f14,f6" % bk))
                mem = (d2.get("data") or {}).get("diff") or []
                if mem:
                    break
            except Exception:
                pass
        if not mem:
            continue
        c5 = [m for m in mem if _num(m.get("f3")) >= 5]
        lead = max(c5, key=lambda m: _num(m.get("f6"))) if c5 else mem[0]
        rows.append((nm, pct, lead.get("f14"), str(lead.get("f12") or ""),
                     _num(lead.get("f3")), _num(lead.get("f6")) / 1e8, stock_themes(str(lead.get("f12") or ""))))
    return rows


def mainline_block(min_pct=2.0):
    """把异动板块按"大类"归到一起，输出当天主线

    用户 2026-11-18："假如盘中券商、金融科技突然拉升，你得总结出它们的共通性"
    → 同一大类里 ≥2 个板块同时异动 = 一条主线在动，不是孤立异动。
    """
    rows = sector_raw(min_pct)
    if not rows:
        return []
    groups = {}
    for nm, pct, ln, lc, lp, la, tags in rows:
        groups.setdefault(sector_group(nm), []).append((nm, pct, ln, lp, la, tags))
    # 主线按"组内板块数"+"平均涨幅"排序
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), -sum(x[1] for x in kv[1]) / len(kv[1])))
    out = ["", "### 今日主线（按板块归组）", ""]
    for g, members in ranked:
        if g == "其他" and len(members) < 2:
            continue
        avg = sum(m[1] for m in members) / len(members)
        heads = "、".join("%s %+.1f%%" % (m[0], m[1]) for m in members[:4])
        lead = max(members, key=lambda m: m[4])           # 组内涨幅最高的龙头
        tag_cnt = {}
        for m in members:
            for t in m[5]:
                tag_cnt[t] = tag_cnt.get(t, 0) + 1
        common = [t for t, c in sorted(tag_cnt.items(), key=lambda kv: -kv[1]) if c >= 2][:2]
        flag = "🔥" if len(members) >= 2 else "·"
        line = "%s **%s**（%d 个板块｜均 %+.1f%%）\n   %s\n   领涨：%s %+.1f%%" % (
            flag, g, len(members), avg, heads, lead[2], lead[3])
        if common:
            line += "\n   **共性标签：%s**（多条线都指向它）" % " / ".join(common)
        out.append("- " + line)
    if len(out) <= 3:
        return []
    return out + ["- > 🔥 = 同组 ≥2 个板块同时异动，才算一条主线；单个板块涨只算异动"]


def sector_alert(min_pct=2.5, top=3):
    """板块异动 + 龙头（2026-11-18 用户要求）

    用户原话："以后看到板块的异动，你再告诉我，同时告诉我板块里面哪个是龙头。"
    → 不只报策略池那几只，而是**全市场行业板块**里异动的那几个，并指出谁在带队。

    龙头判定（不能只看涨幅第一，小盘妖股经常蹦到第一）：
      在"涨幅 ≥5%"的候选里，**取成交额最大的** = 资金真正认可的那只。
    """
    out = []
    try:
        u = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=200&po=1&np=1&fltt=2&invt=2"
             "&fid=f3&fs=m:90+t:2&fields=f2,f3,f12,f14")
        d = json.loads(http_get(u))
        items = (d.get("data") or {}).get("diff") or []
        if not items:
            return out
        ups = [x for x in items if _num(x.get("f3")) >= min_pct][:top]
        dns = [x for x in items if _num(x.get("f3")) <= -min_pct]
        dns = dns[-top:] if len(dns) > top else dns
        for x, arrow in ([(i, "🔺") for i in ups] + [(i, "🔻") for i in dns]):
            bk, nm, pct = x.get("f12"), x.get("f14"), _num(x.get("f3"))
            if not bk:
                continue
            try:
                u2 = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=10&po=1&np=1&fltt=2&invt=2"
                      "&fid=f3&fs=b:%s&fields=f2,f3,f12,f14,f6" % bk)
                d2 = json.loads(http_get(u2))
                mem = (d2.get("data") or {}).get("diff") or []
            except Exception:
                mem = []
            if not mem:
                continue
            # 龙头：涨幅≥5% 里成交额最大的
            cand = [m for m in mem if _num(m.get("f3")) >= 5]
            lead = max(cand, key=lambda m: _num(m.get("f6"))) if cand else mem[0]
            followers = [m for m in mem[:3] if m.get("f12") != lead.get("f12")][:2]
            line = "%s **%s %+.2f%%** ｜龙头 **%s %s %+.2f%%**（成交 %.1f 亿）" % (
                arrow, nm, pct, lead.get("f14"), lead.get("f12"),
                _num(lead.get("f3")), _num(lead.get("f6")) / 1e8)
            _th = stock_themes(str(lead.get("f12") or ""))
            if _th:
                line += "\n   逻辑：**%s**" % " / ".join(_th)
            if followers:
                line += "\n   跟风：" + "｜".join("%s %+.1f%%" % (f.get("f14"), _num(f.get("f3"))) for f in followers)
            out.append(line)
    except Exception:
        pass
    return out


def sector_block(min_pct=2.5):
    rows = sector_alert(min_pct)
    if not rows:
        return []
    return ["", "### 板块异动（%+.1f%% 以上）" % min_pct, ""] + ["- " + r for r in rows] + \
           ["- > 龙头＝涨幅≥5% 里成交额最大的那只（不是涨幅第一）"]

def _all_sector_pcts():
    try:
        u = ("https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=200&po=1&np=1&fltt=2&invt=2"
             "&fid=f3&fs=m:90+t:2&fields=f3,f14")
        d = json.loads(http_get(u))
        items = (d.get("data") or {}).get("diff") or []
        return {str(x.get("f14")): _num(x.get("f3")) for x in items if x.get("f14")}
    except Exception:
        return {}


def sector_simple_block(top=5, min_pct=2.0):
    """今日领涨板块：板块 + 龙头 + 连涨天数（2027-01-02 用户要求标涨了几天）"""
    rows = sector_raw(min_pct, top)
    if not rows:
        return []
    today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
    try:
        st = load_state()
        hist = st.setdefault("sector_hist", {})
        pcts = _all_sector_pcts()
        if pcts:
            hist[today] = pcts
            for d in sorted(hist.keys())[:-30]:
                hist.pop(d, None)
            save_state(st)
    except Exception:
        hist = {}
    out = ["", "### 今日领涨板块（板块 + 龙头 + 连涨天数）", ""]
    for nm, pct, lead, lc, lp, la, tags in rows[:top]:
        streak = None
        try:
            dates = sorted([d for d in (hist or {}).keys() if d <= today], reverse=True)
            n = 0
            for d in dates:
                v = (hist.get(d) or {}).get(nm)
                if v is None or v <= 0:
                    break
                n += 1
            streak = n
        except Exception:
            streak = None
        tag = (" ｜ 连涨 **%d** 天" % streak) if streak and streak >= 1 else ""
        out.append("- **%s %+.2f%%** ｜ 龙头 **%s** %+.2f%%%s" % (nm, pct, lead, lp, tag))
    return out


def beiliang_block():
    """倍量选股（2026-11-26 用户：每天扫一次，结果放进总结）

    数据来自 beiliang_view.md，由 beiliang workflow 每天 15:35 生成并提交。
    """
    p = os.path.join(BASE, "beiliang_view.md")
    if not os.path.exists(p):
        return ""
    try:
        t = open(p, encoding="utf-8").read().strip()
    except Exception:
        return ""
    return ("\n\n---\n\n" + t) if t else ""


def ref_block():
    """参考观点·不入体系（九哥谈股论金，2026-11-25 用户定：只收观点）"""
    p = os.path.join(BASE, "ref_view.md")
    if not os.path.exists(p):
        return ""
    try:
        t = open(p, encoding="utf-8").read().strip()
    except Exception:
        return ""
    return ("\n\n---\n\n" + t) if t else ""


def system_block():
    """体系篇·各家观点（2026-11-25 用户要求：按汇总的其他人观点推荐）

    数据来自仓库根目录 system_view.md，由我每天学完更新。
    """
    p = os.path.join(BASE, "system_view.md")
    if not os.path.exists(p):
        return ""
    try:
        t = open(p, encoding="utf-8").read().strip()
    except Exception:
        return ""
    return ("\n\n---\n\n" + t) if t else ""


def daban_block():
    """打板篇·当日要点（2026-11-25 用户要求：学完及时补进每日推送）

    数据来自仓库根目录 daban_view.md，由我每天学完九哥后更新。
    只在对策/复盘类推送里出现，分钟级告警不带。
    """
    p = os.path.join(BASE, "daban_view.md")
    if not os.path.exists(p):
        return ""
    try:
        t = open(p, encoding="utf-8").read().strip()
    except Exception:
        return ""
    if not t:
        return ""
    return "\n\n---\n\n" + t


def pending_block():
    """条件跟踪块（2026-11-12 用户要求改版）

    用户原话：「我没办法当场告诉你是否执行，有时有自己的考量没执行；
    你既给出建议，我执不执行又不影响你的判断。」

    → 所以这里**不是待办清单，是状态跟踪**：
      · 每条带一个价格条件（cond）。按现价自动判断还成不成立
      · 成立 → 报今天的实际状态，附一次建议（不催）
      · 不成立 → 自动显示"已解除"并消失，**不需要用户回复任何东西**
      · 用户主动说"XX 已处理"时，才把 done 改 true 手动移除
    """
    p = os.path.join(BASE, "pending.json")
    if not os.path.exists(p):
        return ""
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return ""
    items = [x for x in (d.get("items") or []) if not x.get("done")]
    if not items:
        return ""
    try:
        rt = realtime([x["code"] for x in items if x.get("code")])
    except Exception:
        rt = {}
    today = datetime.datetime.now(BJ).date()
    rows, cleared = [], []
    for x in items:
        cur = (rt.get(x.get("code")) or {}).get("price") if x.get("code") else None
        cond = x.get("cond")
        alive = True
        if cond and cur is not None:
            alive = (cur < cond["price"]) if cond.get("op") == "lt" else (cur > cond["price"])
        if not alive:
            cleared.append("- ✅ **%s** 条件已解除（现价 %.3f，不再处于 %s %.3f 区间）"
                           % (x.get("name", ""), cur, "低于" if cond.get("op") == "lt" else "高于",
                              cond["price"]))
            continue
        try:
            d0 = datetime.date.fromisoformat(str(x.get("since") or "")[:10])
            days = (today - d0).days + 1
        except Exception:
            days = 1
        pos = "" if cur is None else "现价 **%.3f**｜" % cur
        rows.append("**%s** ｜%s第 %d 天" % (x.get("name", ""), pos, days))
        rows.append("  · 状态：%s" % x.get("text", ""))
        rows.append("")
    if not rows and not cleared:
        return ""
    out = ["", "---", "", "## 📌 状态跟踪"]
    out += rows
    out += cleared
    return "\n".join(out)


def push(title, content):
    if not TOKEN:
        print("[WARN] 未配置 PUSHPLUS_TOKEN，跳过推送")
        return
    st = load_state()
    st["count"] = st.get("count", 0) + 1
    # 2026-10-21 用户反馈：删除"上一条可能未送达"提示（会造成"以为没推"的误判）。
    # 次数与时间仍记入 push_log，需要核对时查日志即可。
    st["last_push_ts"] = datetime.datetime.now(BJ).isoformat()
    log = st.get("push_log") or []
    st["push_log"] = (log + [{"ts": datetime.datetime.now(BJ).isoformat(timespec="seconds"),
                              "time": datetime.datetime.now(BJ).strftime("%H:%M"),
                              "title": title, "brief": content.split("\n")[0][:80]}])[-5:]
    save_state(st)
    # 状态跟踪只在收盘复盘里出现（2026-11-18 用户：每天看好几次，烦）
    # 分钟级告警、盘中对策一律不带；告警本身已经说明问题了
    if "复盘" in title:
        content += pending_block()
    content += "\n\n---\n\n📊 本月第 %d 次推送 ｜ PushPlus 免费额度充足" % st["count"]
    body = json.dumps({"token": TOKEN, "title": title, "content": content,
                       "template": "markdown"}).encode("utf-8")
    req = urllib.request.Request("https://www.pushplus.plus/send", data=body,
                                 headers={"Content-Type": "application/json"})
    code, msg = None, ""
    try:
        r = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
        code, msg = r.get("code"), r.get("msg")
        print("PUSH:", code, msg, "| data=", str(r.get("data"))[:120])
    except Exception as e:
        print("PUSH ERR:", str(e)[:80])
    # 邮件通道已按要求下线：日常只推微信（邮箱仅用于发《焚绝》）


# ===== 状态持久化（2026-11-12 修「重复播报」）=====
# 根因：原来靠 actions/cache 传 state，两次运行间隔 5 分钟时前一次的 cache 还没落盘，
# 后一次恢复的是旧 state → 同一个破位被反复播报。
# 改为把 state 存进仓库文件（用 Actions 自带的 GITHUB_TOKEN 读写），强一致、无竞态。
_STATE_REMOTE = "state/last_alerts.json"


def _gh_call(method, data=None, path=None):
    """读写仓库里的 state 文件；没 token（本地跑）返回 None，由调用方回退本地文件"""
    tok = os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not tok or not repo:
        return None
    url = "https://api.github.com/repos/%s/contents/%s" % (repo, path or _STATE_REMOTE)
    hdr = {"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json",
           "User-Agent": "stock-monitor", "X-GitHub-Api-Version": "2022-11-28"}
    try:
        if method == "GET":
            r = urllib.request.Request(url, headers=hdr)
            d = json.loads(urllib.request.urlopen(r, timeout=15).read().decode())
            return json.loads(base64.b64decode(d["content"]).decode("utf-8")), d.get("sha")
        else:
            cur = None
            try:
                r = urllib.request.Request(url, headers=hdr)
                cur = json.loads(urllib.request.urlopen(r, timeout=15).read().decode()).get("sha")
            except Exception:
                cur = None
            payload = {"message": "state: auto", "content": base64.b64encode(data).decode()}
            if cur:
                payload["sha"] = cur
            r = urllib.request.Request(url, method="PUT", headers=hdr,
                                       data=json.dumps(payload).encode())
            urllib.request.urlopen(r, timeout=15).read()
            return True, None
    except Exception:
        return None


def load_state():
    today = datetime.datetime.now(BJ).date().isoformat()
    month = today[:7]
    s = None
    _r = _gh_call("GET")
    if _r and isinstance(_r[0], dict):
        s = _r[0]
    if s is None:
        try:
            s = json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            s = {}
    if s.get("date") != today:
        s["fired"] = []
        s["ref_cnt"] = 0        # 参考类信号当日计数（降噪用）
    if s.get("month") != month:
        s["count"] = 0
    s["date"] = today
    s["month"] = month
    s.setdefault("count", 0)
    s.setdefault("fired", [])
    return s


_STATE_SHA = [None]


def save_state(s):
    # 先写本地（保底），再尝试写远端（云端生效的那份）
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        json.dump(s, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    try:
        _gh_call("PUT", json.dumps(s, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass


# ---------------- 报告生成 ----------------
def amp5(code):
    """最近 5 个完整交易日的平均日振幅（超哥高抛低吸口径：每日 (高-低)/昨收，取前5日均值）
    不含今天（盘中未完成）；用于和 6.6 高抛低吸卡对应。"""
    try:
        ks = kline(code, 14)
        today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
        vals = []
        for i in range(1, len(ks)):
            if ks[i][0] < today:
                pc = ks[i - 1][2]
                if pc > 0:
                    vals.append((ks[i][3] - ks[i][4]) / pc * 100)
        if len(vals) < 5:
            return None
        return sum(vals[-5:]) / 5.0
    except Exception:
        return None


def vol_price_tag(code, r):
    """放量上涨 / 缩量下跌 标记（今日涨跌方向 + 量较昨日同期）"""
    try:
        vy = vs_yesterday(code, r)
        chg = r.get("chg") or 0
        if vy is None:
            return ""
        if chg > 0 and vy > 0:
            return "**放量上涨**"
        if chg < 0 and vy < 0:
            return "**缩量下跌**"
    except Exception:
        pass
    return ""


def _pool_count(kind, date8):
    if kind == "zt":
        u = ("https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
             "&dpt=wz.ztzt&Pageindex=0&pagesize=1&sort=fbt%3Aasc&date=" + date8)
    else:
        u = ("https://push2ex.eastmoney.com/getTopicDTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
             "&dpt=wz.ztzt&Pageindex=0&pagesize=1&sort=fund%3Aasc&date=" + date8)
    d = json.loads(http_get(u))
    return (d.get("data") or {}).get("tc")


def limit_stats_line(state=None):
    """涨停/跌停家数 + 与上一交易日对比（10:30 / 14:00 / 14:50 头部）"""
    try:
        st = state if state is not None else load_state()
        bd = breadth()
        zt, dt = bd.get("zt"), bd.get("dt")
        today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
        prev = None
        try:
            ks = kline("sh000001", 12)
            prevs = [b[0] for b in ks if b[0] < today]
            prev = prevs[-1] if prevs else None
        except Exception:
            pass
        hist = st.setdefault("limit_hist", {})
        if prev and prev not in hist:
            d8 = prev.replace("-", "")
            try:
                hist[prev] = {"zt": _pool_count("zt", d8), "dt": _pool_count("dt", d8)}
            except Exception:
                hist[prev] = {}
        cur = {"zt": zt, "dt": dt}
        if today:
            hist[today] = cur
        p = hist.get(prev) or {}
        def _seg(lbl, v, pv):
            if v is None:
                return "%s **—**" % lbl
            s = "%s **%s** 家" % (lbl, v)
            if pv is not None:
                try:
                    d = int(v) - int(pv)
                    s += "（上日 %s，**%+d**）" % (pv, d)
                except Exception:
                    s += "（上日 %s）" % pv
            return s
        return "**📊 涨跌停**：" + _seg("涨停", zt, p.get("zt")) + " ｜ " + _seg("跌停", dt, p.get("dt"))
    except Exception:
        return ""


def _indices_state_block():
    """主流指数：近3日创新高/新低状态（超哥：连续3日不创新高/不创新低 → 单边转震荡）"""
    idx = [("上证", "sh000001"), ("深成", "sz399001"), ("创业板", "sz399006"), ("科创50", "sh000688")]
    try:
        rs = realtime([c for _, c in idx])
    except Exception:
        rs = {}
    today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
    rows = []
    for nm, code in idx:
        r = rs.get(code) or {}
        try:
            ks = kline(code, 75)
        except Exception:
            continue
        bars = [list(b) for b in ks]
        if r:
            if bars and bars[-1][0] == today:
                bars[-1][2] = r.get("price", bars[-1][2])
                bars[-1][3] = max(bars[-1][3], r.get("high", 0))
                bars[-1][4] = min(bars[-1][4], r.get("low", bars[-1][4]))
            elif bars:
                bars.append([today, r.get("open") or r.get("price"), r.get("price"), r.get("high"), r.get("low"), 0])
        if len(bars) < 10:
            continue
        take = min(len(bars) - 3, 60)
        base = bars[-3 - take:-3]
        hi = max(b[3] for b in base)
        lo = min(b[4] for b in base)
        last3 = bars[-3:]
        newhi = any(b[3] > hi for b in last3)
        newlo = any(b[4] < lo for b in last3)
        px = r.get("price") or bars[-1][2]
        chg = r.get("chg") or 0
        if not newhi and not newlo:
            st = "连续3日不创新高/不创新低（震荡）"
        elif not newhi:
            st = "连续3日不创新高"
        elif not newlo:
            st = "连续3日不创新低"
        elif newhi and newlo:
            st = "近3日既创新高又创新低（宽幅震荡）"
        elif newhi:
            st = "近3日仍创新高（单边上行）"
        else:
            st = "近3日仍创新低（单边下行）"
        rows.append("- %s **%.2f（%+.2f%%）**｜近60日高 %.1f（%+.1f%%）/ 低 %.1f（%+.1f%%）｜**%s**" % (
            nm, px, chg, hi, (px / hi - 1) * 100, lo, (px / lo - 1) * 100, st))
    if not rows:
        return []
    return ["**📈 主流指数新高/新低（近3日）**"] + rows + [
        "  > 连续3日不创新高/不创新低 → 单边结束、转震荡；仍在创新高（低）→ 单边延续（超哥）", ""]


def _index_panic_alert(state):
    """上证跌超3% 或 深证跌超5% → 播报（并标出是否放量>10%），每天一次"""
    out = []
    today = datetime.datetime.now(BJ).strftime("%Y-%m-%d")
    key = "idxpanic|" + today
    if key in state.get("fired", []):
        return out
    try:
        rs = realtime(["sh000001", "sz399001"])
        sh, sz = rs.get("sh000001") or {}, rs.get("sz399001") or {}
        c1 = float(sh.get("chg") or 0)
        c2 = float(sz.get("chg") or 0)
        if c1 <= -3.0 and c2 <= -5.0:
            v1 = vs_yesterday("sh000001", sh)
            v2 = vs_yesterday("sz399001", sz)
            vt = []
            if v1 is not None:
                vt.append("上证较昨同期 %+.1f%%" % v1)
            if v2 is not None:
                vt.append("深成较昨同期 %+.1f%%" % v2)
            msg = "🚨 **恐慌下跌播报（左侧抄底条件）**\n上证 **%+.2f%%**，深成 **%+.2f%%**（触发：上证跌超3%% 且 深证跌超5%%）" % (c1, c2)
            if vt:
                msg += "\n量能：" + " ｜ ".join(vt)
            if (v1 is not None and v1 >= 10) or (v2 is not None and v2 >= 10):
                msg += "\n> ⚠️ **已恐慌 + 放量超过 10%**"
            state["fired"].append(key)
            out.append((msg, key, "panic_idx"))
    except Exception:
        pass
    return out


def line_of(item, rt):
    code, name = item["code"], item["name"]
    r = rt.get(code)
    if not r:
        return "%s %s 行情获取失败" % (code, name)
    cost, sh = item.get("cost"), item.get("shares")
    parts = ["**%s %s** %.3f (%+.2f%%)" % (name, code, r["price"], r["chg"])]
    _amp = amp5(code)
    if _amp is not None:
        parts.append("5日振幅 %.1f%%" % _amp)
    _vt = vol_price_tag(code, r)
    if _vt:
        parts.append(_vt)
    if cost:
        pnl = (r["price"] / cost - 1) * 100
        parts.append("成本%.3f 浮盈亏%+.1f%%" % (cost, pnl))
    return " ｜ ".join(parts)


def overnight_line():
    """隔夜外围：美股三大+黄金+原油（腾讯行情） + 隔夜要闻精选（新浪7x24）"""
    parts = []
    try:
        raw = http_get("https://qt.gtimg.cn/q=usDJI,usIXIC,usINX,hf_GC,hf_CL,hf_XAU", gbk=True)
        names = {"usDJI": "道指", "usIXIC": "纳指", "usINX": "标普", "hf_GC": "纽约金",
                 "hf_CL": "原油", "hf_XAU": "伦敦金"}
        for line in raw.strip().split(";"):
            if "=" not in line:
                continue
            k = line.split("=")[0].replace("v_", "").strip()
            v = line.split('="', 1)[1].rstrip('"') if '="' in line else ""
            if not v:
                continue
            if k.startswith("hf_"):
                p = v.split(",")
                if len(p) > 2:
                    parts.append("%s %s（%s%%）" % (names.get(k, k), p[0], p[1]))
            else:
                p2 = v.split("~")
                if len(p2) > 32:
                    parts.append("%s %s（%s%%）" % (names.get(k, k), p2[3], p2[32]))
    except Exception:
        pass
    lines = []
    if parts:
        lines.append("**隔夜外围**：" + " ｜ ".join(parts))
    try:
        j = json.loads(http_get("https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=30&zhibo_id=152&tag_id=0&dire=f&dpc=1"))
        items = j.get("result", {}).get("data", {}).get("feed", {}).get("list", [])
        keys = ("美联储", "欧洲央行", "中国央行", "降息", "加息", "CPI", "PPI", "非农", "关税",
                "美股", "纳斯达克", "标普", "道琼斯", "英伟达", "台积电", "特斯拉", "A股", "沪深",
                "人民币", "证监会", "国常会")
        picked = []
        for it in items:
            txt = (it.get("rich_text") or it.get("text") or "").replace("\n", " ").strip()
            if any(w in txt for w in keys) and len(txt) > 10:
                t = (it.get("create_time") or "")[5:16]
                picked.append("%s %s" % (t, txt[:78]))
            if len(picked) >= 5:
                break
        if picked:
            lines.append("**隔夜要闻**：")
            lines += ["  · " + x for x in picked]
    except Exception:
        pass
    return "\n".join(lines)


def build_morning():
    """早盘盯防（9:25）：以昨收为基准，列出今天要盯的价位（近的、已触发的排前面）"""
    rt = realtime([i["code"] for i in POOL])
    today = datetime.datetime.now(BJ).date().isoformat()
    lines = ["## 今日盯防（开盘前）%s" % today, ""]
    # 2026-11-30 夜 用户定：早间 9:25 只推「操作 + 他们的观点」，且观点必须是【最新】的
    # 做法：读 system_view.md，但校验日期——不是今天/昨天的，一律不展示（宁可不发，也不发旧的）
    _sv = os.path.join(BASE, "system_view.md")
    if os.path.exists(_sv):
        try:
            _t = open(_sv, encoding="utf-8").read().strip()
            import re as _re
            _m = _re.search(r"(\d{4}-\d{2}-\d{2})", _t)
            _ok = False
            if _m:
                _d = _m.group(1)
                _today = datetime.datetime.now(BJ).date()
                _yest = (_today - datetime.timedelta(days=1)).isoformat()
                _ok = _d in (_today.isoformat(), _yest)
            if _ok:
                _t = _t.replace("## 📊 体系篇 · 各家观点", "## 📊 昨日观点（策略池）")
                lines.append(_t)
                lines.append("")
            else:
                lines.append("> 观点数据不是最新的，本次不展示（宁可不发，不发旧的）")
                lines.append("")
        except Exception:
            pass
    # 2026-11-30 用户：隔夜外围不是最新的 → 已删除
    _blocks = []
    for item in POOL:
        code, name = item["code"], item["name"]
        r = rt.get(code)
        if not r:
            continue
        _t = datetime.datetime.now(BJ).hour * 100 + datetime.datetime.now(BJ).minute
        base = r["price"] if _t < 915 else r["prev"]
        watches, _near = [], 99.0
        for lv, p, dist in _today_levels(code, base, item):
            _near = min(_near, abs(dist))
            arrow = "跌破" if lv["type"] == "down" else "上破"
            watches.append("▫️ %.3f %s（%s，%+.1f%%，【%s】）" % (
                p, lv["desc"], arrow, dist, lv.get("ref", "")))
        if watches:
            blk = "- **%s** 昨收 %.3f ｜ 现 %+.2f%%\n" % (name, base, r["chg"]) + \
                  "\n".join("  · " + w for w in watches)
            _blocks.append((_near, blk))
    _blocks.sort(key=lambda x: x[0])
    if _blocks:
        lines += [b for _, b in _blocks]
    else:
        lines.append("- 今日无临近价位，静观即可")
    lines.append("")
    lines.append("")
    lines.append("> 开盘后触发买卖信号会自动推送；本清单每交易日 9:25 送达")
    return "\n".join(lines)


def ma5_first_break(code):
    """首次失守 5 日线 ≠ 走坏（小寒 2026-11-11 盘前："今天第一次收盘没站上 5 日线，
    最少还要再观察一天；横盘期最大的风险是把筹码丢掉"）
    返回提示文本；连续两日跌破才是真走坏。
    """
    ks = kline(code, 12)
    if len(ks) < 7:
        return ""
    closes = [b[2] for b in ks]

    def ma5(i):
        return sum(closes[i - 4:i + 1]) / 5.0

    today_below = closes[-1] < ma5(len(closes) - 1)
    prev_below = closes[-2] < ma5(len(closes) - 2)
    if today_below and not prev_below:
        return ("⚠️ 首次收盘失守 5 日线——小寒：**最少再观察一天**，"
                "横盘期别急着丢筹码（连续两日站不上才是真走坏）")
    if today_below and prev_below:
        return "🚨 **连续 2 日收盘站不上 5 日线**——按纪律该走（小寒/教主同口径）"
    return ""


def breakout_quality(code):
    """b49 缩量突破不算有效突破（饕餮 2026-11-10）
    首次收盘站上 20/60 日线时，比当日量 vs 前 5 日均量：
      量 < 90% 均量 → ⚠️ 缩量突破，不可信
      量 >= 90%   → ✅ 放量突破
    """
    ks = kline(code, 70)
    if len(ks) < 25:
        return []
    closes = [b[2] for b in ks]
    vols = [b[5] for b in ks]
    last_c, last_v = closes[-1], vols[-1]
    v5 = sum(vols[-6:-1]) / 5.0 if len(vols) >= 6 else last_v
    if not v5:
        return []
    out = []
    for n, label in ((20, "20日线"), (60, "60日线")):
        if len(closes) < n + 1:
            continue
        ma = sum(closes[-n:]) / float(n)
        prev_ma = sum(closes[-n - 1:-1]) / float(n)
        if last_c > ma and closes[-2] <= prev_ma:
            _pct = last_v / v5 * 100
            if last_v < v5 * 0.9:
                out.append("⚠️ **缩量站上%s**（量仅5日均量 %.0f%%）——按饕餮标准**不算有效突破**" % (label, _pct))
            else:
                out.append("✅ 放量站上%s（量 5日均量 %.0f%%）" % (label, _pct))
    return out


def moneyflow(code, days=5):
    """主力资金净额（东财 push2his，单位亿元）—— 2026-11-10 加
    回答"有没有主力建仓/出货"，比只用 K 线量能猜更硬。
    返回 [(date, 主力净额, 超大单净额), ...]
    注意：必须用 push2his，push2 只回当天一行。
    """
    u = ("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
         "?lmt=0&klt=101&secid=%s&fields1=f1,f2,f3,f7"
         "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
         % (("1." if code.startswith("sh") else "0.") + code[2:]))
    d = None
    for _try in range(3):
        try:
            d = json.loads(http_get(u))
            break
        except Exception:
            if _try == 2:
                raise
            time.sleep(1.0)
    rows = []
    for line in ((d.get("data") or {}).get("klines") or [])[-days:]:
        p = line.split(",")
        if len(p) >= 6:
            try:
                rows.append((p[0], float(p[1]) / 1e8, float(p[5]) / 1e8))
            except Exception:
                continue
    return rows


def _watershed_anchor():
    """动态找『关键节点』：近 60 个交易日里，取时间更近的那个高低点"""
    try:
        ks = kline("sh000001", 80)
        seg = ks[-60:]
        if len(seg) < 10:
            return None
        hi = max(seg, key=lambda b: b[3])
        lo = min(seg, key=lambda b: b[4])
        if hi[0] >= lo[0]:
            return hi[0], "阶段高点", hi[3]
        return lo[0], "阶段低点", lo[4]
    except Exception:
        return None


def watershed_check():
    """b43 分水岭法（动态节点版，2026-12-29 按用户意见改）
    节点 = 最近 60 交易日里时间更近的那个阶段高/低点（不再写死 2026-10-23）
      涨 >= +5%  → 趋势段（创新高的上涨才是利润）
      -3% ~ +5%  → 横盘（等启动）
      跌 <= -3%  → 走弱（连"减亏反弹"都算不上）
    返回 (lines, title)
    """
    a = _watershed_anchor()
    out = []
    if not a:
        return out, ""
    anchor_date, anchor_kind, anchor_px = a
    title = "分水岭（自 %s %s %.0f 起）：涨幅的基数在哪" % (anchor_date[5:], anchor_kind, anchor_px)
    for it in POOL:
        if it.get("skip_pos"):
            continue
        try:
            ks = kline(it["code"], 80)
        except Exception:
            continue
        if len(ks) < 6:
            continue
        idx = None
        for k, b in enumerate(ks):
            if b[0] >= anchor_date:
                idx = k
                break
        if idx is None or idx >= len(ks):
            continue
        base = ks[idx][2]
        last = ks[-1][2]
        if not base:
            continue
        chg = (last / base - 1) * 100
        hi = max(b[3] for b in ks[idx:])
        up_from_base = (hi / base - 1) * 100
        if chg >= 5:
            tag = "🟢趋势段"
        elif chg >= -3:
            tag = "🟡横盘待启动"
        else:
            tag = "🔴走弱"
        out.append("  %s **%s**：%s 以来 **%+.1f%%**（期间最高 %+.1f%%）" % (
            tag, it["name"], anchor_date[5:], chg, up_from_base))
    return out, title


def open_mode(r):
    """开盘性质判断（2026-11-09 自建：解决"我这票涨4个点算不算分歧"）
    分歧 = 低开+缩量（有人卖、没人抢）→ 可小仓低吸
    一致 = 高开或已涨≥2%（抢筹、没有分歧）→ 追高区，等回踩
    转强 = 低开后拉回翻红 → 分歧转一致，回踩可跟
    """
    if not r.get("open") or not r.get("prev"):
        return "中性", ""
    gap = (r["open"] / r["prev"] - 1) * 100
    if abs(gap) > 12:
        return "中性", ""
    chg = r.get("chg") or 0.0
    vr = r.get("vr") or 1.0
    if gap <= -0.8 and vr < 1.2:
        return "分歧", "低开%.1f%%+缩量(量比%.2f) → 可小仓低吸" % (gap, vr)
    if gap >= 1.5 or chg >= 2.0:
        return "一致", "开%.1f%%/现%.1f%% → 追高区，不追；等回踩分时均线" % (gap, chg)
    if gap < -0.3 and chg > 0.3:
        return "转强", "低开%.1f%%后拉回%.2f%% → 分歧转一致，回踩可跟" % (gap, chg)
    return "中性", "开%.1f%%/现%.1f%% → 方向不明，等" % (gap, chg)


def _tail_decisions():
    """14:50 尾盘定局：汇总该票今天触发的所有信号，只给一个结论
    优先级：收盘站上 60 日线 + 当日出 B 信号 → B 信号胜出（早盘均线减仓档作废）；
            否则跌破关键位 → 按最狠一档；否则上破档 → 按最新一档减仓。
    """
    try:
        st = load_state()
    except Exception:
        st = {}
    fired = st.get("fired") or []
    if not fired:
        return []
    out = []
    for item in POOL:
        code = item["code"]
        name = item["name"]
        ups, dns, sigs = [], [], []
        for k in fired:
            if code not in k:
                continue
            parts = k.split("|")
            if "|sig|" in k and len(parts) >= 3:
                sigs.append(parts[2])
            elif k.startswith("lv|") or k.startswith("fast|") or k.startswith(code + "|level|"):
                try:
                    typ = parts[2]
                    px = float(parts[3])
                    (ups if typ == "up" else dns).append(px)
                except Exception:
                    pass
        sigs = sorted(set(sigs))
        ups, dns = sorted(set(ups)), sorted(set(dns))
        if not (ups or dns or sigs):
            continue
        try:
            r = realtime([code]).get(code) or {}
            sg = signals(kline(code))
        except Exception:
            r, sg = {}, None
        close = r.get("price") or (sg["close"] if sg else 0)
        m60 = sg["m60"] if sg else None
        b_sigs = [x for x in sigs if x.startswith("B")]
        s_sigs = [x for x in sigs if x.startswith("S")]
        s_txt = []
        if ups:
            s_txt.append("上破 " + "/".join("%.2f" % x for x in ups))
        if dns:
            s_txt.append("跌破 " + "/".join("%.2f" % x for x in dns))
        if sigs:
            s_txt.append("信号 " + "、".join(sigs))
        if b_sigs and (m60 is None or close >= m60):
            vr = r.get("vr") or 0
            vol = "放量" if vr >= 1.2 else "缩量"
            dec = "**执行 %s（持有为主）**；早盘均线减仓档作废。%s站上 → 只持有不加；跌破 %.2f 恢复减半" % (
                "、".join(b_sigs), vol, m60 or 0)
        elif dns and (not ups or min(dns) < close):
            dec = "**跌破关键位：按最低一档处理（全清/减半）**"
        elif ups:
            dec = "**按最新一档减仓**（同时多档只执行最高的那档）"
        elif s_sigs:
            dec = "**按卖出信号处理**"
        else:
            dec = "**按信号执行**"
        out.append("- **%s**：今日信号 %s → %s" % (name, "；".join(s_txt), dec))
    if not out:
        return []
    return ["**🎯 今日决策（尾盘定局）**", ""] + out + [""]


def build_intraday(tag):
    rt = realtime([i["code"] for i in POOL])
    _nw0 = datetime.datetime.now(BJ)
    _ttl0 = "策略池尾盘定局" if (_nw0.hour * 60 + _nw0.minute) >= 14 * 60 + 45 else "策略池中盘对策"
    lines = ["## %s（%s）" % (_ttl0, tag), ""]
    # ===== 买点监测（每班都显示，盘中触发由 build_monitor 实时推）=====
    try:
        _stt = load_state()
        _bp_metrics(_stt)
        _lm = limit_stats_line(_stt)
        save_state(_stt)
        if _lm:
            lines += [_lm, ""]
        _ib = _indices_state_block()
        if _ib:
            lines += _ib
        _bl = bp_status_line(_stt)
        if _bl:
            lines += [_bl, ""]
    except Exception:
        pass
    # ===== 14:50 尾盘定局（用户 2026-12-29：尾盘这一班要给唯一结论）=====
    try:
        _nw = datetime.datetime.now(BJ)
        if _nw.hour * 60 + _nw.minute >= 14 * 60 + 45:
            _td = _tail_decisions()
            if _td:
                lines += _td
    except Exception:
        pass
    # ===== 开盘性质（9:25-10:00 才有意义，2026-11-09 加）=====
    try:
        _hm = datetime.datetime.now(BJ).strftime("%H%M")
        if "0925" <= _hm <= "1000":
            _srt = {}
            if SECTOR_ETF_REF:
                try:
                    _srt = realtime([v[0] for v in SECTOR_ETF_REF.values()])
                except Exception:
                    _srt = {}
            _rows = []
            for _it in POOL:
                if _it.get("skip_pos"):
                    continue
                _r = rt.get(_it["code"])
                if not _r:
                    continue
                _mode, _sug = open_mode(_r)
                _ref = SECTOR_ETF_REF.get(_it["code"])
                if _ref:
                    _sr = _srt.get(_ref[0]) or {}
                    if _sr.get("open") and _sr.get("prev"):
                        _sgap = (_sr["open"] / _sr["prev"] - 1) * 100
                        if _mode == "一致" and _sgap <= -0.8:
                            # 个股高开但板块低开 → 按板块判（b40：分歧层级看板块，不看个股）
                            _mode = "分歧"
                            _sug = "板块%s低开%.1f%%（本票高开）→ **按板块判=分歧，可小仓低吸**" % (
                                _ref[1], _sgap)
                        else:
                            _sug += "｜板块%s开%+.1f%%" % (_ref[1], _sgap)
                _icon = {"分歧": "🟢", "一致": "🔴", "转强": "🟡", "中性": "⚪"}.get(_mode, "")
                _rows.append("  %s **%s**：%s｜%s" % (_icon, _it["name"], _mode, _sug))
            if _rows:
                lines += ["**🎬 开盘性质（分歧=机会 / 一致=别追；板块与个股不一致时以板块为准）**"] + _rows + [""]
    except Exception:
        pass
    # 分水岭（动态节点）+ 上证 5 日线（2026-12-29 按用户意见：旧观点/大盘/缺口/板块旧话全部移除）
    try:
        _ws, _wst = watershed_check()
        if _ws:
            lines += ["**🧭 " + _wst + "**"] + _ws + [
                "  > 涨 ≥+5% = 趋势段（利润）；-3%~+5% = 横盘；≤-3% = 走弱（连减亏反弹都算不上）【b43】",
                ""]
    except Exception:
        pass
    layer_rows = []
    for item in POOL:
        if item.get("long_term"):
            continue
        code = item["code"]
        r = rt.get(code)
        sg = None
        if r:
            try:
                sg = signals(kline(code))
            except Exception:
                sg = None
        body = []
        hot = False
        if sg:
            trend = "空头排列" if sg["kong"] else "非空头"
            _vy = vs_yesterday(code, r)
            _vystr = ("｜ 较昨同期 **%+.0f%%**（%s）" % (_vy, "放量" if _vy >= 0 else "缩量")) if _vy is not None else ""
            _vpt2, _vph2 = vp_tag(r)
            _vpstr = ("｜ **%s**：%s" % (_vpt2, _vph2)) if _vpt2 else ""
            body.append("  · 趋势：%s（MA5 %.3f / MA20 %.3f / MA60 %.3f）｜ 量比 %.2f%s%s" % (
                trend, sg["m5"], sg["m20"], sg["m60"], r.get("vr") or 0, _vystr, _vpstr))
            if sg["hits"]:
                for no, desc in sg["hits"]:
                    hot = True          # 2026-12-31 用户：今天有触发的票整块标红
                    t2 = "（空头排列中，只观察，以尾盘确认为准）" if (no.startswith("B") and sg["kong"]) else ""
                    txt = "触发【%s %s】%s" % (no, desc, t2)
                    if t2:
                        body.append("  · %s" % txt)
                    else:
                        body.append("  · 🔴 <font color=\"red\">**%s**</font>" % txt)
            else:
                body.append("  · 今日暂无 B/S 触发")
        broke_half = broke_full = level_touch = False
        if r:
            _prev = r.get("prev")
            for lv in item.get("levels", []):
                _px = level_price(code, lv)
                if not _px:
                    continue
                lv2 = dict(lv, _px=_px)
                st, _ = level_status(r["price"], lv2)
                if st == "跌破":
                    if "全清" in lv.get("desc", ""):
                        broke_full = True
                    else:
                        broke_half = True
                if st == "触及":
                    level_touch = True
                if _prev:
                    if lv["type"] == "up" and _prev < _px <= r["price"]:
                        hot = True
                    if lv["type"] == "down" and _prev > _px >= r["price"]:
                        hot = True
            for lv, _px, dist in _today_levels(code, r["price"], item):
                body.append("  · ▫️ %.3f %s（%s，%+.1f%%，【%s】）" % (
                    _px, lv["desc"], "跌破" if lv["type"] == "down" else "上破", dist, lv.get("ref", "")))
        if sg and not item.get("skip_pos"):
            ly, why = position_layers(sg, sg["hits"], broke_half, broke_full, level_touch)
            if ly is not None:
                body.append("  · **目标仓位：%d/10 层**（%s）" % (ly, why))
                layer_rows.append((item["name"], ly))
        nl = line_of(item, rt)
        if hot:
            lines.append("- 🔴 <font color=\"red\">%s</font>" % nl)
            for _b in body:
                _b2 = _b.replace('<font color="red">', '').replace('</font>', '')
                if _b2.startswith("  · "):
                    lines.append("  · <font color=\"red\">%s</font>" % _b2[4:])
                else:
                    lines.append(_b2)
        else:
            lines.append("- " + nl)
            lines.extend(body)
        lines.append("")
    cap, tot = CFG.get("cap_per_stock"), CFG.get("total_capital")
    if cap and tot and layer_rows:
        yuan = sum(ly for _, ly in layer_rows) / 10.0 * cap
        lines.append("")
        lines.append("**建议总仓位：约 %.1f 成**（%s）" % (
            yuan / tot * 10, "、".join("%s %d/10" % (n, l) for n, l in layer_rows)))
    return "\n".join(lines)


def build_week():
    """周复盘（周五 16:30）：策略池本周表现（附板块结论）+ 死扛不动 vs 按体系做
    2026-12-29 按用户意见精简：去掉 大盘/本周大盘/信号统计/量能/教学点/固定下周预案/独立板块块"""
    rt = realtime([i["code"] for i in POOL])
    today = datetime.datetime.now(BJ).date()
    monday = (today - datetime.timedelta(days=today.weekday())).isoformat()
    lines = ["## 本周复盘（%s ~ %s）" % (monday[5:], today.isoformat()[5:]), ""]

    lines += ["### 一、策略池本周表现", ""]
    try:
        _wp = pool_week_peer(monday)
    except Exception:
        _wp = {}
    for item in POOL:
        try:
            w = _week_ret(item["code"], monday)
            r = rt.get(item["code"])
            if w is None or not r:
                continue
            note = _wp.get(item["code"])
            lines.append("- **%s** 周 **%+.2f%%** ｜ 现 %.3f（%+.2f%%）%s" % (
                item["name"], w, r["price"], r["chg"], (" ｜ " + note) if note else ""))
        except Exception:
            pass

    lines += ["", "### 二、死扛不动 vs 按体系做（本周模拟）", ""]
    _bh_sum, _sys_sum, _rows = 0.0, 0.0, []
    for _item in POOL:
        try:
            _ks = kline(_item["code"], 15)
            _seg = [b for b in _ks if b[0] >= monday]
            if len(_seg) < 2:
                continue
            _buy = _seg[0][2]
            _bh = (_seg[-1][2] / _buy - 1) * 100
            _pos, _eq, _prev, _notes = 1.0, 1.0, _buy, []
            for _b in _seg:
                if _prev:
                    _eq *= (1 + _pos * (_b[2] / _prev - 1))
                _prev = _b[2]
                for _lv in _item.get("levels", []):
                    _p = _lv.get("_px") or _lv.get("price")
                    if not _p and _lv.get("ma"):
                        _p = ma_price(_item["code"], int(_lv["ma"]))
                    if not _p:
                        continue
                    _p = float(_p)
                    _t = _lv["type"]
                    _dsc = _lv.get("desc", "")
                    if _t == "down" and _b[2] < _p and _pos > 0:
                        _np = 0.0 if "全清" in _dsc else 0.5
                        if _np < _pos:
                            _notes.append("%s破%.3f%s" % (_b[0][5:], _p, "清" if _np == 0 else "减半"))
                            _pos = _np
                    elif _t == "up" and _b[2] >= _p and _pos < 1.0:
                        _notes.append("%s站上%.3f回满" % (_b[0][5:], _p))
                        _pos = 1.0
            _sy = (_eq - 1) * 100
            _bh_sum += _bh
            _sys_sum += _sy
            _rows.append("- **%s**：死扛 %+.2f%% ｜ 体系 %+.2f%%%s" % (
                _item["name"], _bh, _sy, ("（" + "；".join(_notes) + "）") if _notes else "（本周无信号）"))
        except Exception:
            pass
    if _rows:
        _n = max(1, len(_rows))
        lines += _rows
        _diff = (_sys_sum - _bh_sum) / _n
        lines += ["", "- **合计（等权）**：死扛 **%+.2f%%** ｜ 体系 **%+.2f%%** ｜ **体系%s %.2f 个百分点**" % (
            _bh_sum / _n, _sys_sum / _n, "多赚" if _diff >= 0 else "少亏", abs(_diff))]
    else:
        lines.append("- 本周无完整日线数据，略")
    return "\n".join(lines)


def build_close():
    """收盘复盘（2026-12-29 按用户意见精简）
    保留：今日状态（每只票：板块结论/ETF现状 → 资金 → 趋势/信号 → 目标仓位）
    去掉：市场阶段、大盘、均线串、明日盯防、荐股跟踪、仓位口径
    """
    rt = realtime([i["code"] for i in POOL])
    today = datetime.datetime.now(BJ).date().isoformat()
    lines = ["## 收盘复盘（%s）" % today, "", "### 今日状态", ""]
    try:
        _pv = {x[0]: x for x in pool_vs_peer()}
    except Exception:
        _pv = {}
    layer_rows = []
    for item in POOL:
        if item.get("long_term"):
            continue
        code = item["code"]
        name = item["name"]
        r = rt.get(code)
        sg = None
        if r:
            try:
                sg = signals(kline(code))
            except Exception:
                sg = None
        hot = False
        body = []
        if r:
            # ① 板块结论 / ETF 现状（先给结论）
            _is_etf = ("ETF" in name) or code.startswith(("sh51", "sh52", "sh56", "sh58", "sz15", "sz16", "sz18"))
            if _is_etf:
                body.append("  · ETF：现价 **%.3f**（%+.2f%%）｜成交 **%.1f 亿**" % (
                    r["price"], r["chg"], (r.get("amt") or 0) / 10000.0))
            else:
                _p = _pv.get(name)
                if _p:
                    _n, _c, _sec, _sc, _ln, _lc, _v = _p
                    body.append("  · 板块：**%s**（个股 %+.2f%%｜%s %+.2f%%｜龙头 %s %+.2f%%）" % (
                        _v.replace("**", ""), _c, _sec, _sc, _ln, (_lc if _lc is not None else 0)))
            # ② 主力资金（近 5 日）
            try:
                _mrows = moneyflow(code, 5)
                if _mrows:
                    _sum = sum(x[1] for x in _mrows)
                    _td = _mrows[-1][1]
                    _pos = sum(1 for x in _mrows if x[1] > 0)
                    if _sum >= 1:
                        _tag = "🟢净流入"
                    elif _sum <= -1:
                        _tag = "🔴净流出"
                    else:
                        _tag = "➖基本平衡"
                    _streak = 0
                    for x in reversed(_mrows):
                        if (x[1] < 0 and _sum < 0) or (x[1] > 0 and _sum >= 0):
                            _streak += 1
                        else:
                            break
                    _extra = ""
                    if _sum <= -1 and _streak >= 2:
                        _extra = "｜**连续 %d 日流出**" % _streak
                    elif _sum >= 1 and _streak >= 2:
                        _extra = "｜连续 %d 日流入" % _streak
                    body.append("  · 资金：近%d日 **%+.2f 亿**｜今日 **%+.2f 亿**｜流入 %d/%d 天 %s%s" % (
                        len(_mrows), _sum, _td, _pos, len(_mrows), _tag, _extra))
            except Exception:
                pass
        if sg:
            trend = "空头排列" if sg["kong"] else "非空头"
            body.append("  · 趋势：%s" % trend)
            if sg["hits"]:
                hot_txt = "收盘触发 " + "、".join("【%s】%s" % (n, d) for n, d in sg["hits"])
                real_hot = any(not (n.startswith("B") and sg["kong"]) for n, d in sg["hits"])
                if real_hot:
                    hot = True
                    body.append("  · 🔴 <font color=\"red\">**%s**</font>" % hot_txt)
                else:
                    body.append("  · %s" % hot_txt)
            else:
                body.append("  · 无 B/S 触发")
        broke_half = broke_full = level_touch = False
        if r:
            for lv in item.get("levels", []):
                _px = level_price(code, lv)
                if not _px:
                    continue
                lv2 = dict(lv, _px=_px)
                st, _ = level_status(r["price"], lv2)
                if st:
                    if st == "跌破":
                        if "全清" in lv.get("desc", ""):
                            broke_full = True
                        else:
                            broke_half = True
                    if st == "触及":
                        level_touch = True
                _prev = r.get("prev")
                if _prev:
                    if lv["type"] == "up" and _prev < _px <= r["price"]:
                        hot = True
                    if lv["type"] == "down" and _prev > _px >= r["price"]:
                        hot = True
        if sg and not item.get("skip_pos"):
            ly, why = position_layers(sg, sg["hits"], broke_half, broke_full, level_touch)
            if ly is not None:
                body.append("  · **目标仓位：%d/10 层**（%s）" % (ly, why))
                layer_rows.append((item["name"], ly))
        nl = line_of(item, rt)
        lines.append("- 🔴 <font color=\"red\">%s</font>" % nl if hot else "- " + nl)
        lines.extend(body)
        try:
            for _bt in breakout_quality(code):
                lines.append("  · " + _bt)
            _m5x = ma5_first_break(code)
            if _m5x:
                lines.append("  · " + _m5x)
        except Exception:
            pass
        lines.append("")
    cap, tot = CFG.get("cap_per_stock"), CFG.get("total_capital")
    if cap and tot and layer_rows:
        yuan = sum(ly for _, ly in layer_rows) / 10.0 * cap
        lines.append("")
        lines.append("**建议总仓位：约 %.1f 成**（%s）" % (
            yuan / tot * 10, "、".join("%s %d/10" % (n, l) for n, l in layer_rows)))
    return "\n".join(lines)


# ---------------- 今日荐股（仅 close 模式调用） ----------------
def _snapshot():
    """全市场快照：东财（多域名轮询，全市场约5000只）为主，全挂自动降级新浪涨幅榜（前400）"""
    for host in ("push2.eastmoney.com", "82.push2.eastmoney.com", "48.push2.eastmoney.com"):
        try:
            rows = []
            for pn in range(1, 13):
                url = ("https://%s/api/qt/clist/get?pn=%d&pz=500&po=1&np=1&fltt=2&invt=2"
                       "&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
                       "&fields=f12,f14,f2,f3,f10,f20,f21,f24,f26" % (host, pn))
                d = json.loads(http_get(url))
                diff = (d.get("data") or {}).get("diff") or []
                if not diff:
                    break
                rows += diff
            if len(rows) > 800:
                return rows
        except Exception:
            continue
    rows = []
    for page in range(1, 6):
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "Market_Center.getHQNodeData?page=%d&num=80&sort=amount&asc=0&node=hs_a" % page)
        try:
            arr = json.loads(http_get(url))
        except Exception:
            break
        if not isinstance(arr, list) or not arr:
            break
        for it in arr:
            code = str(it.get("code", ""))
            if not code or len(code) != 6:
                continue
            # 排除北交所（8 开头 / 920 开头）：30% 涨跌幅，且常年占据涨幅榜前列，
            # 会让"涨幅榜"降级路径完全失效（2026-11-30 实测：400 只里 394 只是北交所涨停）
            if code.startswith(("8", "4", "920")):
                continue
            try:
                chg = float(it.get("changepercent"))
            except Exception:
                continue
            # 2026-11-30 修：降级到新浪时 f10（量比）是 None，导致选股永远选不出来。
            # 这里用换手率折算一个"类量比"（换手率 3% 约等于量比 1.8 的强度），
            # 让降级路径也能工作；同时在推送里注明是降级数据。
            try:
                _tr = float(it.get("turnoverratio") or 0)
            except Exception:
                _tr = 0
            rows.append({"f12": code, "f14": str(it.get("name", "")), "f3": chg,
                         "f2": float(it.get("trade", 0) or 0),
                         "f10": (_tr / 1.7 if _tr > 0 else None), "f20": None,
                         "f24": None, "f26": "", "_degraded": True})
    return rows


def _fallback_watch(rows):
    """兜底观察票：快照里挑最有动能的一只（涨 2.5-9.5%、尽量非高位），补拉 K 线拿价格"""
    best = None
    for it in rows:
        name = str(it.get("f14", ""))
        code = str(it.get("f12", ""))
        if not code or "ST" in name or "退" in name:
            continue
        try:
            chg = float(it.get("f3"))
        except Exception:
            continue
        if not (2.5 <= chg <= 9.5):
            continue
        dd60 = it.get("f24")
        if isinstance(dd60, (int, float)) and dd60 > -5:
            continue
        sc = chg + (min(6.0, -dd60 / 8.0) if isinstance(dd60, (int, float)) else 0)
        if not best or sc > best["_sc"]:
            best = {"code": ("sh" if code.startswith(("6", "5")) else "sz") + code,
                    "name": name, "chg": chg, "level": "观察", "_sc": sc,
                    "score": int(40 + sc), "typ": "动能观察", "vr": 0, "close": None,
                    "why": ["全市场动能扫描（暂未出体系买点，列入观察）"]}
    if best and best.get("close") is None:
        try:
            bars = kline(best["code"], 140)
            sg = signals(bars)
            if sg:
                best["close"] = sg["close"]
                best["stop"] = bars[-1][4]
                best["target"] = max(b[3] for b in bars[-120:])
        except Exception:
            pass
    return best


_PICK_META = {}


def pick_stock():
    """全市场扫描 -> 主推（B类+非空头）或备选（空头B类/逼近型）；没有就 None（宁缺毋滥）"""
    try:
        rows = _snapshot()
    except Exception:
        rows = []
    _PICK_META["snapshot"] = len(rows)
    if not rows:
        return None
    now = datetime.datetime.now(BJ)
    cand = []
    for it in rows:
        name = str(it.get("f14", ""))
        code = str(it.get("f12", ""))
        if not code or "ST" in name or "退" in name:
            continue
        listed = str(it.get("f26", "") or "")
        if listed.isdigit() and len(listed) == 8:
            try:
                if (now - datetime.datetime.strptime(listed, "%Y%m%d")).days < 120:
                    continue
            except Exception:
                pass
        try:
            chg = float(it.get("f3"))
        except Exception:
            continue
        if chg >= (19.7 if code.startswith(("30", "68")) else 9.7):
            continue  # 涨停/接近涨停：买不进且无空间，不推荐
        vr = it.get("f10")
        dd60 = it.get("f24")
        try:
            vrf = float(vr) if vr is not None else None
        except Exception:
            vrf = None
        try:
            f2 = float(it.get("f2")) if it.get("f2") else None
        except Exception:
            f2 = None
        if chg >= 5 and (vrf is None or vrf >= 1.8):
            cand.append(("强势突破", code, name, chg, f2))
        elif vrf is not None and isinstance(dd60, (int, float)) and dd60 <= -30 and vrf <= 0.8 and chg > 0:
            cand.append(("超跌反转", code, name, chg, f2))
    strong = [c for c in cand if c[0] == "强势突破"][:40]
    low = [c for c in cand if c[0] == "超跌反转"][:40]
    best1 = best2 = None
    for typ, code, name, chg, f2 in strong + low:
        tcode = ("sh" if code.startswith(("6", "5")) else "sz") + code
        try:
            bars = kline(tcode, 140)
            sg = signals(bars)
        except Exception:
            continue
        if not sg:
            continue
        hits = sg["hits"]
        real = [(n, d) for n, d in hits if not (n.startswith("B") and sg["kong"])]
        v = [b[5] for b in bars]
        vr_k = 0
        try:
            vr_k = v[-1] / (sum(v[-6:-1]) / 5.0)
        except Exception:
            pass
        hh = max(b[3] for b in bars[-120:])
        dd = (hh - sg["close"]) / hh
        hh20_prev = max(b[3] for b in bars[-21:-1])
        ma10 = sum(b[2] for b in bars[-10:]) / 10.0
        defense = hh20_prev if sg["close"] >= hh20_prev * 0.99 else float(bars[-1][4])

        def _score(real_hits, kong, vr_k, dd):
            s = max({"B1": 35, "B2": 40, "B3": 30, "B4": 35}.get(n, 20) for n, d in real_hits) if real_hits else 0
            why = ["、".join("【%s %s】" % (n, d) for n, d in real_hits)] if real_hits else []
            if sg["m5"] > sg["m20"] > sg["m60"]:
                s += 25; why.append("多头排列")
            elif not kong:
                s += 12; why.append("非空头")
            else:
                s += 4; why.append("空头(仅观察)")
            if 1.8 <= vr_k <= 3:
                s += 20; why.append("量比%.2f 黄金区间" % vr_k)
            elif 3 < vr_k <= 5:
                s += 12; why.append("量比%.2f" % vr_k)
            elif vr_k >= 1.2:
                s += 8; why.append("量比%.2f" % vr_k)
            elif vr_k > 0:
                why.append("量比%.2f" % vr_k)
            if 0.15 <= dd <= 0.45:
                s += 15; why.append("位置健康(距高点-%.0f%%)" % (dd * 100))
            elif dd > 0.45:
                s += 10; why.append("深跌位(距高点-%.0f%%)" % (dd * 100))
            else:
                s += 4; why.append("高位(距高点-%.0f%%)" % (dd * 100))
            return min(s, 100), why

        item = {"code": tcode, "name": name, "close": sg["close"], "stop": bars[-1][4],
                "target": hh, "defense": defense, "ma10": ma10,
                "price": float(f2 or sg["close"]),
                "typ": typ, "chg": chg, "vr": round(vr_k, 2)}
        if real:
            sc, why = _score(real, sg["kong"], vr_k, dd)
            if not sg["kong"] and (not best1 or sc > best1["score"]):
                best1 = dict(item, score=sc, why=why, level="主推")
        lvl2 = (hits and sg["kong"]) or (chg >= 4 and vr_k >= 1.5 and dd <= 0.06 and not sg["kong"])
        if lvl2:
            sc, why = _score(real, sg["kong"], vr_k, dd)
            sc = int(sc * 0.8) if real else min(sc, 62)
            if not best2 or sc > best2["score"]:
                best2 = dict(item, score=sc, why=why, level="备选")
    pick = best1 or best2
    if pick and pick.get("score", 0) < 80:
        pick = None   # 80 分门槛（2026-10-16 用户要求：低于 80 不推，宁缺毋滥）
    return pick


def _free_mv(code):
    """流通市值（亿元）：腾讯行情第 45 位为主，失败返回 None"""
    try:
        txt = http_get("https://qt.gtimg.cn/q=%s" % code, gbk=True)
        parts = txt.split("~")
        for idx in (44, 45):
            if len(parts) > idx:
                try:
                    v = float(parts[idx])
                    if 1 <= v <= 20000:
                        return v
                except Exception:
                    pass
    except Exception:
        pass
    return None


def _daban_audit(code, price):
    """按《打板手册（融合版）》审美核验：连板数 / 距前高 / 放量
    返回 dict：lim=连板数, hi=距60日新高%, vol=今日量/5日均量"""
    try:
        bars = kline(code, 70)
    except Exception:
        return {}
    if not bars or len(bars) < 15:
        return {}
    closes = [b[2] for b in bars]      # [date,open,close,high,low,vol]
    vols = [b[5] for b in bars]
    # 连板数：从最后一根往前数"涨幅≥9.8%"
    lim = 0
    for k in range(len(closes) - 1, 0, -1):
        if closes[k - 1] > 0 and (closes[k] / closes[k - 1] - 1) >= 0.098:
            lim += 1
        else:
            break
    # 距60日新高（不含最后3日，避免自身影响）
    seg = closes[-63:-3] if len(closes) > 63 else closes[:-3]
    hi60 = max(seg) if seg else price
    hi = (price / hi60 - 1) * 100 if hi60 else 0
    v5 = sum(vols[-6:-1]) / 5.0 if len(vols) >= 6 else vols[-1]
    volr = (vols[-1] / v5) if v5 else 1.0
    return {"lim": lim, "hi": hi, "volr": volr, "hi60": hi60}


def pick_daban():
    """【打板款·2026-10-19 起按《打板手册（融合版）》审美】
    硬指标：主板10cm / 可流通市值 20~60 亿 / 低价（≤12元）/ 未涨停（3%~9.7%）/ 量比≥1.5
    加分项：2~3板内（≤3）/ 距 60 日新高 ≤10%（"两三个板就创新高"）/ 放量（≥1.5 倍5日均量）
    明确回避：20cm（创业/科创）、北交所、ST/退/N、上市<120天
    返回 dict 或 None"""
    try:
        rows = _snapshot()
    except Exception:
        rows = []
    if not rows:
        return None
    now = datetime.datetime.now(BJ)
    cands = []
    for it in rows:
        name = str(it.get("f14", ""))
        code = str(it.get("f12", ""))
        if not code or "ST" in name or "退" in name or name.startswith("N"):
            continue
        if not code.startswith(("60", "00")):
            continue                      # 手册 3.5：回避 20cm 与北交所
        listed = str(it.get("f26", "") or "")
        if listed.isdigit() and len(listed) == 8:
            try:
                if (now - datetime.datetime.strptime(listed, "%Y%m%d")).days < 120:
                    continue
            except Exception:
                pass
        try:
            chg = float(it.get("f3"))
            vr = float(it.get("f10") or 0)
            price = float(it.get("f2") or 0)
        except Exception:
            continue
        if price <= 0 or price > 12:
            continue                      # 手册 3.2②："没有哪个龙头是超过十块钱起步的"
        if chg >= 9.7 or chg < 3:
            continue                      # 未涨停（买得进）+ 有强度
        # 可流通市值 20~60 亿（手册 2.1：20~30 亿最舒服，放宽到 60）
        fmv = it.get("f21")
        tmv = it.get("f20")
        if not isinstance(fmv, (int, float)) or fmv <= 0:
            fmv = (tmv * 0.6) if isinstance(tmv, (int, float)) and tmv > 0 else None
        if fmv and not (20e8 <= fmv <= 60e8):
            continue
        cands.append((it, code, name, price, chg, vr, fmv))
    # 按"强度×量能×低价"粗排，取前 8 只再拉K线核验（控请求量）
    cands.sort(key=lambda x: -(x[4] * 10 + min(x[5], 4) * 5 + max(0, 12 - x[3])))
    for it, code, name, price, chg, vr, fmv in cands[:8]:
        full = ("sh" if code.startswith("6") else "sz") + code

        # ① K线核验（连板数 / 距新高 / 量能倍数）——拿不到就不推
        a = _daban_audit(full, price)
        if not a:
            continue
        if a["volr"] < 1.2:
            continue                     # 手册 b34：量不到，一切反弹只是反抽

        # ② 流通市值复核（腾讯行情）——手册 2.1：20~30 亿最舒服，放宽到 60
        fmv_yi = _free_mv(full)
        if fmv_yi is not None:
            if not (20 <= fmv_yi <= 60):
                continue
        elif fmv:
            fmv_yi = fmv / 1e8
        else:
            continue                     # 两头都拿不到流通市值 → 不猜，跳过

        score = chg * 10 + min(vr, 4) * 5 + max(0, 12 - price)
        why = ["主板10cm", "价%.2f" % price, "涨%.1f%%未涨停" % chg,
               ("量比%.2f" % vr) if vr else ("量能%.1f倍(5日均)" % a["volr"]),
               "流通%.0f亿" % fmv_yi]

        # ③ 加分与排除（手册第二章 / 3.2）
        if a["lim"] >= 1:
            if a["lim"] > 3:
                continue                 # 3 板以上=跟风区，不做
            why.append("%d连板" % a["lim"])
            score += 6 * a["lim"]
        if a["hi"] >= -10:
            why.append("距60日新高%.1f%%" % a["hi"])
            score += 8                   # "两三个板就创新高"=上方无套牢
        elif a["hi"] < -30:
            score -= 10                  # 头顶一堆套牢盘
        if a["volr"] >= 1.5:
            why.append("放量确认")
            score += 5

        vdisp = ("量比%.2f" % vr) if vr else ("量能%.1f倍" % a["volr"])
        item = {"code": full, "name": name, "chg": chg, "vr": round(vr, 2), "close": price,
                "vdisp": vdisp,
                "score": int(min(99, score)), "why": "；".join(why),
                "note": "打板审美：需 F10 核「5%以上股东占比≥30%」再动手"}
        if score >= 80:
            return item
    return None


# ---- 荐股账本：盘前荐 2 只，收盘跟踪 5 个交易日 ----
def _picks_path():
    return os.path.join(os.path.dirname(STATE_FILE), "picks.json")


def load_picks():
    try:
        return json.load(open(_picks_path(), encoding="utf-8"))
    except Exception:
        return {"active": [], "done": []}


def save_picks(pf):
    try:
        os.makedirs(os.path.dirname(_picks_path()), exist_ok=True)
        json.dump(pf, open(_picks_path(), "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


def log_pick(kind, code, name, base, note):
    """盘前荐股入账（同日同代码去重）"""
    pf = load_picks()
    today = datetime.datetime.now(BJ).date().isoformat()
    for p in pf["active"]:
        if p["date"] == today and p["code"] == code:
            return
    pf["active"].append({"date": today, "kind": kind, "code": code, "name": name,
                         "base": base, "note": note, "log": []})
    save_picks(pf)
    print("PICK-LOG: %s %s(%s) base=%.3f %s" % (kind, name, code, base, note), flush=True)


def track_picks():
    """收盘跟踪：更新近5日荐股表现并输出；满5个交易日归档"""
    pf = load_picks()
    today = datetime.datetime.now(BJ).date().isoformat()
    if not pf["active"]:
        return "**⭐ 荐股跟踪**：暂无在跟标的（每交易日 9:25 荐 2 只：体系款+打板款）"
    rt = realtime([p["code"] for p in pf["active"]])
    lines = ["**⭐ 荐股跟踪（近5个交易日）**"]
    still = []
    for p in pf["active"]:
        r = rt.get(p["code"])
        c = r["price"] if r else None
        if c and (not p["log"] or p["log"][-1][0] != today):
            p["log"].append([today, c, round((c / p["base"] - 1) * 100, 2)])
        cur = p["log"][-1][2] if p["log"] else 0.0
        day = None
        if len(p["log"]) >= 2:
            day = round((p["log"][-1][1] / p["log"][-2][1] - 1) * 100, 2)
        n = len(p["log"])
        seg = "今 %+.2f%% ｜ " % day if day is not None else ""
        lines.append("- 【%s】%s（%s 荐）｜ %s累计 %+.2f%% ｜ 第 %d/5 天" % (
            p["kind"], p["name"], p["date"][5:], seg, cur, min(n, 5)))
        if n >= 5:
            pf["done"].append(p)
        else:
            still.append(p)
    pf["active"] = still
    save_picks(pf)
    # 月度胜率（用户 2026-10-21 要求）：按"体系款/打板款"分别统计满 5 日标的
    try:
        month = today[:7]
        stat = {}
        for p in (pf.get("done", []) + still):
            if len(p.get("log", [])) >= 5 and p.get("date", "")[:7] == month:
                k = p.get("kind", "?")
                w, t = stat.get(k, (0, 0))
                stat[k] = (w + (1 if p["log"][4][2] > 0 else 0), t + 1)
        if stat:
            segs = []
            for k, (w, t) in stat.items():
                segs.append("%s %d/%d（%.0f%%）" % (k, w, t, 100.0 * w / t))
            lines.append("- **📈 本月胜率**：" + " ｜ ".join(segs))
    except Exception:
        pass
    return "\n".join(lines)


def pick_line():
    b = pick_stock()
    if not b:
        n = _PICK_META.get("snapshot", 0)
        if n == 0:
            return ("**⭐ 今日荐股**：⚠️ 数据源异常（全市场扫描未完成）——今日无推荐，"
                    "属系统问题、非行情问题")
        return ("**⭐ 今日荐股**：全市场扫描完成（%d 只候选），**暂无符合体系的标的**——"
                "空仓等信号也是操作（✓ 数据链路正常）" % n)
    lv = b.get("level", "主推")
    if lv == "主推":
        head = "**⭐ 今日荐股：%s（%s）｜ 评分 %d/100**" % (b["name"], b["code"], b["score"])
        tail = "- 仅供次日参考，系统不跟踪"
    elif lv == "备选":
        head = "**⭐ 今日看点【备选】：%s（%s）｜ 评分 %d/100**" % (b["name"], b["code"], b["score"])
        tail = ("- 说明：今日市场偏弱，暂无满分标的——此为相对最优，尚未完全触发买点，只做关注\n"
                "- 仅供次日参考，系统不跟踪")
    else:
        head = "**⭐ 今日看点【观察】：%s（%s）｜ 动能分 %d**" % (b["name"], b["code"], b["score"])
        tail = ("- 说明：暂未出体系买点，先放观察池——等放量突破/底分型出现再动手\n"
                "- 仅供次日参考，系统不跟踪")
    lines = [head, "- 类型：%s ｜ 今日 %+.1f%%" % (b["typ"], b["chg"])]
    if b.get("vr"):
        lines[1] += "，量比 %.2f" % b["vr"]
    lines.append("- 理由：%s" % "；".join(b["why"]))
    if b.get("defense") and b.get("ma10") and b.get("target"):
        lines.append("- 关键位：")
        lines.append("  · 止损/防线 **%.3f**（前20日高/突破位）——跌回下方 = 突破失败，走" % b["defense"])
        lines.append("  · 支撑 **%.3f**（MA10）——回踩不破可轻仓试" % b["ma10"])
        lines.append("  · 压力 **%.3f**（120日高=前高套牢区）——到附近减半" % b["target"])
    elif b.get("close") and b.get("stop") and b.get("target"):
        lines.append("- 预测：守住 %.3f 看震荡上行，上方压力 %.3f；跌破 %.3f = 逻辑破，离场" % (
            b["stop"], b["target"], b["stop"]))
    lines.append(tail)
    return "\n".join(lines)


def build_fast():
    """分钟级纯价位告警（配合 cron 每 1 分钟）
    2026-12-29 用户意见：与普通告警合并（共用 fired 键 + 同标题「触发告警」）；
    同一标的同一次触发多个上破/跌破 → 只执行最新（最高/最低）那个。
    """
    state = load_state()
    rt = realtime([i["code"] for i in POOL])
    alerts = []
    for it in POOL:
        r = rt.get(it["code"])
        if not r:
            continue
        _hits = []
        for lv in it.get("levels", []):
            _px = level_price(it["code"], lv)
            if not _px:
                continue
            lv2 = dict(lv, _px=_px)
            key = "lv|%s|%s|%.4f" % (it["code"], lv["type"], _px)
            _, fired = level_status(r["price"], lv2)
            prev = r.get("prev")
            if fired and prev:
                if lv["type"] == "down" and prev < _px:
                    fired = False
                if lv["type"] == "up" and prev >= _px:
                    fired = False
            if fired and key not in state["fired"]:
                state["fired"].append(key)
                _hits.append((lv, _px))
            elif not fired and key in state["fired"]:
                state["fired"].remove(key)
        _ups = [x for x in _hits if x[0]["type"] == "up"]
        _dns = [x for x in _hits if x[0]["type"] == "down"]
        if _ups:
            _lv, _px = max(_ups, key=lambda x: x[1])
            alerts.append("🔴 **%s %.3f** 上破 **%.3f** → %s（【%s】）" % (
                it["name"], r["price"], _px, _lv["desc"], _lv.get("ref", "")))
        if _dns:
            _lv, _px = min(_dns, key=lambda x: x[1])
            alerts.append("🔴 **%s %.3f** 跌破 **%.3f** → %s（【%s】）" % (
                it["name"], r["price"], _px, _lv["desc"], _lv.get("ref", "")))
    if alerts:
        save_state(state)
    return "\n\n".join(alerts) if alerts else None


def _market_a_detail():
    """A 的明细：近 10 个交易日四大指数平均跌幅最大的前 3 天 -> (A%, [(日期, 当日均跌幅%), ...])"""
    today = datetime.datetime.now(BJ).date().isoformat()
    idx = ("sh000001", "sz399001", "sz399006", "sh000688")
    series = {}
    for c in idx:
        try:
            ks = kline(c, 25)
        except Exception:
            return 0.0, []
        d = {}
        for i in range(1, len(ks)):
            if ks[i][0] < today and ks[i - 1][5] > 0:
                d[ks[i][0]] = (ks[i][2] / ks[i - 1][2] - 1) * 100
        series[c] = d
    days = sorted(set().union(*[set(v) for v in series.values()]))[-10:]
    avgs = []
    for day in days:
        vals = [series[c].get(day) for c in idx]
        if all(v is not None for v in vals):
            avgs.append((day, sum(vals) / 4.0))
    worst = sorted(avgs, key=lambda x: x[1])[:3]
    A = (-sum(v for _, v in worst) / len(worst)) if worst else 0.0
    return A, [(d, round(v, 2)) for d, v in worst]


def _market_a_base():
    return _market_a_detail()[0]


def _limit_down_count(date8):
    u = ("https://push2ex.eastmoney.com/getTopicDTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
         "&dpt=wz.ztzt&Pageindex=0&pagesize=1&sort=fund%3Aasc&date=" + date8)
    d = json.loads(http_get(u))
    return (d.get("data") or {}).get("tc")


def _bp_metrics(state):
    """每日计算「两个买点」数据并存入 state.bp_metrics（不触发推送）"""
    today = datetime.datetime.now(BJ).date().isoformat()
    try:
        bd = breadth()
    except Exception:
        bd = {}
    dt = bd.get("dt")
    m = {"date": today, "A": None, "A_days": [], "B": None, "B_day": "", "dt": dt,
         "up7": bd.get("up7"), "dn7": bd.get("dn7"), "avg_drop": None, "all_down": None,
         "drop_ratio": None, "dt_ratio": None, "panic": False}
    rs = {}
    try:
        rs = realtime(["sh000001", "sz399001", "sz399006", "sh000688"])
    except Exception:
        pass
    if len(rs) == 4:
        chgs = [v.get("chg") or 0.0 for v in rs.values()]
        avg_drop = -sum(chgs) / 4.0
        all_down = all(c <= -0.5 for c in chgs)
        A, A_pts = _market_a_detail()
        try:
            ks = kline("sh000001", 20)
        except Exception:
            ks = []
        prev_dates = [b[0] for b in ks if b[0] < today][-10:]
        hist = state.setdefault("dt_hist", {})
        for day in prev_dates:
            if day not in hist:
                try:
                    hist[day] = _limit_down_count(day.replace("-", ""))
                except Exception:
                    pass
        bvals = [hist[d] for d in prev_dates if isinstance(hist.get(d), (int, float))]
        B = max(bvals) if bvals else 0
        B_day = max(prev_dates, key=lambda d: hist[d]) if B and prev_dates else ""
        m.update({
            "A": round(A, 2), "A_days": A_pts, "B": B, "B_day": B_day,
            "avg_drop": round(avg_drop, 2),
            "all_down": bool(all_down),
            "drop_ratio": round(avg_drop / A, 2) if A else None,
            "dt_ratio": round(dt / float(B), 2) if (B and dt is not None) else None,
            "panic": bool(all_down and B > 0 and dt is not None and dt >= 2 * B and avg_drop >= max(1.0, 0.8 * A)),
        })
    state.setdefault("bp_metrics", {})[today] = m
    # 只留最近 20 天
    if len(state["bp_metrics"]) > 20:
        for k in sorted(state["bp_metrics"])[:-20]:
            state["bp_metrics"].pop(k, None)
    return m


def kline_min(code, scale=120, n=300):
    """新浪分钟K线（120分钟等）—— 用于一次性的级别提醒"""
    u = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
         "?symbol=%s&scale=%d&ma=no&datalen=%d" % (code, scale, n))
    raw = http_get(u)
    arr = json.loads(raw) or []
    out = []
    for x in arr:
        out.append((x.get("day", ""), float(x["open"]), float(x["close"]),
                    float(x["high"]), float(x["low"]), float(x.get("volume") or 0)))
    return out


def _ema_list(vals, n):
    k = 2.0 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(out[-1] * (1 - k) + v * k)
    return out


def _reminder_120min(state):
    """一次性提醒：创新药 520700 120分钟调整末端（金叉且不破1.518）
    触发一次后写入 state.once_done，之后不再重复（用户 2027-01-01 要求）。
    """
    out = []
    key = "rem|520700|120min_end"
    if key in (state.get("once_done") or []):
        return out
    try:
        bars = kline_min("sh520700", 120, 300)
        if len(bars) < 40:
            return out
        closes = [b[2] for b in bars]
        e12, e26 = _ema_list(closes, 12), _ema_list(closes, 26)
        dif = [a - b for a, b in zip(e12, e26)]
        dea = _ema_list(dif, 9)
        cross = dif[-1] > dea[-1] and dif[-2] <= dea[-2]
        px = closes[-1]
        if cross and px >= 1.518:
            state.setdefault("once_done", []).append(key)
            out.append(("⏰ **120分钟调整末端提醒（创新药 520700）**\nDIF **%.4f** 上穿 DEA **%.4f**（120分钟金叉），现价 **%.3f** ≥ 1.518（前低未破）\n"
                        "> 一次性提醒：发过这次后自动移除，不再重复。" % (dif[-1], dea[-1], px),
                        key, "rem|chao120"))
    except Exception:
        pass
    return out


def _buy_points(state):
    """曲线超哥两个买点（2026-12-30 视频）→ 盘中播报
    ① 恐慌性买点：四指数同步中阴 + 跌停家数 ≥ 前 10 日最高 ×2（B 成倍）+ 当日跌幅 ≥ A 的 0.8 倍
    ② 确认性买点（14:30 后判）：
         (a) 昨日恐慌 → 今日中阳反包昨阴
         (b) 连阴（小阴小阳、≥2 根阴线）→ 今日中阳过掉前 2-3 根阴线实体
    """
    out = []
    today = datetime.datetime.now(BJ).date().isoformat()
    m = _bp_metrics(state)
    if m.get("panic"):
        k = "bp|panic|" + today
        if k not in state["fired"]:
            state["fired"].append(k)
            state["bp_last_panic"] = today
            out.append(("🩸 **【恐慌性买点·曲线超哥】**\n四指数同步中阴：均值 **-%.2f%%**｜跌停 **%d** 家（前10日最高 %d 家，×%.1f）\n"
                        "A（前10日前三跌幅均值）%.2f%% → 今日 %.2f%%\n"
                        "> 左侧买点：**小仓试、分批**；没买到的等次日中阳反包 = 确认性买点"
                        % (m['avg_drop'], m['dt'] or 0, m['B'] or 0, m['dt_ratio'] or 0,
                           m['A'] or 0, m['avg_drop'] or 0), k, "bp|panic"))
    hm = datetime.datetime.now(BJ).strftime("%H:%M")
    if hm >= "14:30":
        try:
            ks = kline("sh000001", 12)
            if len(ks) >= 5 and ks[-1][0] == today:
                bar, prev = ks[-1], ks[-2]
                chg = (bar[2] / prev[2] - 1) * 100
                case1 = bool(state.get("bp_last_panic") == prev[0] and chg >= 1.0 and bar[2] > prev[1])
                p3 = ks[-4:-1]
                p3chg = [(ks[i][2] / ks[i - 1][2] - 1) * 100 for i in range(len(ks) - 4, len(ks) - 1)]
                small = all(abs(x) <= 1.2 for x in p3chg)
                downs = sum(1 for x in p3chg if x < 0) >= 2
                top = max(max(b[1], b[2]) for b in p3) if p3 else 0
                case2 = bool(small and downs and chg >= 1.0 and bar[2] > top)
                if case1 or case2:
                    k = "bp|confirm|" + today
                    if k not in state["fired"]:
                        state["fired"].append(k)
                        why = "昨日恐慌性买点后，今日中阳反包昨阴" if case1 else "连阴后中阳线过掉前 2–3 根阴线"
                        out.append(("✅ **【确认性买点·曲线超哥】**\n上证 **%+.2f%%**（%.2f）｜%s\n"
                                    "> 右侧确认：可按计划进；已按恐慌性买点试过的，这里可加" % (chg, bar[2], why), k, "bp|confirm"))
        except Exception:
            pass
    return out


def bp_status_line(state=None):
    """每天 14:50 的「买点监测」：算法 + A/B 明细 + 今日数据 + 结论"""
    try:
        st = state if state is not None else load_state()
    except Exception:
        return ""
    today = datetime.datetime.now(BJ).date().isoformat()
    m = (st.get("bp_metrics") or {}).get(today)
    if not m:
        return ""
    p = "✅已到" if m.get("panic") else "未到"
    c = "✅已到" if ("bp|confirm|" + today) in (st.get("fired") or []) else "未到"
    a_days = m.get("A_days") or []
    a_txt = "、".join("%s %.1f%%" % (str(d)[5:], pct) for d, pct in a_days) if a_days else "—"
    a_txt = a_txt.replace("、", " / ")
    dt_txt = ""
    if m.get("dt") is not None:
        dt_txt = "跌停 **%s** 家" % m["dt"]
        if m.get("B"):
            dt_txt += " / 前10日最高 **%s** 家" % m["B"]
            if m.get("dt_ratio") is not None:
                dt_txt += "（%.1f×）" % m["dt_ratio"]
    B_txt = "B = **%s** 家" % (m.get("B") if m.get("B") is not None else "?")
    if m.get("B_day"):
        B_txt += "（%s）" % str(m["B_day"])[5:]
    return "\n".join([
        "**🧪 买点监测（超哥两个买点）**",
        "算法：A=近10日四大指数**日均跌幅**最大3天的均值；B=近10日**跌停家数最多**那天；"
        "恐慌性=四指数同步中阴 + 跌停≥2×B + 今日均跌≥max(1%,0.8×A)；"
        "确认性=恐慌次日中阳反包 或 连阴后中阳过前2–3根阴线",
        "- 今日：四指数均跌 **%+.2f%%**｜%s｜%s｜A = **%.2f%%**（%s）" % (
            m.get("avg_drop") or 0, dt_txt, B_txt, m.get("A") or 0, a_txt),
        "- 结论：恐慌性 **%s** ｜ 确认性 **%s**" % (p, c),
    ])


def build_monitor():
    """盘中监控（2026-12-29 用户意见大瘦身）
    只保留：策略池个股「关键位触发 + B 类信号」+ 曲线超哥恐慌性买点。
    不再推：大盘/市场状态、龙头异动、分钟级脉冲、银行券商宁德、板块效应、缺口、国家队、量能分档、小盘。
    """
    state = load_state()
    rt = realtime([i["code"] for i in POOL])
    alerts = []
    _MODE = market_mode()
    alerts.extend(_buy_points(state))
    alerts.extend(_reminder_120min(state))
    alerts.extend(_index_panic_alert(state))
    for item in POOL:
        if item.get("long_term") or item.get("skip_alert"):
            continue
        code, name = item["code"], item["name"]
        r = rt.get(code)
        if not r:
            continue
        # 1) 关键位（2026-12-29：同一次只执行最新一档；与 fast 共用 fired 键防重复）
        _lv_hits = []
        for lv in item.get("levels", []):
            _px = level_price(code, lv)
            if not _px:
                continue
            lv2 = dict(lv, _px=_px)
            key = "lv|%s|%s|%.4f" % (code, lv["type"], _px)
            st, fired = level_status(r["price"], lv2)
            _mp = r.get("prev")
            if fired and _mp:
                if lv["type"] == "down" and _mp < _px:
                    fired = False
                if lv["type"] == "up" and _mp >= _px:
                    fired = False
            if fired and key not in state["fired"]:
                state["fired"].append(key)
                _lv_hits.append((lv, _px))
        _ups = [x for x in _lv_hits if x[0]["type"] == "up"]
        _dns = [x for x in _lv_hits if x[0]["type"] == "down"]
        for _lv, _px in ([max(_ups, key=lambda x: x[1])] if _ups else []) + ([min(_dns, key=lambda x: x[1])] if _dns else []):
            alerts.append(("🔴 <font color=\"red\">**【%s】现价 %.3f %s关键位 %.3f**</font>\n**动作：%s**（%s【%s】）" % (
                name, r["price"], "跌破" if _lv["type"] == "down" else "上破",
                _px, _lv["desc"], _lv.get("note", ""), _lv.get("ref", "")),
                "lv|%s|%s|%.4f" % (code, _lv["type"], _px), "%s|level|%s" % (code, _lv["type"])))
        # 2) 日线信号（盘中动态K线）——昨天已出现过的同信号不重复报
        try:
            _ks = kline(code)
            sg = signals(_ks)
            _prev_hits = set()
            if len(_ks) > 2:
                _psg = signals(_ks[:-1])
                if _psg:
                    _prev_hits = {n for n, _ in _psg["hits"]}
        except Exception:
            sg = None
            _prev_hits = set()
        if sg and sg["hits"]:
            for no, desc in sg["hits"]:
                if no.startswith("S"):
                    continue          # 2026-12-29：卖点统一按卡片价位（config levels）提示，不再用旧 S 编号
                if no in _prev_hits:
                    continue
                key = "%s|sig|%s|%s" % (code, no, sg["date"])
                if key in state["fired"]:
                    continue
                state["fired"].append(key)
                act = "买入信号" if no.startswith("B") else "卖出信号"
                if no.startswith("B"):
                    _mm, _mdet = _MODE[0], _MODE[1]
                    if _mm == "rebound":
                        act += ("（**情绪反扑模式：空头排列不做限制**——连续大跌后本来就是空头，等排列就错过。"
                                "但这是**反弹交易不是趋势交易**：试仓 1/3，目标反抽 5 日线/前高，"
                                "**跌破今日低点立刻走，不恋战**）")
                    elif _mm == "strong":
                        act += "（趋势级强势：可执行，试仓 1/3，跌破今日低点止损）" if sg["kong"] else "（趋势级强势，可执行）"
                    elif _mm == "weak":
                        act += "（大盘弱势：只观察，不执行）"
                    elif sg["kong"]:
                        _rs, _rsd = reverse_strong(code)
                        if _rs:
                            act += ("（**反趋势特例：%s** —— 指数空头但它逆势走强，属主线级别的例外，"
                                    "**不受空头排列限制**：试仓 1/3-1/2，收盘破 5 日线即走）" % _rsd)
                        else:
                            act += "（空头排列，只观察，以尾盘确认为准；放量站上关键位再试仓 1/3）"
                _vpt, _vph = vp_tag(r)
                _vy = vs_yesterday(code, r)
                _vytxt = ""
                if _vy is not None:
                    _vytxt = "｜较昨同期 **%+.0f%%**（%s）" % (_vy, "放量" if _vy >= 0 else "缩量")
                if _vpt:
                    _vpline = "\n> 量价：**%s**（量比 %.2f）%s——%s" % (_vpt, r.get("vr", 0), _vytxt, _vph)
                elif _vytxt:
                    _vpline = "\n> 量能：%s" % _vytxt.lstrip("｜")
                else:
                    _vpline = ""
                alerts.append(("🔴 <font color=\"red\">**【%s】触发%s【%s %s】**</font>\n现价 %.3f（%+.2f%%）%s" % (
                    name, act, no, desc, r["price"], r["chg"], _vpline), key, "%s|sig" % code))
    save_state(state)
    if not alerts:
        print("无新触发")
        return None
    final = [a[0] for a in alerts]
    t = datetime.datetime.now(BJ).strftime("%H:%M")
    _bdline = ""
    try:
        _bd = breadth()
        _hl = []
        if _bd.get("zt") is not None or _bd.get("dt") is not None:
            _hl.append("涨停 %s 家 / 跌停 %s 家" % (_bd.get("zt", "?"), _bd.get("dt", "?")))
        if _bd.get("up7") is not None or _bd.get("dn7") is not None:
            _hl.append("涨超7%% %s 家 / 跌超7%% %s 家" % (_bd.get("up7", "?"), _bd.get("dn7", "?")))
        _bdline = " ｜ ".join(_hl)
    except Exception:
        _bdline = ""
    _head = "## 触发告警 %s（信号提示，操作以 14:50 尾盘定局为准）\n\n" % t
    if _bdline:
        _head += "**" + _bdline + "**\n\n"
    return _head + "\n\n---\n\n".join(final)


# ---------------- 入口 ----------------
if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "intraday"
    # P1 防限流：随机抖动 0~20s，避开与其它任务的整点碰撞
    # fast 模式（每分钟）不抖：白等会直接把间隔吃掉
    if mode != "fast":
        time.sleep(random.uniform(0, 20))
    now = datetime.datetime.now(BJ).strftime("%m-%d %H:%M")
    try:
        if not is_trading_day():
            print("[%s] 今日休市（行情时间戳不是今天），静默退出" % now)
            sys.exit(0)
        if not in_window(mode):
            print("[%s] 非有效时段，静默退出防误报（mode=%s）" % (now, mode))
            sys.exit(0)
        # 配置自检：POOL 为空 = Secret 没读到，监控形同虚设，必须让它红
        if not POOL:
            print("[FATAL] POOL 为空：GitHub Secret CONFIG_JSON 可能读取失败，监控已失效")
            push("【系统异常·监控已失效】" + now,
                 "**POOL 为空**：读不到策略池配置。\n\n多半是 Secret `CONFIG_JSON` 缺失或失效。\n在恢复之前，**所有告警都不会触发**。")
            sys.exit(1)
        if mode == "morning":
            push("【今日盯防】" + now, build_morning())
        elif mode == "fast":
            _c = build_fast()
            if _c:
                push("【触发告警】" + now, _c)
            else:
                print("[%s] fast 无触发" % now)
        elif mode == "intraday":
            hm = datetime.datetime.now(BJ).strftime("%H:%M")
            st_i = load_state()
            du = st_i.get("defer_until")
            if du:
                try:
                    ddt = datetime.datetime.fromisoformat(du)
                    if ddt.tzinfo is None:
                        ddt = ddt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                    if datetime.datetime.now(BJ) < ddt and ddt.date() == datetime.datetime.now(BJ).date():
                        print("[%s] 本班对策已顺延至 %s（此前有提前告警），静默" % (hm, ddt.strftime("%H:%M")))
                        sys.exit(0)
                except Exception:
                    pass
            _ci = build_intraday(now)
            # 2026-12-08 修：板块块只是"锦上添花"，不能因为它挂了把整班判成失败。
            # 12-07 那次 push 已经成功发出去了，后面 mainline_block 抛异常 → exit 1 → 三封红色告警邮件。
            # 用户看到的是"又报错了"，但其实推送是好的。这里兜住：拿不到就退化成空。
            try:
                _sb = mainline_block() or sector_block()   # 优先给"主线"，取不到退回板块列表
            except Exception as _e:
                print("[warn] 板块块取数失败，跳过：%s" % type(_e).__name__)
                _sb = []
            if _sb:
                _ci += "\n" + "\n".join(_sb)
            push("【策略池对策】" + now, _ci)
        elif mode == "close":
            if datetime.datetime.now(BJ).weekday() == 4:      # 周五 → 周复盘
                _c = build_week()
                push("【本周复盘】" + now, _c)
                save_archive("周复盘", _c)
            else:
                _c = build_close()
                _sb = sector_simple_block()
                if _sb:
                    _c += "\n" + "\n".join(_sb)
                _c += "\n> 盘中触发买/卖信号会自动推送告警"
                push("【收盘复盘】" + now, _c)
                save_archive("日复盘", _c)
        elif mode == "monitor":
            hm = datetime.datetime.now(BJ).strftime("%H:%M")
            if "09:25" <= hm <= "09:36":
                print("[%s] 早盘盯防窗口（09:25-09:36）告警静默，避免与盯防连发" % hm)
                sys.exit(0)
            st_m = load_state()
            du = st_m.get("defer_until")
            # 自愈：顺延时间已过 / 不是今天 → 清掉，避免残留吞告警
            if du:
                try:
                    _dd = datetime.datetime.fromisoformat(du)
                    if _dd.tzinfo is None:
                        _dd = _dd.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                    if _dd <= datetime.datetime.now(BJ) or _dd.date() != datetime.datetime.now(BJ).date():
                        st_m.pop("defer_until", None)
                        st_m.pop("deferred_pushed", None)
                        save_state(st_m)
                        du = None
                except Exception:
                    st_m.pop("defer_until", None)
                    save_state(st_m)
                    du = None
            if du:
                try:
                    ddt = datetime.datetime.fromisoformat(du)
                    if ddt.tzinfo is None:
                        ddt = ddt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                    if ddt.date() == datetime.datetime.now(BJ).date():
                        if datetime.datetime.now(BJ) < ddt:
                            # 2026-10-26 用户明确：只防重复，不是不让推！
                            # 顺延期只影响"对策补推"，**告警照常走去重逻辑（按幅度）**
                            print("[%s] 对策顺延至 %s（告警不受影响，仍按幅度去重后推送）" % (hm, ddt.strftime("%H:%M")))
                        if not st_m.get("deferred_pushed"):
                            push("【策略池对策·顺延】" + now, build_intraday("顺延 %s" % ddt.strftime("%H:%M")))
                            st_m["deferred_pushed"] = True
                            save_state(st_m)
                            print("顺延对策已推")
                            sys.exit(0)
                except Exception:
                    pass
            content = build_monitor()
            if content:
                la = st_m.get("last_push_ts") or st_m.get("last_alert_ts")
                if la:
                    try:
                        _la = datetime.datetime.fromisoformat(la)
                        if _la.tzinfo is None:
                            _la = _la.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                        _gap = (datetime.datetime.now(BJ) - _la).total_seconds()
                        # 2026-10-26 用户明确：只防重复，不拦新信息。
                        # 20 分钟冷却会吞掉真实异动 → 缩到 3 分钟（只防同一波重复推）
                        if _gap < 180:
                            print("[%s] 距上次播报 %d 秒（<3 分钟），同一波静默" % (hm, int(_gap)))
                            sys.exit(0)
                    except Exception:
                        pass
                push("【触发告警】" + now, content)
                st_m = load_state()
                st_m["last_alert_ts"] = datetime.datetime.now(BJ).isoformat()
                _now = datetime.datetime.now(BJ)
                # 2026-10-26 用户要求：整点对策（10:30/14:00/14:50）**一律必推，不再顺延**
                # 原"提前告警 → 顺延对策"规则取消（曾导致 10:30 对策被吞）
                save_state(st_m)
        else:
            print("未知模式:", mode)
    except Exception:
        import traceback
        err = traceback.format_exc()
        print(err)
        # 2026-11-25 加：日志对 public 仓库静音后，出错看不到原因。
        # 这里把 traceback 单独写进 state/last_error.txt，我在本地拉下来看。
        try:
            if os.environ.get("GH_TOKEN"):
                _gh_call("PUT", ("【%s mode=%s】\n%s" % (now, mode, err[-3000:])).encode("utf-8"),
                         path="state/last_error.txt")
        except Exception:
            pass
        push("【系统异常】" + now, "监控脚本出错：\n\n```\n" + err[-800:] + "\n```")
        raise
