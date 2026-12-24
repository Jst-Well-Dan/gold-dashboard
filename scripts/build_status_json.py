"""生成 docs/status.json：与 docs/status.html 同批构建、发布的机器可读状态。

字段约定（只允许安全字段，见 validate_publish.py 的白名单校验）：
- generated_at        本轮构建时间，显式时区（+08:00）；generated_at_utc 为同一时刻 UTC 口径
- page_date / hero_gold_date / data_date
                      页面数据日，恒等于 data/board.json 的 hero.gold.date
- board_generated_at_utc / manifest_run_at
                      本轮 board.json 与台账运行的时刻（带时区），供发布门禁比对一致性
- overall_status      ok | degraded | partial_failure（有失败/降级/未知时绝不报 ok）
- counts / fetch_counts
                      按有效状态 / 台账原始状态的计数
- sources[]           registry() 全量接口（当前 41 个，含全部 FRED 各项），每项含：
                      key/label/group/freq/freq_label/ttl_days、
                      status（有效状态）/status_label/fetch_status（台账原始状态）、
                      latest_data_date（磁盘文件里最后一条数据的日期）、
                      last_attempt/last_success、rows、reason（脱敏后的固定口径原因）

有效状态分类（不能用 skip 或页面日期掩盖失败）：
- ok                    本轮抓取成功且数据文件可读
- cached                skip 且有可核实的历史成功与数据文件（日/周频 TTL 内合法缓存）
- not_due_low_frequency skip 且有可核实缓存、月/季/年频未到 TTL（低频未到期）
- degraded              stale：本轮失败、沿用旧缓存
- failed                fail：本轮失败且无可用缓存
- manual                手工维护数据
- unknown               无台账记录 / 无历史成功 / 数据文件缺失或不可读，无法核实

reason 一律由状态派生的固定文案，绝不拷贝台账 message——后者可能内嵌原始错误、
URL（含 api_key）、本机路径或 IP。status.html 对 stale/fail 行用同一固定口径。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from util import DATA, DOCS, ROOT, json_read, log, now_utc

TZ8 = timezone(timedelta(hours=8))  # 与 status.html 页面口径一致（北京时间）

BOARD_JSON = DATA / "board.json"
MANIFEST_JSON = DATA / "fetch_manifest.json"

STATUS_LABEL_ZH = {
    "ok": "成功",
    "cached": "合法缓存",
    "not_due_low_frequency": "低频未到期",
    "degraded": "降级",
    "failed": "失败",
    "manual": "手工维护",
    "unknown": "未知",
}

# 敏感信息模式：本机路径 / IP / URL / 凭据键值。desensitize 与发布校验共用同一口径。
SENSITIVE_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd)\s*[:=][^\s&'\",;]*"),
    re.compile(r"https?://\S+"),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"),
    re.compile(r"[A-Za-z]:[\\/][^\s'\",;]*"),
    re.compile(r"(?:~[/\\]|/home/[^/\s'\"]+|/Users/[^/\s'\"]+)[^\s'\",;]*"),
    re.compile(r"file://\S+"),
]


def desensitize(text: str) -> str:
    """把任意文本压成不含凭据/IP/本机路径/URL/原始错误的短语。"""
    out = str(text or "")
    for pat in SENSITIVE_PATTERNS:
        out = pat.sub("[已脱敏]", out)
    return out.strip()


def contains_sensitive(text: str) -> bool:
    return any(pat.search(text or "") for pat in SENSITIVE_PATTERNS)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_offset(dt: datetime) -> str:
    return dt.astimezone(TZ8).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _parse_iso(s) -> datetime | None:
    if not isinstance(s, str) or not s.strip():
        return None
    t = s.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M UTC",
                "%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(t.replace("+08:00", "+0800").replace("+00:00", "+0000"), fmt) \
                if "%z" in fmt else datetime.strptime(t, fmt)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(t)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def norm_iso(s) -> str | None:
    dt = _parse_iso(s)
    return _iso_z(dt) if dt is not None else None


def parse_board_time(s) -> datetime | None:
    """board.json generated_at 口径：'2026-12-24 05:00 UTC'（分钟精度）或 ISO。"""
    return _parse_iso(s)


def has_readable_data(info: dict) -> bool:
    """probe 结果是否算「可读且有数据」：有数据日期且有行数或文件体积。

    JSON 类接口（如 WGC 相关性矩阵）没有 tableData.rows 的行数概念，
    rows=0 是正常形状，不能据此判未知——有日期 + 有体积即视为可读。
    """
    return bool(info.get("last_date")) and bool(info.get("rows") or info.get("size_kb"))


def classify(fetch_status: str | None, *, has_success: bool, has_data: bool,
             freq: str) -> tuple[str, str]:
    """(台账原始状态, 是否有历史成功, 数据文件是否可读且有数据行, 频率) → (有效状态, 脱敏原因)。"""
    if fetch_status == "manual":
        return "manual", "手工维护数据，不由自动抓取更新"
    if fetch_status == "fail":
        return "failed", "本轮抓取失败且无可用缓存"
    if fetch_status == "stale":
        return "degraded", "本轮抓取失败，沿用旧缓存"
    if fetch_status == "ok":
        if has_data:
            return "ok", "抓取成功"
        return "unknown", "台账标记成功但无可读数据文件，无法核实"
    if fetch_status == "skip":
        if not has_data:
            return "unknown", "TTL 内跳过但无可读数据文件，无法核实缓存"
        if not has_success:
            return "unknown", "无可核实的历史成功记录，不能视为合法缓存"
        if freq in ("m", "q", "a"):
            return "not_due_low_frequency", "低频数据未到刷新周期，TTL 内合法缓存"
        return "cached", "TTL 内合法缓存，未到刷新周期"
    return "unknown", "无台账记录，状态未知"


def build_payload(now: datetime | None = None) -> dict:
    """读 board.json + fetch_manifest.json + 磁盘数据文件，组装 status.json 内容（不落盘）。"""
    now = now or now_utc()
    import build_status  # 延迟导入：build_status 在 build() 末尾回调本模块，避免循环
    from manifest import FREQ_LABEL, MANIFEST, registry

    board_path = BOARD_JSON
    payload_board = json_read(board_path)  # 不可解析 → 抛错，本轮不落任何新 status.json
    hero_date = (payload_board.get("hero") or {}).get("gold", {}).get("date")
    if not hero_date:
        raise ValueError("board.json 缺少 hero.gold.date，无法生成 status.json")

    manifest_payload = None
    man_path = MANIFEST_JSON
    # manifest 模块的 MANIFEST 可能被测试重定向；以函数内导入为准（与 build_status 同源）
    if MANIFEST.exists():
        try:
            manifest_payload = json_read(MANIFEST)
        except Exception:  # noqa: BLE001
            manifest_payload = None
    items = (manifest_payload or {}).get("items", {}) or {}
    run = (manifest_payload or {}).get("run", {}) or {}

    meta = build_status.interface_order()
    reg = registry()

    sources: list[dict] = []
    for key in reg:
        spec = reg[key]
        item = items.get(key) or {}
        freq = item.get("freq") or spec.get("freq", "d")
        raw_status = item.get("status")
        ttl_days = item.get("ttl_days", spec.get("ttl_days"))
        path = (ROOT / item["path"]) if item.get("path") else None
        info = build_status.probe(path) if path is not None else {}
        has_data = has_readable_data(info)
        has_success = norm_iso(item.get("last_success")) is not None
        eff, reason = classify(raw_status, has_success=has_success,
                               has_data=has_data, freq=freq)
        sources.append({
            "key": key,
            "label": desensitize(item.get("label") or meta.get(key, {}).get("label") or spec.get("label", key)),
            "group": spec.get("group", key.split(":", 1)[0]),
            "freq": freq,
            "freq_label": FREQ_LABEL.get(freq, freq),
            "ttl_days": ttl_days,
            "status": eff,
            "status_label": STATUS_LABEL_ZH.get(eff, eff),
            "fetch_status": raw_status,
            "latest_data_date": info.get("last_date") or None,
            "last_attempt": norm_iso(item.get("last_attempt")),
            "last_success": norm_iso(item.get("last_success")),
            "rows": info.get("rows") or None,
            "reason": reason,
        })

    counts: dict[str, int] = {}
    for s in sources:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    fetch_counts: dict[str, int] = {}
    for s in sources:
        k = s["fetch_status"] or "unknown"
        fetch_counts[k] = fetch_counts.get(k, 0) + 1

    if counts.get("failed"):
        overall = "partial_failure"
    elif counts.get("degraded") or counts.get("unknown"):
        overall = "degraded"
    else:
        overall = "ok"

    board_dt = parse_board_time(payload_board.get("generated_at"))
    warnings = [
        {"key": s["key"], "status": s["status"], "reason": s["reason"]}
        for s in sources if s["status"] in ("degraded", "failed", "unknown")
    ]

    return {
        "schema_version": 1,
        "generated_at": _iso_offset(now),
        "generated_at_utc": _iso_z(now),
        "timezone": "Asia/Shanghai",
        "page_date": hero_date,
        "hero_gold_date": hero_date,
        "data_date": hero_date,
        "board_generated_at_utc": _iso_z(board_dt) if board_dt else None,
        "manifest_run_at": norm_iso(run.get("at") or (manifest_payload or {}).get("updated_at")),
        "overall_status": overall,
        "all_ok": overall == "ok",
        "valid": True,
        "counts": counts,
        "fetch_counts": fetch_counts,
        "warnings": warnings,
        "sources": sources,
    }


def write_status_json(now: datetime | None = None, docs_dir: Path | None = None) -> Path:
    """同批落盘 docs/status.json。先删旧文件再写新文件：生成失败时绝不沿用旧样本冒充本轮。"""
    docs_dir = docs_dir or DOCS
    docs_dir.mkdir(parents=True, exist_ok=True)
    out = docs_dir / "status.json"
    out.unlink(missing_ok=True)
    payload = build_payload(now=now)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    if contains_sensitive(text):
        out.unlink(missing_ok=True)
        raise ValueError("status.json 含敏感信息模式，拒绝落盘")
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, out)
    log(f"  → docs/status.json（{round(out.stat().st_size / 1024)} KB，{len(payload['sources'])} 个源）")
    return out


if __name__ == "__main__":
    write_status_json()
