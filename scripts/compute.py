"""计算层：把 data/raw/ 的原始序列算成看板需要的一切。

产出 data/board.json，包含
- hero      : 顶部三块（国际金价、人民币金价、地上存量市值）
- sections  : 制度/宏观/市场三层的指标卡 + 当前状态叙述（另有金价走势板块）
- charts    : 18 张历史洞察图的数据（前端 board.js 按 id 渲染）
- meta      : 数据来源 / 更新时间
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from config import (ABOVE_GROUND_TONNES, CHARTS, SECTIONS, SERIES,
                    TROY_OZ_PER_TONNE, UNIT_LABELS)
from util import DATA, MANUAL, RAW, json_write, load_series_csv, log, to_series

TROY_OZ_PER_GRAM = 1 / 31.1034768
BULL_BEAR_THRESHOLD = 20.0   # 黄金牛熊划分阈值（%）：涨跌 20% 才算换周期

# 这些 ETF 用复权收盘价（把分红再投资算进去），避免除息日的锯齿
ETF_ADJ = {"SPY", "QQQ", "TLT", "IEF", "SHV"}
FY_A = 100.0  # 应付利息占收入的历史危险阈值（%）


# ------------------------------------------------------------------ 读原始数据
def load_raw() -> dict[str, pd.Series]:
    f: dict[str, pd.Series] = {}
    for s in SERIES:
        if s.get("derived"):
            continue
        kind, ref = s["src"]
        try:
            if kind == "fred":
                f[s["id"]] = load_series_csv(RAW / "fred" / f"{ref}.csv")
            elif kind == "yahoo":
                name = ref.replace("^", "IDX_").replace("=", "_")
                df = pd.read_csv(RAW / "yahoo" / f"{name}.csv")
                col = "adjclose" if (s["id"] in ETF_ADJ and "adjclose" in df.columns) else "close"
                f[s["id"]] = to_series(df, "date", col)
            elif kind == "cot":
                df = pd.read_csv(RAW / "cot" / f"{ref}.csv")
                f[s["id"]] = to_series(df, "date", "mm_net")
                f["_cot"] = df
            elif kind == "treasury":
                f[s["id"]] = load_series_csv(RAW / "treasury" / "debt_to_penny.csv")
            elif kind == "imf":
                f[s["id"]] = load_series_csv(RAW / "imf" / "cofer_usd_share.csv")
            elif kind == "crypto":
                f[s["id"]] = load_series_csv(RAW / "crypto" / "btc_mcap.csv")
            elif kind == "manual":
                f[s["id"]] = load_series_csv(MANUAL / f"{ref}.csv")
            if s.get("scale"):
                f[s["id"]] = f[s["id"]] * s["scale"]
        except FileNotFoundError:
            log(f"  ! 缺少数据 {s['id']}（{kind}:{ref}）")
    return f


# 全部图表统一起点：1971 年 8 月美元与黄金脱钩（此前是金本位/布雷顿森林，口径不可比）
HISTORY_START = "1971-01-01"


_gold_hist_cache: pd.Series | None = None


def load_gold_history() -> pd.Series:
    """金价日线长历史：1968 起伦敦现货 + 近年 COMEX 期货接续。

    1968-01-02 ~ 2026-03-17 用伦敦市场现货金日频定盘价（Wind 一次性导出，固化在
    data/manual/london_gold_daily.csv，已剔除非交易日的前值填充与尾部脏数据）；
    之后用 Yahoo GC=F（COMEX 主力连续）自动接续。

    为什么换掉旧的月度均价序列（datasets/gold-prices，1833 起）：
    - 那条是**月均价**，会把月内极值抹平。用它算历史峰值/回撤会系统性低估 ——
      2026-01 现货峰值 5405 被压成 5020，当前回撤 -24.2% 被压成 -18.2%，
      直接跨过 -20% 的判定阈值，把「偏利空」错判成「中性」。
    - 现货日线 vs COMEX 期货同日配对：价差中位 +0.08%、95% 分位 +1.14%，
      仅 1.2% 的交易日超过 2%，所以接续处看不出台阶。
    """
    global _gold_hist_cache
    if _gold_hist_cache is not None:
        return _gold_hist_cache

    parts: list[pd.Series] = []
    p = MANUAL / "london_gold_daily.csv"
    if p.exists():
        sp = load_series_csv(p).dropna()
        if len(sp):
            parts.append(sp)
            log(f"  金价现货日线（Wind 固化）：{len(sp):,} 行  "
                f"{sp.index[0]:%Y-%m-%d} → {sp.index[-1]:%Y-%m-%d}")
    daily = load_gold_daily()
    if daily is not None and len(daily):
        if parts:
            daily = daily[daily.index > parts[0].index[-1]]
        if len(daily):
            parts.append(daily)
            log(f"  金价期货接续（GC=F）：{len(daily):,} 行  {daily.index[0]:%Y-%m-%d} →")
    if not parts:
        log("  ! 缺少金价长历史：data/manual/london_gold_daily.csv")
        _gold_hist_cache = pd.Series(dtype=float)
        return _gold_hist_cache

    s = pd.concat(parts).sort_index()
    s = s[~s.index.duplicated(keep="last")]
    _gold_hist_cache = s[s.index >= HISTORY_START]
    return _gold_hist_cache


def load_gold_daily() -> pd.Series | None:
    """COMEX 黄金主力连续日线（Yahoo GC=F，2000-08 起）。

    只用于接续 load_gold_history() 里现货段末尾之后的部分（2026-03-18 起）。
    """
    p = RAW / "yahoo" / "GC_F.csv"
    if not p.exists():
        return None
    s = load_series_csv(p, "close")
    s = s[s.index >= HISTORY_START].dropna()
    return s if len(s) > 100 else None


def load_optional(series_id: str) -> pd.Series | None:
    """读取只作输入的 FRED 序列（如 CPIAUCNS）。"""
    p = RAW / "fred" / f"{series_id}.csv"
    if not p.exists():
        return None
    return load_series_csv(p)


def load_sge() -> pd.Series | None:
    p = RAW / "cn" / "sge_au9999.csv"
    if not p.exists():
        return None
    return load_series_csv(p)


# --------------------------------------------------------------------- 派生量
def derive(f: dict[str, pd.Series]) -> dict[str, pd.Series]:
    d: dict[str, pd.Series] = {}

    if "CPIAUCSL" in f:
        d["CPI_YOY"] = (f["CPIAUCSL"].pct_change(12) * 100).dropna()
    if "PCEPILFE" in f:
        d["PCE_YOY"] = (f["PCEPILFE"].pct_change(12) * 100).dropna()

    if "FYOINT" in f and "FYFR" in f:
        j = pd.concat([f["FYOINT"], f["FYFR"]], axis=1, keys=["i", "r"], sort=True).dropna()
        d["INTEREST_RATIO"] = (j["i"] / j["r"] * 100).dropna()

    # 财政压力指数：付息/收入(45%) + 赤字/GDP(25%) + 债务/GDP(30%)，利息项带非线性放大
    if "INTEREST_RATIO" in d and "GFDEGDQ188S" in f and "FYFSGDA188S" in f:
        base = pd.DataFrame({
            "interest": d["INTEREST_RATIO"],
            "deficit": f["FYFSGDA188S"].abs(),
            "debt": f["GFDEGDQ188S"],
        }).sort_index().ffill(limit=8)   # 年/季频混合对齐；超过 8 期就不再往前带
        base = base.dropna()
        if len(base) > 20:
            def norm(col: pd.Series, lo: float, hi: float) -> pd.Series:
                return ((col - lo) / (hi - lo) * 100).clip(0, 100)
            i_s = norm(base["interest"], 5, 35)
            # 付息/收入超过 15% 后加速：超过部分的权重按 (1+((x-15)/20)^1.5) 放大
            ampl = 1 + (((base["interest"] - 15).clip(lower=0) / 20) ** 1.5)
            i_s = (i_s * ampl).clip(0, 100)
            score = 0.45 * i_s + 0.25 * norm(base["deficit"], 0, 12) + 0.30 * norm(base["debt"], 40, 140)
            d["FISCAL_STRESS"] = score.clip(0, 100).round(1)

    # 人民币金价 + 上海金溢价
    # 人民币金价一律用境内实际成交价（上金所 Au99.99）——这是「在中国买一克金多少钱」
    # 的答案，含进口配额与境内供需形成的溢价。平价（美元金价 × 汇率）仍然算，
    # 但它只用于定义溢价，不再当作人民币金价对外展示。
    gold_daily = f.get("GOLD")
    fx = f.get("DEXCHUS")
    sge = load_sge()
    parity = None
    if gold_daily is not None and fx is not None:
        # limit=5：汇率只允许向前带 5 个观测（约一周）。停更更久就留空，
        # 而不是拿几个月前的汇率去换算今天的金价。
        fx_d = fx.reindex(fx.index.union(gold_daily.index)).ffill(limit=5).reindex(gold_daily.index)
        parity = (gold_daily * fx_d * TROY_OZ_PER_GRAM).dropna()
        if sge is not None:
            j = pd.concat([sge.reindex(sge.index.union(parity.index)).ffill(limit=5),
                           parity], axis=1, keys=["sge", "parity"], sort=True).dropna()
            d["SHANGHAI_PREMIUM"] = ((j["sge"] / j["parity"] - 1) * 100).dropna()
    if sge is not None and len(sge) > 200:
        d["GOLD_CNY"] = sge
    else:
        # 不再用平价折算顶替：那是一个不同口径的数，会静默地把「境内实价」换成「理论价」。
        # 宁可留空（图与卡片不出现），也不用错的数。
        log("  ! SGE Au99.99 缺失，人民币金价与相关卡片留空（不用平价折算顶替）")

    # 金价动量：多空排列状态用「金价 - 200 日均线」的偏离度表示（正=多头排列）
    if gold_daily is not None and len(gold_daily) > 220:
        g = gold_daily
        ma20 = g.rolling(20).mean()
        ma60 = g.rolling(60).mean()
        ma200 = g.rolling(200).mean()
        state = ((g > ma20).astype(int) + (g > ma60).astype(int) + (g > ma200).astype(int))
        d["GOLD_MA"] = ma200.dropna()
        f["_gold_ma_state"] = state.dropna()
        f["_gold_ma"] = pd.DataFrame({"p": g, "ma20": ma20, "ma60": ma60,
                                      "ma200": ma200}).dropna()

    # 黄金年度涨跌幅（用现货日线，1968 起；取每年最后一个交易日）
    lg = load_gold_history()
    annual = lg.groupby(lg.index.year).last()
    this_year = lg.index[-1].year
    prev = annual[annual.index < this_year]
    prev.index = pd.to_datetime([f"{y}-12-31" for y in prev.index])
    if len(prev) > 2:
        # 只保留完整年份，避免「年初至今」被当成整年收益
        d["GOLD_ANNUAL_CHANGE"] = (prev.pct_change() * 100).dropna()
        d["GOLD_ANNUAL_CHANGE"] = d["GOLD_ANNUAL_CHANGE"][d["GOLD_ANNUAL_CHANGE"].index >= "1916-01-01"]
    if this_year in annual.index and len(prev):
        f["_gold_ytd"] = float((annual.iloc[-1] / prev.iloc[-1] - 1) * 100)

    return d


# --------------------------------------------------------------------- 小工具
def pct_change_lookback(s: pd.Series, days: int) -> float | None:
    """相对「至少 days 天前的最后一个观测」的变化率（%）。"""
    if len(s) < 2:
        return None
    cutoff = s.index[-1] - pd.Timedelta(days=days)
    past = s[s.index <= cutoff]
    if past.empty:
        return None
    base = past.iloc[-1]
    cur = s.iloc[-1]
    if base == 0 or not np.isfinite(base) or not np.isfinite(cur):
        return None
    return float((cur / base - 1) * 100)


def diff_lookback(s: pd.Series, days: int) -> float | None:
    if len(s) < 2:
        return None
    cutoff = s.index[-1] - pd.Timedelta(days=days)
    past = s[s.index <= cutoff]
    if past.empty:
        return None
    return float(s.iloc[-1] - past.iloc[-1])


def percentile(s: pd.Series, days: int) -> float | None:
    cutoff = s.index[-1] - pd.Timedelta(days=days)
    w = s[s.index >= cutoff]
    if len(w) < 8:
        return None
    cur = s.iloc[-1]
    return float((w < cur).sum() / len(w) * 100)


# 均值回归锚：近 10 年均值 ±1.5σ，只给有稳定中枢的序列加（趋势型不加，加了是误导）
BAND_K = 1.5
BAND_DAYS = 3650
BAND_SUFFIX = "深色实线为均值，点线为 \u00b11.5 倍标准差（随窗口重算）。"
BAND_CARD_IDS = {"NFCI", "GVZCLS", "DFII10", "T10YIE", "CPI_YOY", "PCE_YOY", "UNRATE", "GOLD_COT"}
BAND_CHART_IDS = {"shanghai_premium", "gpr_threat"}   # gold_ma_gap 的两条点线自带「拉伸/超跌」措辞，note 里已说明，不再拼后缀


def band_stats(s: pd.Series) -> dict | None:
    w = s.dropna()
    w = w[w.index >= w.index[-1] - pd.Timedelta(days=BAND_DAYS)]
    if len(w) < 30:
        return None
    mu, sd = float(w.mean()), float(w.std())
    if sd <= 0:
        return None
    r = lambda v: round(v, 3)
    return dict(mean=r(mu), up=r(mu + BAND_K * sd), dn=r(mu - BAND_K * sd), k=BAND_K)


def band_stats_log(s: pd.Series) -> dict | None:
    """对数空间的均值 ± BAND_K 倍标准差（取指数后即几何均值与乘法区间）。

    跨数量级的比值/价格序列（如 1 BTC 值多少盎司黄金，0.17–38）必须在对数空间算：
    算术标准差会算出负的下界（上例约 −0.6 盎司），对数轴上根本画不出来。
    """
    w = s.dropna()
    w = w[w.index >= w.index[-1] - pd.Timedelta(days=BAND_DAYS)]
    w = w[w > 0]
    if len(w) < 30:
        return None
    lw = np.log(w)
    mu, sd = float(lw.mean()), float(lw.std())
    if sd <= 0:
        return None
    r = lambda v: round(float(np.exp(v)), 3)
    return dict(mean=r(mu), up=r(mu + BAND_K * sd), dn=r(mu - BAND_K * sd),
                k=BAND_K, log=True)


def delta_meta(spec: dict) -> tuple[str, str]:
    """图头摘要的变化量口径：(mode, suffix)。

    mode='pct' → 涨跌幅，后缀 %；mode='diff' → 点差，后缀按单位走
    （百分点序列 pp，汇率无后缀，指数/头寸/吨用中文量词）。
    """
    mode = spec.get("delta")
    if mode is None:
        mode = "diff" if spec["unit"] in ("percent", "cny_per_usd") else "pct"
    if mode == "pct":
        return mode, "%"
    suffix = {"percent": "pp", "cny_per_usd": "",
              "index": "点", "contracts": "手", "tons": "吨"}.get(spec["unit"], "")
    return mode, suffix


def spark_points(s: pd.Series, days: int = 365, max_n: int = 120) -> list[list]:
    """Hero 迷你走势线：近 days 天收盘价，等步抽稀到 max_n 个点。

    前端只负责按 viewBox 拉伸画 SVG，不做任何计算。"""
    s = s.dropna()
    if not len(s):
        return []
    s = s[s.index >= s.index[-1] - pd.Timedelta(days=days)]
    if len(s) > max_n:
        s = s.iloc[::int(np.ceil(len(s) / max_n))]
    return [[t.strftime("%Y-%m-%d"), round(float(v), 1)] for t, v in s.items()]


def change_windows(s: pd.Series, freq: str, is_rate: bool) -> list[dict]:
    specs = {
        "d": [("5 日", 5), ("20 日", 20), ("3 月", 91), ("同比", 365)],
        "w": [("4 周", 28), ("13 周", 91), ("同比", 365)],
        "m": [("环比", 30), ("3 月", 91), ("同比", 365)],
        "q": [("环比", 91), ("同比", 365)],
        "a": [("同比", 365)],
    }[freq]
    out = []
    for label, days in specs:
        v = diff_lookback(s, days) if is_rate else pct_change_lookback(s, days)
        out.append({"label": label, "value": None if v is None else round(v, 2)})
    return out


def hist_points(s: pd.Series, max_n: int = 420) -> list[list]:
    """完整历史（用于点开后的交互图）。

    自适应降采样：保留最近 140 个观测的原始密度，更早的部分按步长抽样，
    这样「全部」区间也够看，又不至于把页面撑到几 MB。
    """
    s = s.dropna()
    n = len(s)
    if n > max_n:
        keep = 140
        step = max(1, int(np.ceil((n - keep) / max(1, max_n - keep))))
        s = pd.concat([s.iloc[:-keep].iloc[::step], s.iloc[-keep:]])
    return ts_points(s, "D", 4)


def ts_points(s: pd.Series, freq: str = "auto", precision: int = 4) -> list[list]:
    s = s.dropna()
    s = s[s.index >= HISTORY_START]
    if freq == "M":
        s = s.groupby(s.index.to_period("M")).last()
        s.index = s.index.to_timestamp()
        fmt = "%Y-%m"
    elif freq == "Y":
        s = s.groupby(s.index.year).last()
        idx = pd.to_datetime([f"{y}-01-01" for y in s.index])
        s.index = idx
        fmt = "%Y"
    elif freq == "W":
        s = s.groupby(s.index.to_period("W")).last()
        s.index = s.index.start_time
        fmt = "%Y-%m-%d"
    else:
        fmt = "%Y-%m-%d"
    return [[t.strftime(fmt), round(float(v), precision)] for t, v in s.items()]


# ------------------------------------------------------------------ 卡片组装
def build_cards(f: dict[str, pd.Series], d: dict[str, pd.Series]) -> dict[str, list]:
    by_section: dict[str, list] = {s["key"]: [] for s in SECTIONS}
    for spec in SERIES:
        sid = spec["id"]
        s = d.get(sid) if spec.get("derived") else f.get(sid)
        if s is None or len(s) < 2:
            continue
        s = s.dropna()
        delta_mode, delta_suffix = delta_meta(spec)
        is_rate = delta_mode == "diff"
        unit = UNIT_LABELS.get(spec["unit"], "")

        card = dict(
            id=sid, name=spec["name"],
            note=spec["note"] + (BAND_SUFFIX if sid in BAND_CARD_IDS else ""),
            unit=unit,
            unit_key=spec["unit"],
            delta_mode=delta_mode, delta_suffix=delta_suffix,
            gold=spec["gold"], freq=spec["freq"],
            value=round(float(s.iloc[-1]), spec["decimals"]),
            date=s.index[-1].strftime("%Y-%m-%d"),
            changes=change_windows(s, spec["freq"], is_rate),
            pct={k: (None if (v := percentile(s, day)) is None else round(v, 1))
                 for k, day in (("1y", 365), ("3y", 1095), ("5y", 1825), ("10y", 3650))},
            hist=hist_points(s),
            bands=band_stats(s) if sid in BAND_CARD_IDS else None,
        )
        if sid == "GOLD_COT":
            cot = f.get("_cot")
            if cot is not None and len(cot):
                last = cot.iloc[-1]
                card["cot"] = dict(
                    mm_net=int(last["mm_net"]), mm_long=int(last["mm_long"]),
                    mm_short=int(last["mm_short"]), swap_net=int(last["swap_net"]),
                    oi=int(last["open_interest"]),
                )
        if sid == "GOLD_MA":
            st = f.get("_gold_ma_state")
            ma = f.get("_gold_ma")
            card["ma_state"] = int(st.iloc[-1]) if st is not None and len(st) else None
            if ma is not None and len(ma):
                last = ma.iloc[-1]
                card["ma"] = dict(price=round(float(last["p"]), 2),
                                  ma20=round(float(last["ma20"]), 2),
                                  ma60=round(float(last["ma60"]), 2),
                                  ma200=round(float(last["ma200"]), 2))
                card["note"] = ("三条均线的排列状态是趋势的代理：金价站在 20/60/200 日线之上为多头排列。"
                                "曲线本身是 200 日均线，长期趋势的中枢。")
        if sid == "GOLD_ANNUAL_CHANGE" and "_gold_ytd" in f:
            card["value"] = round(f["_gold_ytd"], 2)
            card["changes"] = []
            if "GOLD" in f:
                card["date"] = f["GOLD"].index[-1].strftime("%Y-%m-%d")
            card["note"] = "年初至今涨跌幅（当年未走完，年末会补成完整年度收益）。"
        if sid == "INTEREST_RATIO":
            card["gold_label"] = "付息/收入"
        by_section[spec["section"]].append(card)
    return by_section


# 状态叙述每条 point 的数据截至日：label → SERIES id。
# build_states 里 point 只写 label/value/tone/text，main() 用这张表统一补 date，
# 前端在状态条右上角显示「截至 MM-DD」，跨板块对比时一眼看出时间错位。
# （宏观象限是合成结论，无单一截至日，故不在表里）
STATE_DATES = {
    "金融条件": "NFCI", "广义美元": "DTWEXBGS", "美元/人民币": "DEXCHUS",
    "核心通胀": "PCE_YOY", "制造业": "IPMAN", "失业率": "UNRATE",
    "财政压力评分": "FISCAL_STRESS", "付息/收入": "INTEREST_RATIO",
    "债务/GDP": "GFDEGDQ188S", "赤字/GDP": "FYFSGDA188S",
    "实际利率": "DFII10", "通胀预期": "T10YIE",
    "投机净多": "GOLD_COT", "均线动量": "GOLD_MA", "黄金波动率": "GVZCLS",
    "股市恐慌 VIX": "VIXCLS",
    # 金银比/金油比/上海金溢价已移出官方市场状态条（图表保留），此处不再映射
    # 「历史高位/回撤深度」「周期状态」「本轮累计」「人民币金价」「地缘威胁」「央行季购金」的 date
    # 在构造时直接写入（月度长序列/派生口径，不走指标卡），main() 里不再覆盖
}


# -------------------------------------------------------------------- 叙述生成
def verdict_tone(v: str) -> str:
    """板块 verdict → 色调：good=对黄金偏多，bad=偏空，warn=需观察，neutral=中性。

    必须与 web/board.js 的 verdictTone() 同步修改（两边各一份，构建时不做校验）。
    """
    if not v:
        return "neutral"
    if re.search(r"利多|过热|滞胀|衰退", v):
        return "bad" if v == "过热" else "good"
    if "利空" in v:
        return "bad"
    if re.search(r"中性|—", v):
        return "neutral"
    return "warn"


def fmt(v: float, nd: int = 1) -> str:
    return f"{v:,.{nd}f}"


def build_states(f: dict[str, pd.Series], d: dict[str, pd.Series],
                 cards: dict[str, list]) -> dict[str, dict]:
    def card(sid: str) -> dict | None:
        for lst in cards.values():
            for c in lst:
                if c["id"] == sid:
                    return c
        return None

    def gv(sid: str) -> float | None:
        c = card(sid)
        return None if c is None else c["value"]

    states: dict[str, dict] = {}

    # ---------------- 美元与流动性
    pts = []
    nfci = gv("NFCI")
    if nfci is not None:
        tone = "warn" if nfci > 0 else "good"
        txt = ("金融条件紧于平均，短期压制风险偏好" if nfci > 0
               else "金融条件松于平均，为风险资产和黄金提供流动性支撑")
        pts.append(dict(label="金融条件", value=fmt(nfci, 2), tone=tone, text=txt))
    dxy = gv("DTWEXBGS")
    if dxy is not None:
        ch = card("DTWEXBGS")["changes"][2]["value"]  # 3 月
        tone = "bad" if (ch or 0) > 1 else ("good" if (ch or 0) < -1 else "neutral")
        txt = ("美元走强，以美元计价的黄金承压" if tone == "bad"
               else "美元走弱，金价的计价分母在收缩" if tone == "good"
               else "美元方向不明，对金价的边际影响有限")
        pts.append(dict(label="广义美元", value=fmt(dxy, 2), tone=tone, text=txt))
    cny = gv("DEXCHUS")
    if cny is not None:
        cnyc = card("DEXCHUS")
        p1y = (cnyc["pct"]["1y"] if cnyc else None) or 100
        pts.append(dict(label="美元/人民币", value=fmt(cny, 3), tone="neutral",
                        text=("处于近 1 年最低，人民币走强会压低人民币金价" if p1y <= 5
                              else "汇率是人民币金价的第二驱动，与美元金价叠加")))
    dollar_pts = pts

    # ---------------- 宏观层 · 增长与通胀背景（宏观象限）
    cpi = gv("CPI_YOY")
    pce = gv("PCE_YOY")
    unrate = gv("UNRATE")
    ip = gv("IPMAN")
    ip3m = card("IPMAN")["changes"][1]["value"] if card("IPMAN") else None
    growth_weak = (ip3m is not None and ip3m < 0) or (unrate is not None and unrate > 4.5)
    infl_high = (pce is not None and pce > 2.5) or (cpi is not None and cpi > 3)
    quadrant, qtext, qtone = "—", "数据不足", "neutral"
    if pce is not None or cpi is not None:
        if growth_weak and infl_high:
            quadrant, qtext, qtone = "滞胀", "最利多黄金：滞胀环境下黄金的保险价值凸显", "good"
        elif growth_weak and not infl_high:
            quadrant, qtext, qtone = "衰退", "看降息预期能否兑现，兑现则利多", "good"
        elif (not growth_weak) and infl_high:
            quadrant, qtext, qtone = "过热", "实际利率易维持高位，压制金价", "bad"
        else:
            quadrant, qtext, qtone = "金发姑娘", "中性偏空：要看实际利率和美元方向", "bad"
    pts = [dict(label="宏观象限", value=quadrant, tone=qtone, text=qtext)]
    if pce is not None:
        tone = "good" if pce > 2.5 else ("bad" if pce < 2 else "neutral")
        txt = ("通胀高于目标，降息空间受限，但中期支撑黄金的通胀对冲逻辑" if pce > 2.5
               else "通胀接近或低于目标，降息预期可能升温" if pce < 2
               else "略高于目标，政策利率可能维持较久")
        pts.append(dict(label="核心通胀", value=f"{pce:.2f}%", tone=tone, text=txt))
    if ip is not None:
        tone = "good" if (ip3m or 0) < 0 else "bad"
        pts.append(dict(label="制造业", value=fmt(ip, 1), tone=tone,
                        text=(f"近 3 月 {ip3m:+.2f}%，动能走弱，避险需求抬头" if (ip3m or 0) < 0
                              else f"近 3 月 {ip3m:+.2f}%，经济韧性对实际利率形成上行压力")))
    if unrate is not None:
        tone = "good" if unrate > 4.5 else ("bad" if unrate < 4 else "neutral")
        pts.append(dict(label="失业率", value=f"{unrate:.1f}%", tone=tone,
                        text=("就业市场压力增大，可能推动美联储转鸽" if unrate > 4.5
                              else "就业强劲，支撑利率维持高位" if unrate < 4
                              else "就业市场稳定，政策无迫切转向")))
    infl_pts = pts

    # ---------------- 制度层：债务、赤字、付息、央行与储备
    pts = []
    stress = gv("FISCAL_STRESS")
    if stress is not None:
        stage = ("货币化隐忧" if stress >= 80 else
                 "金融抑制" if stress >= 65 else
                 "压力抬升" if stress >= 50 else "温和漂移")
        pts.append(dict(label="财政压力评分", value=f"{stress:.0f}/100",
                        tone="good" if stress >= 65 else "neutral",
                        text=f"当前处于「{stage}」阶段，评分越高代表财政对金价的支撑越强"))
    ir = gv("INTEREST_RATIO")
    if ir is not None:
        pts.append(dict(label="付息/收入", value=f"{ir:.1f}%",
                        tone="good" if ir > 20 else "neutral",
                        text=f"政府每收 100 元税，有 {ir:.0f} 元要拿去还利息"
                             + ("，利息支出已成财政最大单项压力" if ir > 20 else "，利息负担尚可")))
    debt = gv("GFDEGDQ188S")
    if debt is not None:
        pts.append(dict(label="债务/GDP", value=f"{debt:.0f}%",
                        tone="good" if debt > 100 else "neutral",
                        text=("已超过二战峰值（106%），和平时期史无前例" if debt > 106
                              else "已超过 100%，进入历史高位区间" if debt > 100
                              else "仍在可控范围")))
    deficit = gv("FYFSGDA188S")
    if deficit is not None:
        pts.append(dict(label="赤字/GDP", value=f"{abs(deficit):.1f}%",
                        tone="good" if abs(deficit) > 6 else "neutral",
                        text="赤字超过 6%，处于非衰退期的历史极端水平" if abs(deficit) > 6
                        else "赤字较大，财政纪律承压" if abs(deficit) > 3.5 else "赤字在可控范围"))
    cbs = _gdt_cb_q()
    if cbs["quarters"]:
        _lab, _val = cbs["quarters"][-1]
        _ttm = sum(v for _, v in cbs["quarters"][-4:])
        pts.append(dict(label="央行季购金", value=f"{_val:+.0f}吨", date=cbs["asOf"] or "",
                        tone="good" if _ttm > 0 else ("bad" if _ttm < 0 else "neutral"),
                        text=f"GDT 头条口径（含未上报国估算），近4季合计 {_ttm:+.0f}吨"))
    verdict = "偏利多" if (stress or 0) >= 65 else "中性"
    states["institution"] = dict(verdict=verdict, points=pts)

    # ---------------- 宏观层 · 机会成本（实际利率、通胀预期）
    pts = []
    r10 = gv("DFII10")
    r5 = gv("DFII5")
    if r10 is not None:
        tone = "good" if r10 < 1 else ("bad" if r10 > 2 else "neutral")
        pts.append(dict(label="实际利率", value=f"{r10:.2f}%", tone=tone,
                        text=("低实际利率降低持有黄金的机会成本" if r10 < 1 else
                              "高实际利率是黄金最直接的逆风，但 2022 年后相关性明显减弱"
                              if r10 > 2 else "实际利率中性，对金价压制有限")))
    bei = gv("T10YIE")
    if bei is not None:
        tone = "good" if bei > 2.5 else ("bad" if bei < 2 else "neutral")
        pts.append(dict(label="通胀预期", value=f"{bei:.2f}%", tone=tone,
                        text=("通胀预期高于 2.5%，黄金的通胀对冲价值更受重视" if bei > 2.5
                              else "通胀预期偏低，黄金的通胀叙事暂时弱化")))
    opp_pts = pts

    # ---------------- 宏观层 · 合成：实际利率/通胀预期 → 美元/金融条件 → 增长/通胀背景
    macro_pts = opp_pts + dollar_pts + infl_pts
    bull = sum(1 for p in macro_pts if p["tone"] == "good")
    bear = sum(1 for p in macro_pts if p["tone"] == "bad")
    states["macro"] = dict(
        verdict="偏利多" if bull > bear else ("偏利空" if bear > bull else "中性"), points=macro_pts)

    # ---------------- 市场层：波动率、趋势、投机仓位（不含 ETF 价格与资金流）
    pts = []
    # 分位统一用近 5 年窗口：1 年太窄，在波动率抬升期会系统性偏高、对单次事件过度敏感；
    # 10 年又会把 2008/2020 的极端值混进来，摊薄了「现在算不算高」这个判断。
    cot = card("GOLD_COT")
    if cot and cot.get("cot"):
        p5y = cot["pct"].get("5y")
        pts.append(dict(label="投机净多", value=f"{cot['cot']['mm_net']:,} 手",
                        tone="warn" if (p5y or 0) > 80 else ("good" if (p5y or 0) < 25 else "neutral"),
                        text=(f"处于近 5 年 {p5y:.0f}% 分位，多头拥挤度偏高，回撤风险上升"
                              if (p5y or 0) > 80 else
                              f"处于近 5 年 {p5y:.0f}% 分位，投机头寸偏低，反向支撑" if (p5y or 0) < 25
                              else f"处于近 5 年 {p5y:.0f}% 分位，投机头寸中性")))
    ma = card("GOLD_MA")
    if ma and ma.get("ma_state") is not None:
        st = ma["ma_state"]
        pts.append(dict(label="均线动量",
                        value={3: "多头排列", 2: "偏多", 1: "偏空", 0: "空头排列"}.get(st, "—"),
                        tone="good" if st >= 2 else ("bad" if st == 0 else "neutral"),
                        text=f"金价站在 {st}/3 条均线之上（20/60/200 日）"))
    gvz = gv("GVZCLS")
    if gvz is not None:
        pc = (card("GVZCLS") or {}).get("pct", {}).get("5y")
        pcs = f"近 5 年 {pc:.0f}% 分位，" if pc is not None else ""
        pts.append(dict(label="黄金波动率", value=f"{gvz:.1f}",
                        tone="warn" if (pc or 0) > 80 or gvz > 25 else "neutral",
                        text=(pcs + ("突破 25，需警惕短期剧烈波动" if gvz > 25
                                     else "处于低波动区间，低波动期后常伴随方向性突破"))))
    vix = gv("VIXCLS")
    if vix is not None:
        pc = (card("VIXCLS") or {}).get("pct", {}).get("5y")
        pcs = f"近 5 年 {pc:.0f}% 分位，" if pc is not None else ""
        pts.append(dict(label="股市恐慌 VIX", value=f"{vix:.1f}",
                        tone="warn" if (pc or 0) > 80 or vix > 25 else "neutral",
                        text=(pcs + ("股市恐慌升温，金价方向不定：恐慌中黄金可能被抛售换现金，也可能受避险买入"
                                     if vix > 25 else "股市平静，对金价的方向信号不强"))))
    states["market"] = dict(verdict="观察", points=pts)

    # ---------------- 官方市场（价格本身的状态：位置 + 动量 + 股票资金验证）
    pts = []
    lg = load_gold_history()
    if len(lg) > 2:
        dd_s = (lg / lg.cummax() - 1) * 100
        cur_dd = float(dd_s.iloc[-1])
        peak_str = lg.idxmax().strftime("%Y-%m")
        dd_date = lg.index[-1].strftime("%Y-%m-%d")
        if cur_dd > -3:
            pts.append(dict(label="历史高位", value=f"{cur_dd:.1f}%", tone="good",
                            text="处于历史高点附近；2022 年以来这轮上行仍在高位区间",
                            date=dd_date))
            trend_score = 1
        elif cur_dd > -20:
            pts.append(dict(label="回撤深度", value=f"{cur_dd:.1f}%", tone="warn",
                            text=(f"较 {peak_str} 高点回撤 {abs(cur_dd):.0f}%，" +
                                  "2022 年以来这轮上行的首次深度回调，详见「历史洞察 · 回撤图」"),
                            date=dd_date))
            trend_score = 0
        else:
            pts.append(dict(label="回撤深度", value=f"{cur_dd:.1f}%", tone="bad",
                            text=f"较 {peak_str} 高点回撤 {abs(cur_dd):.0f}%，已接近熊市阈值",
                            date=dd_date))
            trend_score = -1
    else:
        trend_score = 0
    gold = card("GOLD")
    ytd = f.get("_gold_ytd")
    gold_date = gold["date"] if gold else ""
    if ytd is not None:
        pts.append(dict(label="今年以来", value=f"{ytd:+.1f}%", date=gold_date,
                        tone="good" if ytd > 0 else ("bad" if ytd < 0 else "neutral"),
                        text=f"COMEX 主力连续年内累计 {ytd:+.1f}%"))
    m3 = None
    if gold and len(gold["changes"]) > 2:
        m3 = gold["changes"][2]["value"]
    if m3 is not None:
        pts.append(dict(label="近3月动量", value=f"{m3:+.1f}%", date=gold_date,
                        tone="good" if m3 > 0 else ("bad" if m3 < 0 else "neutral"),
                        text="COMEX 主力连续近 3 个月涨跌，短期动量的方向"))
    miner_lead = False
    for sid in ("XAU", "HUI"):
        c_ = card(sid)
        if c_ and m3 is not None and len(c_["changes"]) > 2:
            x = c_["changes"][2]["value"]
            if x is not None:
                diff = x - m3
                miner_lead = diff > 0
                pts.append(dict(label="矿股验证",
                                value="跑赢 {:.1f}%".format(abs(diff)) if miner_lead else "跑输 {:.1f}%".format(abs(diff)),
                                date=c_.get("date", gold_date),
                                tone="good" if miner_lead else "warn",
                                text=("金矿股指数（{}）近 3 月 {:+.1f}%，相对金价现货".format(sid, x) +
                                      ("跑赢，" + ("股票资金在确认这轮上涨" if (m3 or 0) >= 0 else "回调中矿股更抗跌") if miner_lead
                                       else "跑输，" + ("上涨缺少股票资金确认" if (m3 or 0) >= 0 else "矿股领跌，弱势确认")))))
                break
    score = (trend_score
             + (1 if (ytd or 0) > 0 else (-1 if (ytd or 0) < 0 else 0))
             + (1 if (m3 or 0) > 0 else (-1 if (m3 or 0) < 0 else 0))
             + (1 if miner_lead else 0))
    verdict = "偏利多" if score >= 2 else ("偏利空" if score <= -2 else "中性")
    states["officialmarket"] = dict(verdict=verdict, points=pts)
    return states


def build_insights_state(f: dict[str, pd.Series], d: dict[str, pd.Series]) -> dict:
    """历史洞察的状态条：与板块同一套 verdict + points 口径。

    verdict 文案必须带利多/利空/中性关键词（前端 verdictTone 只认这几个词）：
    - 历史高位 → 偏利多 · 历史高位
    - 牛市中回调 → 中性 · 牛市回调
    - 熊市段 → 偏利空 · 熊市调整
    """
    lg = load_gold_history()
    legs = bull_bear_payload(lg, BULL_BEAR_THRESHOLD)["legs"]
    last = legs[-1]
    n_bull = sum(1 for l in legs if l["kind"] == "bull")
    n_bear = len(legs) - n_bull
    dd = float((lg / lg.cummax() - 1).iloc[-1] * 100)
    month_end = lg.index[-1].strftime("%Y-%m-%d")

    if last["kind"] == "bear":
        verdict = "偏利空 · 熊市调整"
    elif dd > -3:
        verdict = "偏利多 · 历史高位"
    else:
        verdict = "中性 · 牛市回调"

    if last["kind"] == "bull":
        cyc_value = f"第{n_bull}轮牛市 · 进行中"
    else:
        cyc_value = f"第{n_bear}轮熊市 · 进行中"
    pts = [
        dict(label="周期状态", value=cyc_value,
             tone="good" if last["kind"] == "bull" else "bad",
             text=f"{last['start']} → {last['end']} · {last['months']} 个月" +
                  ("（±20% 折返确认）" if not last.get("ongoing") else ""),
             date=month_end),
        dict(label="本轮累计", value=f"{last['cum']:+.0f}%",
             tone="good" if last["kind"] == "bull" else "bad",
             text=f"年化 {last['ann']:+.1f}%／年",
             date=month_end),
    ]
    cny = d.get("GOLD_CNY")
    if cny is not None and len(cny):
        pts.append(dict(label="人民币金价", value=fmt(float(cny.iloc[-1]), 1),
                        tone="neutral", text="上金所 Au99.99 成交价",
                        date=cny.index[-1].strftime("%Y-%m-%d")))
    try:
        gpr = load_series_csv(RAW / "gpr_threat_monthly.csv")
    except FileNotFoundError:
        gpr = None
    if gpr is not None and len(gpr):
        g = float(gpr.iloc[-1])
        pts.append(dict(label="地缘威胁", value=f"{g:.0f}",
                        tone="good" if g > 150 else "neutral",
                        text=(f"{g:.0f}，高于历史均值 100，避险叙事偏强" if g > 150
                              else f"{g:.0f}，接近历史均值 100，地缘背景中性"),
                        date=gpr.index[-1].strftime("%Y-%m-%d")))
    return dict(
        subtitle="金价本身的长历史：人民币金价、境内外价差、牛熊周期、回撤与年度涨跌",
        verdict=verdict, points=pts)


# -------------------------------------------------------------------- 图表数据
def _bull_bear_legs(v: np.ndarray, th: float) -> list[dict]:
    """±阈值折返法切牛熊：自高点回撤 ≥th 转熊、自低点反弹 ≥th 转牛。

    与 tools/bullbear_cycle.py 里的 detect_legs 同源（那边是独立脚本，故不互相引用）。
    返回 [{kind, start, end}]，索引为序列下标；相邻两段共享转折点。
    """
    n = len(v)
    legs: list[dict] = []
    kind, start, ext = "bull", 0, 0
    for i in range(1, n):
        if kind == "bull":
            if v[i] > v[ext]:
                ext = i
            elif v[i] <= v[ext] * (1.0 - th):
                legs.append(dict(kind="bull", start=start, end=ext))
                kind, start, ext = "bear", ext, i
        else:
            if v[i] < v[ext]:
                ext = i
            elif v[i] >= v[ext] * (1.0 + th):
                legs.append(dict(kind="bear", start=start, end=ext))
                kind, start, ext = "bull", ext, i
    if n - 1 > start:
        legs.append(dict(kind=kind, start=start, end=n - 1, ongoing=True))
    return [lg for lg in legs if lg["end"] > lg["start"]]


def _thin_idx(a: int, b: int, max_n: int) -> list[int]:
    """[a, b] 内的下标等距抽样，保留首尾。

    输入是日频（1968 年起约 1.4 万点），逐点入图会把 board.json 撞到 370 KB。
    牛熊分段本身仍用日频算（拐点准确），只是绘图点疏一点。
    """
    n = b - a + 1
    if n <= max_n:
        return list(range(a, b + 1))
    step = (n - 1) / (max_n - 1)
    return sorted({a + int(round(k * step)) for k in range(max_n)} | {a, b})


def bull_bear_payload(s: pd.Series, threshold_pct: float) -> dict:
    """前端消费的牛熊数据：每段带 [毫秒时间戳, 本段累计%, 点位] 逐点。"""
    v = s.to_numpy(dtype=float)
    ms = (s.index - pd.Timestamp("1970-01-01")) // pd.Timedelta("1ms")
    legs = []
    for lg in _bull_bear_legs(v, threshold_pct / 100.0):
        p0 = float(v[lg["start"]])
        cum = float(v[lg["end"]] / p0 - 1.0)
        months = (s.index[lg["end"]].to_period("M") - s.index[lg["start"]].to_period("M")).n
        years = months / 12 if months > 0 else max(
            (s.index[lg["end"]] - s.index[lg["start"]]).days / 365.25, 1e-3)
        ann = (1.0 + cum) ** (1.0 / years) - 1.0 if 1.0 + cum > 0 else -1.0
        pts = [[int(ms[i]), round(float(v[i] / p0 - 1.0) * 100, 1), round(float(v[i]), 1)]
               for i in _thin_idx(lg["start"], lg["end"], 150)]
        legs.append(dict(
            kind=lg["kind"],
            start=s.index[lg["start"]].strftime("%Y.%m"),
            end=s.index[lg["end"]].strftime("%Y.%m"),
            months=int(months), cum=round(cum * 100, 1), ann=round(ann * 100, 1),
            ongoing=bool(lg.get("ongoing")), points=pts))
    # 右侧留白给最后一段的峰谷标注
    pad = int((int(ms[-1]) - int(ms[0])) * 0.06)
    return dict(legs=legs, xmax=int(ms[-1]) + pad, unit=" 美元/盎司")


def _reason(e: Exception) -> str:
    """把异常压成一句不含本地路径的短语，用于渲染在页面上的 warn。"""
    if isinstance(e, FileNotFoundError):
        return "数据文件缺失"
    if isinstance(e, KeyError):
        return "字段缺失"
    if isinstance(e, ValueError):
        return "内容无法解析"
    return type(e).__name__


def _wgc_asset_returns(f: dict, base_meta: dict) -> dict:
    """WGC 官方口径的大类资产回报（CNY）。

    口径不可用时返回空表并标警告 —— **不回落本地 Yahoo 自算**。两者差了整整一套口径
    （WGC 是 CNY、7 个资产、YTD/10Y/20Y；本地自算是原币种、6 个资产、1/3/5/10/20Y），
    混着用会让「同一张图」在两次运行里变成两个意思。
    """
    import json as _json
    from pathlib import Path as _Path
    p = _Path(__file__).resolve().parent.parent / "data" / "raw" / "wgc" / "gold_returns_cny.json"
    st_p = p.parent / "fetch_status.json"
    status = {}
    try:
        status = _json.loads(st_p.read_text(encoding="utf-8")) if st_p.exists() else {}
    except Exception:  # noqa: BLE001
        status = {}
    stale_msg = "" if status.get("ok", True) else status.get("message", "WGC \u66f4\u65b0\u5931\u8d25")

    WANT = [("Au9999", "shgf9999 index_cny"), ("\u4e2d\u56fd\u73b0\u91d1\u8d44\u4ea7", "china cash_cny"),
            ("\u5f6d\u535a\u4e2d\u56fd\u653f\u5e9c\u503a", "i08272cn index_cny"),
            ("\u5f6d\u535a\u4e2d\u56fd\u4f01\u4e1a\u503a", "i08275cn index_cny"),
            ("MSCI\u4e2d\u56fd\u80a1\u5e02", "gduetcf index_cny"),
            ("MSCI\u7f8e\u56fd\u80a1\u5e02", "gdduus index_cny"),
            ("MSCI\u65b0\u5174\u5e02\u573a\u80a1\u5e02", "gdueegf index_cny")]
    COLS = [("\u5e74\u521d\u81f3\u4eca", "YTD_WEEKLY"),
            ("10\u5e74\u590d\u5408\u5e74\u5747", "10YEAR_WEEKLY"),
            ("20\u5e74\u590d\u5408\u5e74\u5747", "20YEAR_WEEKLY")]

    def _num(v):
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return None

    try:
        if not p.exists():
            raise FileNotFoundError(str(p))
        data = _json.loads(p.read_text(encoding="utf-8"))
        td = data["chartData"]["tableData"]
        asof = data["chartData"].get("asOfDate", "")
        by_ident = {}
        for r in td["rows"]:
            by_ident[r[0].get("ident")] = (r[0], {c.get("key"): c.get("val") for c in r[1:]})
        rows = []
        for label, ident in WANT:
            meta0, vals = by_ident.get(ident, ({}, {}))
            rows.append(dict(name=label,
                             values=[_num(vals.get(k)) for _, k in COLS]))
        extra = (f"WGC \u5b98\u65b9\u53e3\u5f84\u00b7CNY\u00b7\u622a\u81f3 {asof} \u00b7 "
                 f"YTD\u4e3a\u533a\u95f4\u7d2f\u8ba1\uff0c10/20\u5e74\u4e3a\u590d\u5408\u5e74\u5747")
        out = dict(windows=[w for w, _ in COLS], rows=rows, unit="%",
                   asOf=asof, source="WGC gold-returns (CNY)", **base_meta)
        out["extra"] = extra
        if stale_msg:
            out["warn"] = f"\u26a0 {stale_msg}；\u56fe\u4e3a\u65e7\u7f13\u5b58 (asOf={asof})"
        return out
    except Exception as e:  # noqa: BLE001
        log(f"  ! WGC 资产回报不可用：{e}（不回落本地自算，图留空）")
        return dict(windows=[w for w, _ in COLS], rows=[], unit="%",
                    source="WGC gold-returns (CNY)",
                    warn=f"⚠ WGC 官方数据不可用，本图留空（{_reason(e)}）", **base_meta)


def _gdt_cb_q() -> dict:
    """读 GDT 头条口径季度净购金（fetch.fetch_wgc_gdt 自动抓，落 data/raw/wgc/）。

    返回 {quarters: [(label, value)], asOf, ok, error}；label 形如 "2026Q3"。
    """
    from pathlib import Path as _Path
    p = _Path(__file__).resolve().parent.parent / "data" / "raw" / "wgc" / "cb_gold_net_q.csv"
    if not p.exists():
        return dict(quarters=[], asOf="", ok=False, error="缺少本地 CSV")
    qs = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[1:]:
            parts = [x.strip() for x in line.split(",")]
            if len(parts) != 2 or "-Q" not in parts[0]:
                continue
            y, q = parts[0].split("-Q")
            qs.append((f"{int(y)}Q{int(q)}", round(float(parts[1]), 1)))
    except Exception as e:  # noqa: BLE001
        return dict(quarters=[], asOf="", ok=False, error=f"CSV 解析失败：{e}")
    if not qs:
        return dict(quarters=[], asOf="", ok=False, error="CSV 无有效行")
    y, q = qs[-1][0][:4], qs[-1][0][-1]
    asof = (pd.Timestamp(year=int(y), month=int(q) * 3, day=1)
            + pd.offsets.MonthEnd(0)).strftime("%Y-%m-%d")
    return dict(quarters=qs, asOf=asof, ok=True, error="")


def _wgc_cb_quarterly(base_meta: dict) -> dict:
    """全球央行净购金（季度，吨）：季度净购金柱状。

    唯一口径：WGC GDT 头条（含未上报国估算，fetch_wgc_gdt 自动抓）。
    不用 CBD 仪表盘的储备存量差分 —— 那只有 IMF 上报国，且会被修订与漏报污染。
    CSV 缺失时不画图，不做口径替换。
    """
    gdt = _gdt_cb_q()
    if gdt["quarters"]:
        qs = gdt["quarters"]
        last4 = sum(v for _, v in qs[-4:])
        lab, val = qs[-1]
        prev = qs[-5][1] if len(qs) >= 5 else None
        extra = (f"GDT 头条口径·{qs[0][0]} 起·截至 {gdt['asOf']} · 近4季合计 {last4:+.0f}吨 · "
                 f"最新 {lab} {val:+.1f}吨")
        if prev:
            pct = f" / {val / abs(prev) * 100 - 100:+.0f}%" if prev else ""
            extra += f"（同比 {val - prev:+.1f}吨{pct}）"
        out = dict(series=[dict(name="季度净购金（吨）", points=[[l, v] for l, v in qs])],
                   unit="吨", bar=True, sign_color=True, asOf=gdt["asOf"],
                   last4=round(last4, 1), last_label=lab, last_value=val,
                   source="WGC GDT（自动抓取）", **base_meta)
        out["extra"] = extra
        return out

    log(f"  WGC 央行季度图无数据：{gdt['error']}")
    out = dict(series=[dict(name="季度净购金（吨）", points=[])],
               unit="吨", bar=True, sign_color=True,
               source="WGC GDT（头条口径）", **base_meta)
    out["warn"] = f"⚠ 央行季度购金数据不可用：{gdt['error']}"
    return out


# 相关性矩阵的 7 个默认资产：(接口英文名, 中文简称)，顺序与 WGC 页面一致
WGC_CORR_ASSETS = [
    ("SGE Au9999", "Au9999"),
    ("MSCI EM", "MSCI新兴市场股市"),
    ("BBG China Gov Bonds", "彭博中国政府债"),
    ("MSCI China", "MSCI中国股市"),
    ("BBG China Corp Bonds", "彭博中国企业债"),
    ("MSCI US", "MSCI美国股市"),
    ("China Cash", "中国现金资产"),
]


def _wgc_correlation(base_meta: dict) -> dict:
    """黄金相关性矩阵（WGC gold-returns CNY 口径，周频，近 6 年窗口）。

    读 data/raw/wgc/gold_correlations_cny.json 的 7×7 默认资产矩阵，
    返回 ECharts 热力图可直接消费的 assets + heat[[x, y, v]]。
    """
    from pathlib import Path as _Path
    import json as _json
    st_p = (_Path(__file__).resolve().parent.parent
            / "data" / "raw" / "wgc" / "correlations_status.json")
    status = {}
    try:
        status = _json.loads(st_p.read_text(encoding="utf-8")) if st_p.exists() else {}
    except Exception:  # noqa: BLE001
        status = {}
    stale_msg = "" if status.get("ok", True) else status.get("message", "WGC 相关性矩阵更新失败")
    try:
        p = st_p.parent / "gold_correlations_cny.json"
        if not p.exists():
            raise FileNotFoundError(str(p.name))
        data = _json.loads(p.read_text(encoding="utf-8"))
        cd = data["chartData"]
        out_m = cd["output"]
        asof = cd.get("asOfDate", "")
        inputs = cd.get("inputs", {})
        window = f"{inputs.get('startDate', '')}~{inputs.get('endDate', '')}"
        assets = [cn for _, cn in WGC_CORR_ASSETS]
        grid, heat = [], []
        for y, (en_r, _) in enumerate(WGC_CORR_ASSETS):
            row = []
            for x, (en_c, _) in enumerate(WGC_CORR_ASSETS):
                v = round(float(out_m[en_r][en_c]), 3)
                row.append(v)
                heat.append([x, y, v])
            grid.append(row)
        gold_row = grid[0]
        extra = (f"周收益率相关性·窗口 {window}·截至 {asof} · "
                 f"Au9999 与 MSCI中国股市 {gold_row[3]:+.3f}、与 MSCI美国股市 {gold_row[5]:+.3f}、"
                 f"与彭博中国政府债 {gold_row[2]:+.3f}（范围 -1~+1，越接近 0 分散效果越好）")
        out = dict(assets=assets, grid=grid, heat=heat,
                   vmin=-1, vmax=1, asOf=asof, freq="weekly", window=window,
                   source="WGC gold-returns correlations (CNY)", **base_meta)
        out["extra"] = extra
        if stale_msg:
            out["warn"] = f"⚠ {stale_msg}；图为旧缓存 (asOf={asof})"
        return out
    except Exception as e:  # noqa: BLE001
        log(f"  WGC 相关性矩阵图解析失败：{e}")
        out = dict(assets=[cn for _, cn in WGC_CORR_ASSETS], grid=[], heat=[],
                   vmin=-1, vmax=1, source="WGC gold-returns correlations (CNY)",
                   **base_meta)
        out["warn"] = f"⚠ WGC 相关性矩阵不可用，本图留空（{_reason(e)}）"
        return out


def _fetch_alerts() -> list[dict]:
    """把本次抓取里「降级 / 失败」的接口提出来，供页面顶部横幅提示。

    只有 WGC 那两张图会在图内自带警告；其余接口沿用旧缓存时，图面上看不出任何区别，
    要主动点进状态页才能发现。这里统一汇总到页顶，避免「以为看的是今天的数」。
    """
    p = DATA / "fetch_manifest.json"
    if not p.exists():
        return []
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for key, it in (m.get("items") or {}).items():
        st = it.get("status")
        if st not in ("stale", "fail"):
            continue
        out.append(dict(
            key=key,
            label=it.get("label", key),
            status=st,
            as_of=(it.get("last_success") or "")[:10],
            message=(it.get("message") or "")[:80],
        ))
    # 失败排前面；同级按名称，保证每次顺序稳定
    out.sort(key=lambda x: (x["status"] != "fail", x["label"]))
    return out


def build_charts(f: dict[str, pd.Series], d: dict[str, pd.Series]) -> dict[str, dict]:
    lg = load_gold_history()
    out: dict[str, dict] = {}

    def meta(cid: str) -> dict:
        c = next(c for c in CHARTS if c["id"] == cid)
        note = c["note"] + (BAND_SUFFIX if cid in BAND_CHART_IDS else "")
        return dict(title=c["title"], note=note)

    # 1 国际金价（对数）—— 1968 起现货日线，2026-03 后由 COMEX 接续。
    # 图按月末收盘抽点（约 700 点，体积可控）；下面所有「峰值/回撤/年化」计算仍用日频。
    gold_pts = ts_points(lg, "M", 2)
    out["gold_long_log"] = dict(
        series=[dict(name="国际金价（美元/盎司）", points=gold_pts)],
        log=True, unit="美元/盎司", time_axis=True,
        **meta("gold_long_log"))

    # 2 人民币金价（对数）—— 上金所 Au99.99 实际成交价（2016-12 起），已经是日频
    cny = d.get("GOLD_CNY")
    if cny is not None:
        out["cny_gold"] = dict(
            series=[dict(name="人民币金价（元/克）", points=ts_points(cny, "D", 2))],
            log=True, unit="元/克", time_axis=True, **meta("cny_gold"))

    # 3 上海金溢价
    prem = d.get("SHANGHAI_PREMIUM")
    if prem is not None:
        out["shanghai_premium"] = dict(
            series=[dict(name="上海金溢价（%）", points=ts_points(prem, "D", 3))],
            unit="%", zero_line=True, bands=band_stats(prem), **meta("shanghai_premium"))

    # 3b 地缘政治风险（GPR 威胁指数，Caldara-Iacoviello 月度；缺数时跳过，由 fetch.fetch_gpr 自动抓取更新）
    try:
        gpr = load_series_csv(RAW / "gpr_threat_monthly.csv")
    except FileNotFoundError:
        gpr = None
        log("  ! 缺少数据 GPR（gpr_threat_monthly.csv）")
    if gpr is not None and len(gpr) > 30:
        last_g = float(gpr.iloc[-1])
        out["gpr_threat"] = dict(
            series=[dict(name="GPR 威胁指数", points=ts_points(gpr, "M", 1))],
            unit="", bands=band_stats(gpr),
            extra=f"最新 {last_g:.0f}（1985–2019 均值=100）",
            **meta("gpr_threat"))

    # 4 黄金牛熊周期（±阈值折返法，每段从 0% 重新起算）
    out["gold_bullbear"] = dict(
        **bull_bear_payload(lg.loc[HISTORY_START:], BULL_BEAR_THRESHOLD),
        label_min=100, scale="pct", threshold=BULL_BEAR_THRESHOLD,
        **meta("gold_bullbear"))

    # 5 距高点回撤（日频算，图按月抽点）
    dd = (lg / lg.cummax() - 1) * 100
    worst = dd.min()
    out["gold_drawdown"] = dict(
        series=[dict(name="回撤（%）", points=ts_points(dd, "M", 2))],
        unit="%", area=True, extra=f"历史最深回撤 {worst:.0f}%", **meta("gold_drawdown"))

    # 6 年度涨跌幅（用长序列）
    annual_ret = d.get("GOLD_ANNUAL_CHANGE")
    if annual_ret is not None:
        annual_ret = annual_ret.loc[HISTORY_START:]
        pts = [[f"{t.year}", round(float(v), 2)] for t, v in annual_ret.items()]
        up = sum(1 for _, v in pts if v > 0)
        out["gold_annual"] = dict(
            series=[dict(name="年度涨跌幅（%）", points=pts)],
            unit="%", bar=True, sign_color=True,
            extra=f"{len(pts)} 年中上涨 {up} 年（{up / len(pts) * 100:.0f}%）",
            **meta("gold_annual"))

    # 8 黄金 vs 大类资产（WGC 官方口径，CNY bucket）
    #   数据：fsapi.gold.org gold-returns 接口，每周更新，缓存于 data/raw/wgc/。
    #   口径：YTD = 年初至今区间累计（不年化）；10/20 年 = 复合年均（CAGR）。
    #   "自 1971" 列已按用户要求移除（口径最长、与 10/20 年列不可比，且带 * 损可比性）。
    #   失败时沿用旧缓存并在 warn/extra 里标出；口径不可用则空表，不回落本地自算。
    out["asset_returns"] = _wgc_asset_returns(f, meta("asset_returns"))
    # 8c 黄金相关性矩阵（WGC gold-returns CNY 口径）
    out["gold_correlation"] = _wgc_correlation(meta("gold_correlation"))

    # 8b 全球央行报告净购金（季度，IMF 上报口径）
    out["cb_net_quarterly"] = _wgc_cb_quarterly(meta("cb_net_quarterly"))

    # 9 比特币的黄金计价：1 BTC 值多少盎司黄金
    #   原先是「双轴价格对比」，与本文件否掉「金价 vs 油价」双轴的理由相同：两条各自缩放的线
    #   只能看出「都涨了」。换成单轴比值后是一条可读的线——升 = 贬值对冲的钱更偏好比特币，降 = 回到黄金。
    #   均值 ±1.5σ 与其他图同一套视觉语言，但在对数空间算（见 band_stats_log）。
    btc = f.get("BTC_USD")
    if btc is not None:
        gm = lg[lg.index >= "2014-01-01"]
        # lg 是日频，必须先按月取末值 —— 直接 to_period("M") 会让同月多天变成重复标签
        gm = gm.groupby(gm.index.to_period("M")).last()
        bm = btc[btc.index >= pd.Timestamp("2014-01-01")]
        bm = bm.groupby(bm.index.to_period("M")).last()
        ratio = (bm / gm.reindex(bm.index)).dropna()
        if len(ratio) > 24:
            ratio.index = ratio.index.to_timestamp()
            out["gold_vs_btc"] = dict(
                series=[dict(name="1 BTC 值多少盎司黄金", points=ts_points(ratio, "M", 2))],
                log=True, unit=" 盎司", bands=band_stats_log(ratio),
                extra=(f"当前 1 BTC = {float(ratio.iloc[-1]):.1f} 盎司黄金 · "
                       f"历史区间 {float(ratio.min()):.2f} — {float(ratio.max()):.0f} 盎司"),
                **meta("gold_vs_btc"))

    # 12 市值对比（已下线：三序列同一对数轴只讲「体量」一个数字，见头图「地上黄金存量市值」）
    # 14 金油比（取代双轴「金价 vs 油价」：两条各自缩放的双轴看不出相关，比率才是一根可读的线）
    oil = f.get("OIL")
    gold_px = f.get("GOLD")
    if oil is not None and gold_px is not None:
        # 2020-04 WTI 结算价为负，先剔除再算比率（否则比值飞出天际）
        j = pd.concat([gold_px, oil[oil > 1]], axis=1, keys=["g", "o"], sort=True).dropna()
        ratio = (j["g"] / j["o"]).dropna()
        if len(ratio) > 30:
            last_r = float(ratio.iloc[-1])
            med_r = round(float(ratio.median()), 1)
            out["gold_oil_ratio"] = dict(
                series=[dict(name="金油比（倍）", points=ts_points(ratio, "M", 2))],
                log=True, unit=" 倍", median=med_r,
                extra=f"当前 {last_r:.1f} 倍 · 2000 年以来中位数 {med_r} 倍",
                **meta("gold_oil_ratio"))

    # 15 金银比 / 17 矿股比率：已下线（金银比与金油比保留在「官方市场」状态叙述里）
    # 19 金价相对 200 日均线的偏离度（动量的正确画法：三条均线排列 → 一条可读的偏离度）
    ma = f.get("_gold_ma")
    if ma is not None and len(ma) > 2:
        gap = ((ma["p"] / ma["ma200"] - 1) * 100).dropna()
        last_gap = float(gap.iloc[-1])
        out["gold_ma_gap"] = dict(
            series=[dict(name="偏离度（%）", points=ts_points(gap, "M", 2))],
            unit="%", zero_line=True, fill_sign=True, bands=band_stats(gap),
            extra=f"最新 {last_gap:+.1f}%（200 日均线{'上方' if last_gap >= 0 else '下方'}）",
            **meta("gold_ma_gap"))

    return out


# ----------------------------------------------------------------------- main
def main() -> None:
    log("== 计算 ==")
    f = load_raw()
    d = derive(f)
    cards = build_cards(f, d)
    states = build_states(f, d, cards)

    sections = []
    # 「历史洞察」里被分到板块的图，不再出现在主图上
    pinned = {cid for sec in SECTIONS for cid in sec.get("charts", [])}
    for sec in SECTIONS:
        want = sec.get("cards")
        sec_cards = cards.get(sec["key"], [])
        if want == "hide":
            sec_cards = []
        elif isinstance(want, list):          # 只保留白名单里的卡片
            sec_cards = [c for c in sec_cards if c["id"] in want]
        # 板块内的图：指标卡升级成的图（kind=card）+ 从历史洞察并进来的大图（kind=insight）
        entries = [dict(id=c["id"], kind="card") for c in sec_cards]
        entries += [dict(id=cid, kind="insight") for cid in sec.get("charts", [])]
        sections.append(dict(
            key=sec["key"], title=sec["title"], subtitle=sec["subtitle"],
            anchor=sec["anchor"], cards=sec_cards, charts=entries,
            state=states.get(sec["key"], dict(verdict="—", points=[])),
        ))

    # 状态叙述统一补截至日（前端显示「截至 MM-DD」；构造时已自带 date 的不覆盖）
    # 注意：必须在 hero 之前——hero 第三卡（核心驱动）直接复用这里的 point
    card_dates = {}
    for lst in cards.values():
        for c in lst:
            card_dates[c["id"]] = c["date"]
    for st in states.values():
        for p in st.get("points", []):
            if "date" in p:
                continue
            sid = STATE_DATES.get(p.get("label", ""))
            if sid and sid in card_dates:
                p["date"] = card_dates[sid]

    gold = f.get("GOLD")
    gold_cny = d.get("GOLD_CNY")
    hero = {}
    if gold is not None:
        hero["gold"] = dict(
            value=round(float(gold.iloc[-1]), 1), date=gold.index[-1].strftime("%Y-%m-%d"),
            chg_1d=round(float(gold.pct_change().iloc[-1] * 100), 2),
            chg_ytd=round(float(gold.iloc[-1] / gold[gold.index.year == gold.index[-1].year].iloc[0] * 100 - 100), 2),
            chg_1y=round(float(gold.iloc[-1] / gold[gold.index <= gold.index[-1] - pd.Timedelta(days=365)].iloc[-1] * 100 - 100), 2),
            spark=spark_points(gold),
        )
        oz = ABOVE_GROUND_TONNES * TROY_OZ_PER_TONNE
        hero["gold"]["mcap_trillion"] = round(float(gold.iloc[-1] * oz / 1e12), 1)
        hero["gold"]["above_ground"] = f"{ABOVE_GROUND_TONNES:,} 吨"
    if gold_cny is not None:
        hero["gold_cny"] = dict(
            value=round(float(gold_cny.iloc[-1]), 1), date=gold_cny.index[-1].strftime("%Y-%m-%d"),
            chg_1d=round(float(gold_cny.pct_change().iloc[-1] * 100), 2),
        )

    # ---------------- 头图第三卡：核心驱动（从各板块状态条里直接取，口径天然一致）
    def _state_point(section_key: str, label: str) -> dict | None:
        for p in states.get(section_key, {}).get("points", []):
            if p.get("label") == label:
                return p
        return None

    _drivers = [
        ("macro", "实际利率", "实际利率", "#macro"),
        ("institution", "财政压力评分", "财政压力", "#institution"),
        ("macro", "广义美元", "广义美元", "#macro"),
    ]
    hero["drivers"] = []
    for sec_key, src_label, show_label, anchor in _drivers:
        p = _state_point(sec_key, src_label)
        if p:
            hero["drivers"].append(dict(label=show_label, value=p["value"],
                                          tone=p.get("tone", "neutral"),
                                          date=p.get("date", ""), anchor=anchor))

    # ---------------- 头图第四卡：市场层速览（报「相对位置」，不报点位）
    # 每天打开页面要先回答的是「仓位、趋势、波动率现在在历史里算高还是低」，
    # 所以这一卡只给分位与偏离度；原始数值与走势图在下面的市场层板块里。
    # 分位统一取近 5 年（口径与上面市场层状态条完全一致）。
    _all_cards = {c["id"]: c for lst in cards.values() for c in lst}

    def _p5(cid: str) -> float | None:
        return (_all_cards.get(cid) or {}).get("pct", {}).get("5y")

    _mp = []
    _cot = _all_cards.get("GOLD_COT")
    if _cot and (_p := _p5("GOLD_COT")) is not None:
        _mp.append(dict(label="投机净多分位", value=f"{_p:.0f}%", date=_cot["date"],
                        tone="warn" if _p > 80 else ("good" if _p < 25 else "neutral")))
    _ma = f.get("_gold_ma")
    if _ma is not None and len(_ma):
        _gap = float(_ma["p"].iloc[-1] / _ma["ma200"].iloc[-1] * 100 - 100)
        _mp.append(dict(label="均线偏离度", value=f"{_gap:+.1f}%",
                        date=_ma.index[-1].strftime("%Y-%m-%d"),
                        tone="bad" if _gap <= -10 else ("warn" if _gap >= 15 else "neutral")))
    for _cid, _lab in (("VIXCLS", "美股波动率分位"), ("GVZCLS", "黄金波动率分位")):
        _p = _p5(_cid)
        if _p is not None:
            _mp.append(dict(label=_lab, value=f"{_p:.0f}%", date=_all_cards[_cid]["date"],
                            tone="warn" if _p > 80 else "neutral"))
    hero["market"] = dict(anchor="#market", window="近 5 年",
                          verdict=states.get("market", {}).get("verdict", "—"), points=_mp)

    # ---------------- 头图综合信号条：六个板块的 verdict 汇总
    # tone 口径与前端 verdictTone() 保持一致（good=偏多/红，bad=偏空/绿）
    outlook_items = [dict(key=s["key"], title=s["title"], anchor=s["anchor"],
                          verdict=s["state"].get("verdict", "—"),
                          tone=verdict_tone(s["state"].get("verdict", "")))
                     for s in sections]
    goods = [i for i in outlook_items if i["tone"] == "good"]
    bads = [i for i in outlook_items if i["tone"] == "bad"]
    parts = []
    if goods:
        parts.append(f"偏多×{len(goods)}（{'、'.join(i['title'] for i in goods)}）")
    if bads:
        parts.append(f"偏空×{len(bads)}（{'、'.join(i['title'] for i in bads)}）")
    rest = len(outlook_items) - len(goods) - len(bads)
    if rest:
        parts.append(f"其余 {rest} 个维度中性或观察")
    hero["outlook"] = dict(items=outlook_items, summary="；".join(parts) + "。")

    charts = build_charts(f, d)

    insights = build_insights_state(f, d)
    states["insights"] = insights

    payload = dict(
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        generated_at_local=datetime.now().strftime("%Y-%m-%d %H:%M"),
        hero=hero,
        sections=sections,
        insights=insights,
        mcap_line=(f"地上黄金存量约 {ABOVE_GROUND_TONNES:,} 吨，按现价折合 "
                   f"{hero['gold']['mcap_trillion']:.1f} 万亿美元（估算，仅作体量对照）"
                   if hero.get("gold") else ""),
        charts=charts,
        alerts=_fetch_alerts(),
        chart_order=[c["id"] for c in CHARTS if c["id"] in charts and c["id"] not in pinned],
        sources=[
            "宏观指标：FRED（圣路易斯联储）—— 实际收益率、通胀预期、美元指数、失业率、联储资产负债表、财政数据",
            "金融条件：芝加哥联储 NFCI",
            "金价与资产：COMEX 黄金期货主力连续、Yahoo Finance（ETF、金银油、矿股指数）",
            "长期金价：伦敦市场现货金日频定盘价（Wind 一次性导出，1968 起，固化在 data/manual/london_gold_daily.csv）；"
            "2026-03-18 起由 Yahoo COMEX 主力连续 GC=F 自动接续（同日价差中位 +0.08%）",
            "央行与储备：WGC《Gold Demand Trends》季度净购金（Metals Focus 估算口径，含未上报国）、IMF COFER（美元储备占比）",
            "大类资产回报与相关性：世界黄金协会 WGC gold-returns 官方口径（CNY，每周更新；回报 YTD 为区间累计，10/20 年为复合年均；相关性为周频近 6 年）",
            "交易商头寸：CFTC 持仓报告（Disaggregated Futures Only）",
            "比特币：Blockchain.com 市值、Yahoo Finance 价格",
            "上海金：上海黄金交易所 Au99.99（akshare）",
        ],
    )
    json_write(DATA / "board.json", payload)
    log(f"  卡片 {sum(len(v) for v in cards.values())} 张 / 图表 {len(charts)} 张 → data/board.json"
        f"（{round((DATA / 'board.json').stat().st_size / 1024)} KB）")


if __name__ == "__main__":
    main()
