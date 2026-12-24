"""发布前硬校验：本轮 docs/index.html + docs/status.html + docs/status.json 是否可发布。

在 run_daily.py 构建完成后、以及 daily.yml 的「提交数据变化 / 打包站点」之前执行。
任一硬错误 → 退出码 1，workflow 后续步骤不执行（不提交、不打包、不发布），
且 run_daily 会删除 docs/status.json，绝不沿用旧文件冒充本轮。

只查结构与一致性，不查「数据是不是最新」——分源失败（降级/失败/未知）是合法发布形态：
页面照常显示、status.json 如实标 partial_failure/degraded 并给出 warnings，
门禁的职责是保证这份如实记录本身可信（可解析、来源完整、时间与本轮构建/页面一致、无敏感信息），
不是把部分失败误报成全绿、也不是因部分失败拦截整站发布。

用法：python scripts/validate_publish.py            # 按当前时刻查（默认新鲜度窗 30 分钟）
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from util import DATA, DOCS, ROOT, json_read, now_utc  # noqa: E402

# status.json 允许出现的顶层字段与每源字段（白名单：多一个带路径/URL/原始错误的字段就拦）
TOP_FIELDS = {
    "schema_version", "generated_at", "generated_at_utc", "timezone",
    "page_date", "hero_gold_date", "data_date", "board_generated_at_utc",
    "manifest_run_at", "overall_status", "all_ok", "valid", "counts",
    "fetch_counts", "warnings", "sources",
}
SOURCE_FIELDS = {
    "key", "label", "group", "freq", "freq_label", "ttl_days", "status",
    "status_label", "fetch_status", "latest_data_date", "last_attempt",
    "last_success", "rows", "reason",
}
EFFECTIVE_STATUSES = {"ok", "cached", "not_due_low_frequency", "degraded",
                      "failed", "manual", "unknown"}


def _expected_sources() -> dict[str, dict]:
    """独立于 status.json，按 registry + 台账 + 磁盘文件重算每个源应有的状态。"""
    import build_status
    import build_status_json as bsj
    from manifest import FREQ_LABEL, MANIFEST, registry

    items = {}
    if MANIFEST.exists():
        try:
            items = json_read(MANIFEST).get("items", {}) or {}
        except Exception:  # noqa: BLE001
            items = {}
    meta = build_status.interface_order()
    out: dict[str, dict] = {}
    for key, spec in registry().items():
        item = items.get(key) or {}
        freq = item.get("freq") or spec.get("freq", "d")
        path = (ROOT / item["path"]) if item.get("path") else None
        info = build_status.probe(path) if path is not None else {}
        has_data = bsj.has_readable_data(info)
        has_success = bsj.norm_iso(item.get("last_success")) is not None
        eff, _reason = bsj.classify(item.get("status"), has_success=has_success,
                                    has_data=has_data, freq=freq)
        out[key] = dict(
            status=eff, fetch_status=item.get("status"), freq=freq,
            freq_label=FREQ_LABEL.get(freq, freq),
            ttl_days=item.get("ttl_days", spec.get("ttl_days")),
            latest_data_date=info.get("last_date") or None,
            rows=info.get("rows") or None,
            last_attempt=bsj.norm_iso(item.get("last_attempt")),
            last_success=bsj.norm_iso(item.get("last_success")),
            label=bsj.desensitize(item.get("label") or meta.get(key, {}).get("label")
                                  or spec.get("label", key)),
            group=spec.get("group", key.split(":", 1)[0]),
        )
    return out


def validate(now: datetime | None = None, max_age: timedelta | None = timedelta(minutes=30),
             docs_dir: Path | None = None, board_path: Path | None = None) -> list[str]:
    """返回错误列表（空 = 可发布）。now/max_age 供离线测试注入固定时钟。"""
    import build_status_json as bsj

    errors: list[str] = []
    now = now or now_utc()
    docs_dir = docs_dir or DOCS
    board_path = board_path or (DATA / "board.json")
    status_path = docs_dir / "status.json"
    status_html_path = docs_dir / "status.html"
    index_path = docs_dir / "index.html"

    # ---- board.json 本轮可解析、hero 日期存在
    try:
        board = json_read(board_path)
    except Exception:  # noqa: BLE001
        return ["data/board.json 不可解析"]
    hero_date = (board.get("hero") or {}).get("gold", {}).get("date")
    if not hero_date:
        errors.append("board.json 缺少 hero.gold.date")
    board_dt = bsj.parse_board_time(board.get("generated_at"))
    if board_dt is None:
        errors.append("board.json generated_at 不可解析")

    # ---- status.json 存在且可解析（不存在 = 本轮没同批生成，绝不沿用旧文件放行）
    if not status_path.exists():
        return errors + ["docs/status.json 缺失（未与页面同批构建）"]
    try:
        status_text = status_path.read_text(encoding="utf-8")
        status = json.loads(status_text)
    except Exception:  # noqa: BLE001
        return errors + ["docs/status.json 不可解析"]

    # ---- 敏感信息（全文扫描；白名单字段之外的值也扫）
    if bsj.contains_sensitive(status_text):
        errors.append("docs/status.json 含敏感信息（凭据/IP/本机路径/URL）模式")

    extra_top = set(status) - TOP_FIELDS
    if extra_top:
        errors.append(f"status.json 顶层含未允许字段：{sorted(extra_top)}")

    # ---- 时间：显式时区、新鲜、与本轮 board 一致、页面数据日一致
    gen_dt = bsj._parse_iso(status.get("generated_at"))  # noqa: SLF001 - 同包内部解析
    if gen_dt is None or "+" not in str(status.get("generated_at", "")) \
            and not str(status.get("generated_at", "")).endswith("Z"):
        errors.append("status.json generated_at 缺失、不可解析或无显式时区")
    else:
        ga_utc = bsj.norm_iso(status.get("generated_at_utc"))
        if ga_utc is None or bsj._parse_iso(ga_utc) != gen_dt.astimezone(timezone.utc):  # noqa: SLF001
            errors.append("status.json generated_at 与 generated_at_utc 不一致")
        if max_age is not None:
            if abs((now - gen_dt).total_seconds()) > max_age.total_seconds():
                errors.append("status.json 不是本轮构建产物（generated_at 距校验时刻过久）")
            if board_dt is not None and \
                    abs((gen_dt - board_dt).total_seconds()) > max_age.total_seconds():
                errors.append("status.json generated_at 与 board.json generated_at 不一致（非同一轮构建）")
    if status.get("board_generated_at_utc") and board_dt is not None:
        if bsj._parse_iso(status["board_generated_at_utc"]) != board_dt:
            errors.append("status.json board_generated_at_utc 与 board.json 不一致")
    for f in ("page_date", "hero_gold_date", "data_date"):
        if hero_date and status.get(f) != hero_date:
            errors.append(f"status.json {f} 与 hero.gold.date 不一致")

    # ---- 来源完整：与 registry 逐项比对（增删源、漏 FRED 某项、状态/数据日被篡改都会拦）
    expected = _expected_sources()
    sources = status.get("sources")
    if not isinstance(sources, list):
        errors.append("status.json sources 不是数组")
        sources = []
    seen: dict[str, dict] = {}
    for s in sources:
        if not isinstance(s, dict) or not s.get("key"):
            errors.append("status.json sources 含无 key 条目")
            continue
        if s["key"] in seen:
            errors.append(f"status.json 源重复：{s['key']}")
        seen[s["key"]] = s
        extra = set(s) - SOURCE_FIELDS
        if extra:
            errors.append(f"{s['key']} 含未允许字段：{sorted(extra)}")
    missing = sorted(set(expected) - set(seen))
    extra_src = sorted(set(seen) - set(expected))
    if missing:
        errors.append(f"status.json 缺少 {len(missing)} 个源：{missing[:5]}")
    if extra_src:
        errors.append(f"status.json 多出未登记源 {len(extra_src)} 个：{extra_src[:5]}")
    for key, exp in expected.items():
        s = seen.get(key)
        if s is None:
            continue
        for field in ("status", "fetch_status", "freq", "freq_label", "ttl_days",
                      "latest_data_date", "rows", "last_attempt", "last_success",
                      "label", "group"):
            if s.get(field) != exp[field]:
                errors.append(f"{key} {field} 与台账/磁盘重算不一致")
        if s.get("status") not in EFFECTIVE_STATUSES:
            errors.append(f"{key} status 非预期枚举：{s.get('status')}")
        if not s.get("reason"):
            errors.append(f"{key} 缺脱敏原因 reason")

    # ---- 汇总不得误报全绿
    counts: dict[str, int] = {}
    for s in sources:
        if isinstance(s, dict):
            counts[s.get("status")] = counts.get(s.get("status"), 0) + 1
    if status.get("counts") != counts:
        errors.append("status.json counts 与 sources 不一致")
    bad = counts.get("failed", 0) + counts.get("degraded", 0) + counts.get("unknown", 0)
    if bad and (status.get("all_ok") is True or status.get("overall_status") == "ok"):
        errors.append("status.json 存在失败/降级/未知源却报全绿（all_ok/overall_status=ok）")
    exp_overall = "partial_failure" if counts.get("failed") else (
        "degraded" if (counts.get("degraded") or counts.get("unknown")) else "ok")
    if status.get("overall_status") != exp_overall:
        errors.append("status.json overall_status 与 sources 汇总不一致")
    warn_keys = {w.get("key") for w in status.get("warnings", []) if isinstance(w, dict)}
    exp_warn = {s.get("key") for s in sources if isinstance(s, dict)
                and s.get("status") in ("degraded", "failed", "unknown")}
    if warn_keys != exp_warn:
        errors.append("status.json warnings 与失败/降级/未知源清单不一致")

    # ---- 页面同批：首页内嵌本轮 payload、状态页带本轮生成时刻
    if not index_path.exists() or index_path.stat().st_size == 0:
        errors.append("docs/index.html 缺失或为空")
    else:
        idx = index_path.read_text(encoding="utf-8", errors="replace")
        if board.get("generated_at_local") and board["generated_at_local"] not in idx:
            errors.append("docs/index.html 未内嵌本轮 board.json（generated_at_local 不匹配）")
        if hero_date and hero_date not in idx:
            errors.append("docs/index.html 未出现 hero.gold.date 页面数据日")
    if not status_html_path.exists() or status_html_path.stat().st_size == 0:
        errors.append("docs/status.html 缺失或为空")
    else:
        sht = status_html_path.read_text(encoding="utf-8", errors="replace")
        # SVG 命名空间是页面骨架的固定字面量，不是外泄的 URL，扫描前剔除
        sht_scan = sht.replace("http://www.w3.org/2000/svg", "")
        if bsj.contains_sensitive(sht_scan):
            errors.append("docs/status.html 含敏感信息模式")
        if gen_dt is not None:
            stamp = gen_dt.astimezone(bsj.TZ8).strftime("%Y-%m-%d %H:%M")
            if stamp not in sht:
                errors.append("docs/status.html 生成时刻与 status.json 不一致（非同批构建）")

    return errors


def gate(docs_dir: Path | None = None, **kw) -> None:
    """硬门禁：有错 → 删除 docs/status.json（不沿用旧文件）并以 SystemExit(1) 阻止发布。"""
    docs_dir = docs_dir or DOCS
    errors = validate(docs_dir=docs_dir, **kw)
    if errors:
        (docs_dir / "status.json").unlink(missing_ok=True)
        for e in errors:
            print(f"✗ 发布校验失败：{e}", flush=True)
        raise SystemExit(1)
    print("✓ 发布前硬校验通过：status.json / 首页 / 状态页同批且一致", flush=True)


def main() -> None:
    gate()


if __name__ == "__main__":
    main()
