# -*- coding: utf-8 -*-
"""东方财富行情数据层

接口均为公开接口，无需 token：
- 全市场快照(按涨幅排序翻页): push2.eastmoney.com/api/qt/clist
- 日K线: push2his.eastmoney.com/api/qt/stock/kline
- 板块行情: 同 clist 接口换 fs 参数
- 交易日历: 用沪深300日K的最后交易日推断
"""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# 统一北京时间（云端 Actions 服务器为 UTC）
CN_TZ = timezone(timedelta(hours=8))


def now_cn():
    return datetime.now(CN_TZ)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}

# clist 字段: f2最新价 f3涨跌幅 f8换手率 f10量比 f12代码 f14名称 f15最高 f16最低 f17今开
# f18昨收 f20总市值 f21流通市值 f22涨速 f26上市日期 f62主力净流入 f100所属板块 f128领涨股
CLIST_FIELDS = "f2,f3,f8,f10,f12,f14,f15,f16,f17,f18,f20,f21,f26,f62,f100,f128"

# 全部A股（沪深京）
FS_ASHARE = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
# 沪深A股（剔北交所——小市值策略标的池，北证无回测数据源覆盖）
FS_ASHARE_EXBJ = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
# 概念/行业板块
FS_BOARD = "m:90+t:2,m:90+t:1"

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
HISTORY_DIR = DATA_DIR / "history"

# 行情域名容错：push2 有时直接断连，失败时切换 push2delay（延迟15秒，对分析无影响）
# push2his 同样偶发断连，切换 push2his 前多做几次重试


def _get(url, params, retries=4, timeout=15):
    """带重试的 GET，返回 JSON 的 data 部分，失败返回 None"""
    # 域名容错：push2/push2his 在部分网络环境下会被直接断连，
    # push2delay（延迟15秒，对收盘后分析无影响）在各环境均稳定
    urls = [url]
    for host in ("push2.eastmoney.com", "push2his.eastmoney.com"):
        if host in url:
            urls.append(url.replace(host, "push2delay.eastmoney.com"))
    for i in range(retries):
        for u in urls:
            try:
                r = SESSION.get(u, params=params, timeout=timeout)
                r.raise_for_status()
                js = r.json()
                if js.get("rc") == 0 and js.get("data") is not None:
                    return js["data"]
                return js.get("data")  # rc!=0 可能是空数据（如非交易日）
            except (requests.RequestException, ValueError):
                continue
        time.sleep(2 * (i + 1))
    print(f"[datasource] 请求失败: {url}")
    return None


def fetch_top_gainers(pages=4, page_size=100, keep_raw=False):
    """拉取全市场按涨幅降序的前 N 页股票快照（含实时行情字段）。

    keep_raw=True 时额外返回原始响应（存档用，含全部原始字段——
    字段口径变化后历史数据仍可重算）。
    """
    stocks, raw_pages = [], []
    for pn in range(1, pages + 1):
        data = _get(
            "https://push2.eastmoney.com/api/qt/clist/get",
            {
                "pn": pn, "pz": page_size, "po": 1, "np": 1,
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": 2, "invt": 2, "fid": "f3", "fs": FS_ASHARE,
                "fields": CLIST_FIELDS,
            },
        )
        if not data or not data.get("diff"):
            break
        stocks.extend(data["diff"])
        if keep_raw:
            raw_pages.append(data)
    normalized = [_normalize_stock(s) for s in stocks if _normalize_stock(s)]
    # 结构漂移检测：关键字段大面积缺失说明东财改了字段名——
    # 静默置0会让候选池悄悄消失，必须显式告警
    _check_field_drift(normalized, stocks)
    return (normalized, raw_pages) if keep_raw else normalized


def _check_field_drift(normalized, raw_stocks):
    """检测关键字段是否大面积缺失（数据源结构漂移的信号）"""
    if not normalized:
        return
    n = len(normalized)
    zero_turnover = sum(1 for s in normalized if s["turnover"] == 0.0)
    zero_inflow = sum(1 for s in normalized if s["main_inflow"] == 0.0)
    # 涨幅榜前400只的换手率不可能大面积为0；主力净流入恰好为0也罕见
    if zero_turnover > n * 0.5:
        print(f"[datasource] ⚠️ 数据漂移警告: {zero_turnover}/{n} 只换手率为0，"
              f"东财可能已修改f8字段口径，请人工核对！")
    if zero_inflow > n * 0.9:
        print(f"[datasource] ⚠️ 数据漂移警告: {zero_inflow}/{n} 只主力净流入为0，"
              f"东财可能已修改f62字段口径，请人工核对！")


def _fetch_clist_pages(fs, fid, po, max_pages, page_size=100, fields=None):
    """clist 翻页通用实现：按 fid 排序拉取，返回 normalize 后的快照列表（失败返回 []）"""
    out = []
    for pn in range(1, max_pages + 1):
        data = _get(
            "https://push2.eastmoney.com/api/qt/clist/get",
            {
                "pn": pn, "pz": page_size, "po": po, "np": 1,
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": 2, "invt": 2, "fid": fid, "fs": fs,
                "fields": fields or CLIST_FIELDS,
            },
        )
        if not data or not data.get("diff"):
            break
        out.extend(_normalize_stock(s) for s in data["diff"] if _normalize_stock(s))
        if len(data["diff"]) < page_size:
            break
    return out


def fetch_smallest_caps(max_count=30, max_pages=15):
    """按流通市值升序的快照（小市值策略实盘选股）。

    po=0 升序时长期停牌/退市整理股（f2/f21 为 '-'）排在最前（实测约450只），
    已被 _normalize_stock 过滤；ST 股密集在市值最底部，多拉 max_count 只
    给上层过滤函数留挑选余量。
    """
    stocks = _fetch_clist_pages(FS_ASHARE_EXBJ, "f21", 0, max_pages)
    return stocks[:max_count]


def fetch_market_caps(max_pages=80):
    """全市场快照（小市值回测的股本映射）：流通股本 = 流通市值/现价。

    返回 [{code,name,price,mktcap,shares,list_date}]。停牌/退市整理股
    （无 f2/f21）无法算股本，直接剔除——它们的历史K线即便存在也不该被
    小市值策略选中（略降幸存者偏差方向的乐观性）。
    """
    out = []
    for s in _fetch_clist_pages(FS_ASHARE_EXBJ, "f3", 1, max_pages):
        if s["price"] > 0 and s["mktcap"] > 0:
            out.append({
                "code": s["code"], "name": s["name"], "price": s["price"],
                "mktcap": s["mktcap"], "shares": s["mktcap"] / s["price"],
                "list_date": s.get("list_date"),
            })
    return out


def fetch_snapshot_by_codes(codes):
    """按代码列表拉取实时快照（早间竞价确认用）"""
    secs = []
    for c in codes:
        secid = code_to_secid(c)
        if secid:
            secs.append(secid)
    result = {}
    # 分批，每批50只
    for i in range(0, len(secs), 50):
        batch = ",".join(secs[i:i + 50])
        data = _get(
            "https://push2.eastmoney.com/api/qt/ulist.np/get",
            {
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": 2, "invt": 2, "fields": CLIST_FIELDS,
                "secids": batch,
            },
        )
        if data and data.get("diff"):
            for s in data["diff"]:
                ns = _normalize_stock(s)
                if ns:
                    result[ns["code"]] = ns
    return result


def code_to_secid(code):
    """600xxx -> 1.600xxx (沪)  00xxxx/30xxxx -> 0.00xxxx (深)  8/4开头 -> 0.xxx (北)
    ETF: 51/56/58开头(沪) -> 1.xxx  15/16/18开头(深) -> 0.xxx
    （A股无1开头股票代码，深ETF 15xxxx与股票无歧义）"""
    code = str(code).zfill(6)
    if code[0] == "6":
        return f"1.{code}"
    if code[0] == "5":
        return f"1.{code}"
    if code[0] == "1":
        return f"0.{code}"
    if code[0] in ("0", "3"):
        return f"0.{code}"
    if code[0] in ("8", "4", "9"):
        return f"0.{code}"
    return None


def _normalize_stock(s):
    """统一字段名，过滤停牌(价格为-)的股票"""
    try:
        if s.get("f2") in ("-", None) or s.get("f3") in ("-", None):
            return None
        return {
            "code": str(s["f12"]).zfill(6),
            "name": s.get("f14", ""),
            "price": _f(s.get("f2")),        # 最新/现价
            "pct": _f(s.get("f3")),          # 涨跌幅%
            "high": _f(s.get("f15")),
            "low": _f(s.get("f16")),
            "open": _f(s.get("f17")),
            "pre_close": _f(s.get("f18")),
            "turnover": _f(s.get("f8")),     # 换手率%
            "vol_ratio": _f(s.get("f10")),  # 量比
            "mktcap": _f(s.get("f21")),     # 流通市值(元)
            "main_inflow": _f(s.get("f62")),  # 主力净流入(元)
            "board": s.get("f100") or "",   # 所属板块
            "list_date": s.get("f26"),      # 上市日期 YYYYMMDD（int，小市值次新过滤用）
        }
    except (KeyError, TypeError):
        return None


def _f(v):
    if v in ("-", None, ""):
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ---------- akshare 懒导入 + 新浪源格式转换 ----------
# 2026-11-23 起作为东财源失败的降级兜底（实测 push2/push2his 在部分网络
# 环境被封锁，而 akshare 的 ETF/指数/交易日历可走新浪源取到数据）。
# 懒导入：只有真正降级时才 import（本机 CI 正常走东财时零开销）。
def _ak():
    """懒加载 akshare。失败返回 None（调用方按"无兜底源"处理，不打爆）。"""
    try:
        import akshare as ak
        return ak
    except ImportError:
        print("[datasource] ⚠️ akshare 未安装，新浪源降级不可用")
        return None


def _dstr(d):
    """datetime/date/pd.Timestamp → 'YYYY-MM-DD'；已是字符串则原样。"""
    if hasattr(d, "strftime"):
        return d.strftime("%Y-%m-%d")
    return str(d)[:10]


def _sina_bars_to_contract(df):
    """akshare 新浪K线DataFrame → 项目K线契约 [{date,open,close,high,low}]。
    新浪列: date/open/high/low/close/volume（date 为 datetime.date）。
    转为与 fetch_kline 一致的输出（date 字符串、5字段），供消费方透明替换。
    守卫：跳过 NaN/有限性/非正价行——除权停牌日个别列可能 NaN，静默混入
    会让下游动量/均线算成 nan（rank 排序错乱或崩整个 run，均不可接受）。"""
    import math
    bars = []
    for _, r in df.iterrows():
        try:
            d = _dstr(r["date"])
            o, h, l, c = (float(r["open"]), float(r["high"]),
                          float(r["low"]), float(r["close"]))
            # 任一项非有限数或价格可疑(≤0)即整根跳过（保守，不含异常bar）
            if not all(math.isfinite(v) and v > 0 for v in (o, h, l, c)):
                continue
            if not d or d == "nan":
                continue
            bars.append({"date": d, "open": o, "high": h, "low": l, "close": c})
        except (KeyError, TypeError, ValueError):
            continue
    return bars


def fetch_kline(code, days=120, klt=101):
    """K线（前复权）。klt=101 日K / klt=1 分钟K。

    push2his 日K在部分网络环境会被断连；分钟K在 push2delay 上稳定。
    日K拉取失败时自动降级：拉全天分钟K聚合（days*241根，days<=30时可用）。
    """
    secid = code_to_secid(code)
    if not secid:
        return []
    data = _get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        {
            "secid": secid,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
            "klt": klt, "fqt": 1, "end": "20500101", "lmt": days,
        },
    )
    klines = []
    if data and data.get("klines"):
        for line in data["klines"]:
            p = line.split(",")
            # 日期,开,收,高,低,成交量,成交额
            klines.append({
                "date": p[0], "open": float(p[1]), "close": float(p[2]),
                "high": float(p[3]), "low": float(p[4]),
                "volume": float(p[5]), "amount": float(p[6]),
            })
        return klines

    # 日K失败 → 分钟K聚合降级（仅 klt=101 时）
    if klt == 101 and days <= 30:
        m = fetch_kline(code, days * 241, klt=1)
        if m:
            return _aggregate_daily(m)

    # 东财全链路失败 → akshare 新浪源兜底（ETF/指数/个股，仅日K）。
    # 新浪无秒级分钟K，分钟K（klt=1）不兜底——调用方自行降级。
    if klt == 101:
        return _fetch_kline_sina_fallback(code, days)
    return []


def _symbol_of(code):
    """6位代码 → 新浪 symbol（sh/sz/bj 前缀）。50/51/58开头的基金、股票，
    及指数沿用规则。"""
    c = str(code).zfill(6)
    if c[0] == "6" or c[0] == "5" or c[0] == "9":
        return f"sh{c}"
    if c[0] in ("0", "1", "2", "3"):
        return f"sz{c}"
    return None


def _fetch_kline_sina_fallback(code, days):
    """东财日K失败时用 akshare 新浪源重拉。股票/ETF/指数均可（新浪有全市场
    日K）。返回与 fetch_kline 同契约的 bars，失败返回 []。
    实测坑：新浪 ETF 用 fund_etf_hist_sina（'sh510300'）、个股用
    stock_zh_a_daily（'sz000930'）——不同函数，先按代码类型分发。
    日K数据是无复权原始价（新浪源东财前复权口径有细微差异，看涨跌幅ok、
    看绝对价格有偏差——只在东财不可用时兜底，正常路径不受影响）。"""
    ak = _ak()
    if ak is None:
        return []
    sym = _symbol_of(code)
    if not sym:
        return []
    try:
        # ETF只有沪5开头/深1开头（与 etf.etf_symbol 同判定）；其余（股票0/3/6、
        # 深B 2开头）走股票日K——2开头若误入 fund_etf_hist_sina 会拉错
        if code[0] in ("5", "1"):
            df = ak.fund_etf_hist_sina(symbol=sym)
        else:
            df = ak.stock_zh_a_daily(symbol=sym, adjust="qfq")
        if df is None or len(df) == 0:
            return []
        bars = _sina_bars_to_contract(df)
        # 只保留最近 days 根（新浪返回全历史）
        return bars[-days:] if days > 0 else bars
    except Exception as e:
        print(f"[datasource] akshare新浪降级失败 {code}: {type(e).__name__} {str(e)[:80]}")
        return []


def _aggregate_daily(minute_bars):
    """分钟K聚合成日K"""
    days = {}
    for bar in minute_bars:
        days.setdefault(bar["date"][:10], []).append(bar)
    return [
        {
            "date": d,
            "open": bars[0]["open"], "close": bars[-1]["close"],
            "high": max(b["high"] for b in bars), "low": min(b["low"] for b in bars),
            "volume": sum(b["volume"] for b in bars),
            "amount": sum(b["amount"] for b in bars),
        }
        for d, bars in sorted(days.items())
    ]


def fetch_first_minute(code, date_str=None):
    """某日第一根分钟K（09:31，即开盘后第一分钟的实际成交区间）。

    成交可行性建模用：竞价价只是虚拟撮合价，09:31 分钟K的 open/high/low 才是
    开盘后真实可成交的价格区间。返回 {open,high,low,close} 或 None。
    lmt=241（一整个交易日的分钟K根数）：GitHub 定时任务延迟几分钟是常态，
    窗口只留10根的话 09:31 那根会被挤出窗口——静默丢掉成交可行性校验与
    滑点修正，虚拟盘系统性偏乐观（从不报警的方向，2026-09审计发现）。
    """
    k = fetch_kline(code, days=241, klt=1)
    if not k:
        return None
    target = (date_str or now_cn().strftime("%Y-%m-%d"))
    first = None
    for bar in k:
        if bar["date"].startswith(target):
            if first is None:  # 该日第一根（09:31）
                first = bar
    return first


def is_today_trading_day():
    """判断今天是否交易日（morning 盘前用，日K此时还停留在昨天无法区分）。

    原理：上证指数行情时间戳 f86 在交易日竞价完成后（09:25）会更新为当日；
    非交易日返回的是上一交易日收盘时间。时间戳拉不到时抛异常（fail-loud）：
    拉不到时"视为交易日"是把假日误当交易日跑、旧价入账的乐观方向静默 bug
    （2026-09审计发现）——宁可红掉让告警接管，不猜。
    """
    data = _get(
        "https://push2.eastmoney.com/api/qt/stock/get",
        {"secid": "1.000001", "fields": "f86",
         "ut": "bd1d9ddb04089700cf9c27f6f7426281", "invt": 2, "fltt": 2},
    )
    ts = int((data or {}).get("f86") or 0)
    if ts <= 0:
        raise RuntimeError("无法确认交易日（上证指数f86时间戳拉取失败）")
    quote_day = datetime.fromtimestamp(ts, CN_TZ).strftime("%Y%m%d")
    return quote_day == now_cn().strftime("%Y%m%d")


def get_kline_last_date(index_secid="1.000300"):
    """指数日K最后一根的日期（= 最近一个已收盘的交易日），morning 判断信号过期用"""
    data = _get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        {"secid": index_secid, "fields1": "f1", "fields2": "f51,f53",
         "klt": 101, "fqt": 1, "end": "20500101", "lmt": 5},
    )
    if data and data.get("klines"):
        return data["klines"][-1].split(",")[0]
    return None


def fetch_concept_map(n_boards=40):
    """构建 股票代码→所属热门概念板块名列表 映射（题材聚类用，支持一票多属）。

    做法：拉今日涨幅前 n_boards 个概念板块（m:90 t:3），
    再逐板块拉成分股（按涨幅排序前100只，涨停股必在其中）。
    板块接口失败时返回空 dict，调用方回退到 f100 行业聚类。
    """
    boards = _get(
        "https://push2.eastmoney.com/api/qt/clist/get",
        {
            "pn": 1, "pz": n_boards, "po": 1, "np": 1,
            "ut": "bd1d9ddb04089700cf9c27f6f7426281",
            "fltt": 2, "invt": 2, "fid": "f3", "fs": "m:90+t:3",
            "fields": "f12,f14",
        },
    )
    if not boards or not boards.get("diff"):
        return {}

    concept_map = {}
    for b in boards["diff"]:
        bcode, bname = b.get("f12"), b.get("f14")
        if not bcode:
            continue
        members = _get(
            "https://push2.eastmoney.com/api/qt/clist/get",
            {
                "pn": 1, "pz": 100, "po": 1, "np": 1,
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": 2, "invt": 2, "fid": "f3", "fs": f"b:{bcode}",
                "fields": "f12",
            },
        )
        if not members or not members.get("diff"):
            continue
        for m in members["diff"]:
            code = str(m.get("f12", "")).zfill(6)
            if code:
                concept_map.setdefault(code, []).append(bname)
    return concept_map


def calc_sentiment():
    """市场情绪：昨日涨停股今日的平均涨跌幅（打板体系的赚/亏钱效应核心指标）。

    返回 (平均涨幅%, 板块数)。昨日涨停名单从归档读取；无归档返回 (None, 0)。
    """
    prev = load_prev_limit_ups(1)
    if not prev:
        return None, 0
    last_date = max(prev.keys())
    codes = list(prev[last_date])
    if not codes:
        return None, 0
    snap = fetch_snapshot_by_codes(codes)
    pcts = [s["pct"] for s in snap.values() if s["pct"] is not None]
    if not pcts:
        return None, 0
    return round(sum(pcts) / len(pcts), 2), len(codes)


# ---------- 涨停池（封板质量 + 晋级率） ----------

def fetch_zt_pool(date_str=None):
    """东财涨停池：当日涨停股名单 + 封板质量字段。

    date_str: 'YYYYMMDD'，默认最近交易日（接口只保留约3周历史）。
    返回 [{code,name,price,pct,first_seal(首次封板时间HHMMSS),
           breaks(炸板次数), seal_amount(封单额,元), streak(连板数),
           turnover,ltsz}]；失败返回 []。

    这是打板体系里比"涨幅榜自算涨停"更强的口径——
    直接给出封板时间/炸板次数/封单额（封板质量）和官方连板数。
    """
    if not date_str:
        date_str = get_last_trade_date()
    if not date_str:
        return []  # 连"最近交易日"都无法确认——不猜日期，按缺数据降级
    data = _get(
        "https://push2ex.eastmoney.com/getTopicZTPool",
        {
            "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
            "Pageindex": 0, "pagesize": 1000, "sort": "fbt:asc",
            "date": date_str,
        },
    )
    pool = []
    if data and data.get("pool"):
        for s in data["pool"]:
            pool.append({
                "code": str(s.get("c", "")).zfill(6),
                "name": s.get("n", ""),
                "price": _f(s.get("p")) / 1000 if s.get("p") else 0,
                "pct": _f(s.get("zdp")),
                "first_seal": int(s.get("fbt") or 0),   # 首次封板时间 HHMMSS
                "breaks": int(s.get("zbc") or 0),      # 炸板次数
                "seal_amount": _f(s.get("fund")),      # 封单额（元）
                "streak": int(s.get("lbc") or 1),      # 连板数（官方口径）
                "turnover": _f(s.get("hs")),
                "ltsz": _f(s.get("ltsz")),             # 流通市值
            })
    return pool


def save_zt_archive(pool, date_str=None):
    """涨停池归档到 data/history/YYYYMMDD_zt.json（小文件，长期保留，
    晋级率/连板验证/将来回测都用得上）"""
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    if not date_str:
        date_str = now_cn().strftime("%Y%m%d")
    path = HISTORY_DIR / f"{date_str}_zt.json"
    path.write_text(json.dumps({"date": date_str, "pool": pool}, ensure_ascii=False),
                    encoding="utf-8")
    return path


def load_zt_archive(date_str):
    """读取某日涨停池归档，返回 pool 列表（无归档返回 None）"""
    path = HISTORY_DIR / f"{date_str}_zt.json"
    if not path.exists():
        return None
    try:
        js = json.loads(path.read_text(encoding="utf-8"))
        return js.get("pool")
    except ValueError:
        return None


def calc_promotion_rate(today_pool=None):
    """晋级率：昨日涨停股今日继续涨停的比例（比"昨日涨停今日均涨幅"更前瞻——
    均涨幅为正可能是炸板大跌拉平的假象，晋级率直接反映接力意愿）。

    分母（昨日涨停名单）优先级：昨日涨停池归档 > 接口拉取 > 每日归档。
    返回 (晋级率0~1, 昨日涨停数, 晋级数)；数据不足返回 (None, 0, 0)。
    """
    if today_pool is None:
        today_pool = fetch_zt_pool()
    if not today_pool:
        return None, 0, 0

    prev_date = get_prev_trade_date()
    yesterday_codes = None
    if prev_date:
        ypool = load_zt_archive(prev_date) or fetch_zt_pool(prev_date)
        if ypool:
            yesterday_codes = {s["code"] for s in ypool}
    if yesterday_codes is None:
        prev = load_prev_limit_ups(1)
        if not prev:
            return None, 0, 0
        yesterday_codes = set(next(iter(prev.values())))
    if not yesterday_codes:
        return None, 0, 0

    today_codes = {s["code"] for s in today_pool}
    promoted = len(yesterday_codes & today_codes)
    return round(promoted / len(yesterday_codes), 3), len(yesterday_codes), promoted


# ---------- 龙虎榜（东财datacenter数据中心接口，与push2行情API不同信封） ----------

DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def _get_dc(params, retries=3, timeout=15):
    """datacenter接口请求：返回 result 部分，失败返回 None。

    与 _get 的区别：datacenter 信封是 {code, result, success}（无rc/data）。
    """
    for i in range(retries):
        try:
            r = SESSION.get(DC_URL, params=params, timeout=timeout)
            r.raise_for_status()
            js = r.json()
            if js.get("success") is False:
                return None
            return js.get("result")
        except (requests.RequestException, ValueError):
            time.sleep(2 * (i + 1))
    print(f"[datasource] datacenter请求失败: {params.get('reportName')}")
    return None


def _ltb_date(date_str):
    """龙虎榜日期参数：'YYYY-MM-DD'（默认最近交易日）；无法确认返回 None"""
    if date_str:
        return date_str
    d = get_last_trade_date()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if d else None


def fetch_ltb_pool(date_str=None):
    """东财龙虎榜日榜：当日全部上榜股 + 榜内资金数据。

    返回 {code: {code,name,net_buy,buy_amt,sell_amt,deal_ratio,pct,close,
    turnover,explanation(上榜原因)}}；失败返回 {}。
    上榜股约60-100只/日——净买额/席位是打板次日溢价的核心领先指标。
    """
    date = _ltb_date(date_str)
    if not date:
        return {}  # 无法确认交易日——不猜日期，按缺数据降级
    pool = {}
    page = 1
    while page <= 5:  # 100只/页×5页，覆盖单日全部榜单
        result = _get_dc({
            "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW", "columns": "ALL",
            "filter": f"(TRADE_DATE='{date}')",
            "sortColumns": "BILLBOARD_NET_AMT", "sortTypes": "-1",
            "pageSize": 100, "pageNumber": page,
        })
        rows = (result or {}).get("data") or []
        for r in rows:
            code = str(r.get("SECURITY_CODE", "")).zfill(6)
            pool[code] = {
                "code": code, "name": r.get("SECURITY_NAME_ABBR") or "",
                "net_buy": _f(r.get("BILLBOARD_NET_AMT")),    # 榜内净买额（元）
                "buy_amt": _f(r.get("BILLBOARD_BUY_AMT")),
                "sell_amt": _f(r.get("BILLBOARD_SELL_AMT")),
                "deal_ratio": _f(r.get("DEAL_AMOUNT_RATIO")),  # 榜内成交占当日成交%
                "pct": _f(r.get("CHANGE_RATE")), "close": _f(r.get("CLOSE_PRICE")),
                "turnover": _f(r.get("TURNOVERRATE")),
                "explanation": r.get("EXPLANATION") or "",     # 上榜原因
            }
        pages = (result or {}).get("pages") or 1
        if len(rows) < 100 or page >= pages:
            break
        page += 1
    return pool


def fetch_ltb_seats(code, date_str=None):
    """龙虎榜买卖前5席位明细（按股按日）。

    返回 {buy: [{name,buy,sell,net}], sell: [...]}；失败返回 {}。
    """
    date = _ltb_date(date_str)
    if not date:
        return {}  # 无法确认交易日——不拼 'None' 进 filter（空结果假装有数据）
    out = {}
    for rpt, side in (("RPT_BILLBOARD_DAILYDETAILSBUY", "buy"),
                      ("RPT_BILLBOARD_DAILYDETAILSSELL", "sell")):
        result = _get_dc({
            "reportName": rpt, "columns": "ALL",
            "filter": f'(SECURITY_CODE="{code}")(TRADE_DATE=\'{date}\')',
            "sortColumns": "BUY" if side == "buy" else "SELL",
            "sortTypes": "-1", "pageSize": 10, "pageNumber": 1,
        })
        out[side] = [
            {"name": r.get("OPERATEDEPT_NAME") or "", "buy": _f(r.get("BUY")),
             "sell": _f(r.get("SELL")), "net": _f(r.get("NET"))}
            for r in (result or {}).get("data") or []
        ]
    return out if out.get("buy") or out.get("sell") else {}


def save_ltb_archive(pool, date_str=None):
    """龙虎榜归档到 data/history/YYYYMMDD_ltb.json（长期保留，
    将来回测/分层统计"席位质量溢价"用得上）"""
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    if not date_str:
        date_str = now_cn().strftime("%Y%m%d")
    path = HISTORY_DIR / f"{date_str}_ltb.json"
    path.write_text(json.dumps({"date": date_str, "pool": pool}, ensure_ascii=False),
                    encoding="utf-8")
    return path


def load_ltb_archive(date_str):
    """读取某日龙虎榜归档，返回 pool 字典（无归档返回 None）"""
    path = HISTORY_DIR / f"{date_str}_ltb.json"
    if not path.exists():
        return None
    try:
        js = json.loads(path.read_text(encoding="utf-8"))
        return js.get("pool")
    except ValueError:
        return None


def cleanup_archives(keep_raw_days=10, keep_zt_days=90):
    """归档保留策略：原始数据(*_raw.json)只留最近 keep_raw_days 天（一天上百KB，
    全量保留会让仓库膨胀；10天足够"口径改了能重算"），涨停池/龙虎榜归档留
    keep_zt_days 天。其余归档（YYYYMMDD.json 每日涨停/强势股名单）很小，永久保留。

    返回删除的文件数。
    """
    if not HISTORY_DIR.exists():
        return 0
    today = now_cn().strftime("%Y%m%d")

    def _days_old(name):
        date_part = name.split("_")[0]
        try:
            d0 = datetime.strptime(date_part, "%Y%m%d")
            d1 = datetime.strptime(today, "%Y%m%d")
            return (d1 - d0).days
        except ValueError:
            return 0

    removed = 0
    for f in HISTORY_DIR.glob("*.json"):
        if f.stem.endswith("_raw") and _days_old(f.name) > keep_raw_days:
            f.unlink()
            removed += 1
        elif (f.stem.endswith("_zt") or f.stem.endswith("_ltb")) \
                and _days_old(f.name) > keep_zt_days:
            f.unlink()
            removed += 1
    return removed


def fetch_universe():
    """全市场A股代码清单（回测用）：返回 [(code, secid)]，按代码排序。

    注意：clist 只返回当前存续股票——2019年以来退市的股票不在其中，
    回测存在幸存者偏差（退市股多为问题股，会使结果略偏乐观，需在报告中披露）。
    """
    out = []
    for pn in range(1, 80):
        data = _get(
            "https://push2.eastmoney.com/api/qt/clist/get",
            {
                "pn": pn, "pz": 100, "po": 1, "np": 1,
                "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                "fltt": 2, "invt": 2, "fid": "f12", "fs": FS_ASHARE,
                "fields": "f12",
            },
        )
        if not data or not data.get("diff"):
            break
        for s in data["diff"]:
            code = str(s.get("f12", "")).zfill(6)
            secid = code_to_secid(code)
            if secid:
                out.append((code, secid))
        if len(data["diff"]) < 100:
            break
    return sorted(set(out))


def fetch_boards():
    """行业+概念板块行情，返回按涨幅排序的板块列表"""
    data = _get(
        "https://push2.eastmoney.com/api/qt/clist/get",
        {
            "pn": 1, "pz": 100, "po": 1, "np": 1,
            "ut": "bd1d9ddb04089700cf9c27f6f7426281",
            "fltt": 2, "invt": 2, "fid": "f3", "fs": FS_BOARD,
            "fields": "f2,f3,f8,f12,f14,f104,f105,f128",
        },
    )
    boards = []
    if data and data.get("diff"):
        for b in data["diff"]:
            boards.append({
                "code": b.get("f12"), "name": b.get("f14", ""),
                "pct": _f(b.get("f3")),
                "up_count": b.get("f104", 0),    # 上涨家数
                "down_count": b.get("f105", 0),  # 下跌家数
                "leader": b.get("f128") or "",   # 领涨股
            })
    return boards


def _index_recent_dates(n=5):
    """沪深300日K最近n个交易日（YYYYMMDD列表），失败返回 []"""
    data = _get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        {
            "secid": "1.000300", "fields1": "f1", "fields2": "f51,f53",
            "klt": 101, "fqt": 1, "end": "20500101", "lmt": n,
        },
    )
    if data and data.get("klines"):
        return [k.split(",")[0].replace("-", "") for k in data["klines"]]
    return []


def get_last_trade_date():
    """最近一个已收盘交易日，返回 YYYYMMDD 字符串；失败返回 None。

    主源：沪深300指数日K最后一根（收盘后含当日）。拉不到时返回 None 是
    fail-loud——调用方（evening/lowfreq）对 None 必须 raise，不能拿"今天"
    当默认（假日接口超时会把假日当交易日照跑旧价入账，2026-09审计）。

    兜底源（2026-11-23 起，东财 push2his 封锁时救链路）：akshare 新浪
    交易日历。时态语义必须与东财分支一致——不能返回"昨天"就把"交易日"
    静默当假日跳过（那样账本冻结、真空洞覆盖下跌日时纸面偏乐观）。
    正确语义：今天若是交易日 → 今天（晚间19:10已收盘）；今天非交易日 →
    昨日交易日。新浪日历含未来排期，用"今天是否恰在日历中"判断。"""
    dates = _index_recent_dates()
    if dates:
        return dates[-1]

    ak_dates = _sina_trade_dates()
    if not ak_dates:
        return None
    today = now_cn().strftime("%Y-%m-%d")
    if today in ak_dates:
        return today.replace("-", "")        # 今天是交易日 → 今天
    past = [d for d in ak_dates if d < today]
    return past[-1].replace("-", "") if past else None


def get_prev_trade_date():
    """最近一个已收盘交易日的前一个交易日（YYYYMMDD），失败返回 None。

    用于晋级率的分母（昨日涨停名单）。
    """
    dates = _index_recent_dates()
    if len(dates) >= 2:
        return dates[-2]
    # 指数日K兜底（同上）：语义 = "最近已收盘交易日"再往前一格。
    ak_dates = _sina_trade_dates()
    if not ak_dates:
        return None
    today = now_cn().strftime("%Y-%m-%d")
    last = today if today in ak_dates else (
        [d for d in ak_dates if d < today] or [None])[-1]
    if last is None:
        return None
    idx = ak_dates.index(last)
    if idx >= 1:
        return ak_dates[idx - 1].replace("-", "")  # last 的前一个交易日
    return None


def _sina_trade_dates():
    """akshare 新浪交易日历（全量，含未来排期）。返回升序 'YYYY-MM-DD' 列表；
    失败返回 []。独立数据源（非东财推断），东财不可用时是本函数备援。

    ⚠️ 调用方不能用它直接当"最近已收盘交易日"——它是全年预排含未来。
    由 get_last_trade_date 做时态语义决策（今天是否交易日 → 返回今天或昨日）。"""
    ak = _ak()
    if ak is None:
        return []
    try:
        df = ak.tool_trade_date_hist_sina()
        if df is None or len(df) == 0:
            return []
        return [d for d in (_dstr(x) for x in df["trade_date"]) if d]
    except Exception as e:
        print(f"[datasource] akshare交易日历降级失败: {type(e).__name__} {str(e)[:80]}")
        return []


# ---------- 每日归档（用于自算连板数） ----------

def save_daily_archive(stocks, raw_pages=None):
    """把当日涨停/强势股归档到 data/history/YYYYMMDD.json

    raw_pages: fetch_top_gainers(keep_raw=True) 的原始响应。
    原始数据原样存档（一天几十KB）——归一化口径变了之后，
    历史数据仍可基于原始归档重算，这是"口径改了还能重算"的唯一依据。
    """
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    date_str = now_cn().strftime("%Y%m%d")
    limit_up = [s for s in stocks if is_limit_up(s)]
    archive = {
        "date": date_str,
        "limit_up": [
            {"code": s["code"], "name": s["name"], "pct": s["pct"],
             "price": s["price"], "board": s["board"], "turnover": s["turnover"]}
            for s in limit_up
        ],
        "top": [
            {"code": s["code"], "name": s["name"], "pct": s["pct"],
             "board": s["board"], "turnover": s["turnover"], "vol_ratio": s["vol_ratio"],
             "main_inflow": s["main_inflow"], "price": s["price"],
             "high": s["high"], "pre_close": s["pre_close"]}
            for s in stocks[:100]
        ],
    }
    path = HISTORY_DIR / f"{date_str}.json"
    path.write_text(json.dumps(archive, ensure_ascii=False, indent=1), encoding="utf-8")
    # 原始数据归档（独立文件，永不参与读取逻辑，只为将来重算保留）
    if raw_pages:
        raw_path = HISTORY_DIR / f"{date_str}_raw.json"
        raw_path.write_text(json.dumps(raw_pages, ensure_ascii=False), encoding="utf-8")
    return limit_up


def load_prev_limit_ups(n_days=10):
    """读取今天之前最近 n 个交易日的涨停归档，返回 {date: {code}}

    n_days 语义 = 排除今天后的归档天数（今天的不算——晚间运行时当日涨停已在内存里）
    """
    result = {}
    if not HISTORY_DIR.exists():
        return result
    today = now_cn().strftime("%Y%m%d")
    for f in sorted(HISTORY_DIR.glob("*.json"), reverse=True):
        if f.stem.endswith(("_raw", "_zt", "_ltb")):
            continue  # 原始/涨停池/龙虎榜归档（无 limit_up 字段），
            # 排序在同名 .json 之前——不跳过会用空集合耗尽 n_days 预算，
            # 晋级率恒 None、情绪闸门永远"不判"（2026-09-07 起实发）
        if len(result) >= n_days:
            break
        try:
            js = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(js, dict) or js.get("date") == today:
                continue
            result[js["date"]] = {s["code"] for s in js.get("limit_up", [])}
        except (ValueError, KeyError):
            continue
    return result


def calc_streak_codes(today_limit_ups, prev_archives):
    """计算连板数: 今天涨停且昨日也涨停 -> 2板及以上"""
    dates = sorted(prev_archives.keys(), reverse=True)
    streak = {}
    for s in today_limit_ups:
        code = s["code"]
        n = 1
        # 沿日期往前数连续涨停
        for d in dates:
            if code in prev_archives[d]:
                n += 1
            else:
                break
        streak[code] = n
    return streak


def verify_streaks(today_limit_ups, streak_map):
    """用日K线校验连板数，防止归档缺失虚增（如某天Actions挂了没归档）。

    只校验归档算出 ≥2 板的票（通常几只，请求量小）。
    K线拉取失败时保留归档结果（宁可多看一眼，不能没数据）。
    """
    verified = dict(streak_map)
    for s in today_limit_ups:
        code = s["code"]
        if streak_map.get(code, 1) < 2:
            continue
        k = fetch_kline(code, 30)
        if not k or len(k) < 2:
            continue  # K线不可用，信任归档
        # 从昨天（倒数第二根）往前数连续涨停日，今天本身已确认涨停
        n = 1
        i = len(k) - 2
        while i >= 1:
            prev_close = k[i - 1]["close"]
            bar = k[i]
            if prev_close <= 0:
                break
            pct = (bar["close"] - prev_close) / prev_close * 100
            fake = {"code": code}
            if pct >= limit_up_pct(fake) - 0.2 and bar["close"] >= bar["high"] - 0.01:
                n += 1
                i -= 1
            else:
                break
        if n != streak_map[code]:
            print(f"[datasource] 连板校验修正 {s['name']}({code}): "
                  f"归档{streak_map[code]}板 -> K线{n}板")
        verified[code] = n
    return verified


def limit_up_pct(stock):
    """涨停幅度：主板10%，创业板/科创板20%，北交所30%（ST按5%简化不处理，通过名称过滤ST）"""
    code = stock["code"]
    if code[0] in ("8", "4", "9"):
        return 30.0
    if code[0] == "3" or code[:3] == "688":
        return 20.0
    return 10.0


def is_limit_up(stock):
    """涨幅达到涨停幅度且收盘价=最高价（收盘未打开）"""
    if stock["pct"] <= 0:
        return False
    return stock["pct"] >= limit_up_pct(stock) - 0.2 and stock["price"] >= stock["high"] - 0.01
