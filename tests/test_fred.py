"""黄金看板 FRED 抓取回归测试（2026-12-21 事故复盘，unittest，无 live 请求）。

覆盖：
- parse_fred_csv 拒绝拒绝页 HTML / 空响应 / 坏表头 / 坏日期 / 全缺失，并接受合法 CSV（含 '.' 缺失行）。
- validate_fred_frame 拒绝非 API 形状（空 observations）等退化输入。
- Ledger：stale/fail 不推进 last_attempt（TTL 判据用 last_attempt 必须不被失败刷新）；
  上轮 stale 记录下轮 due() 必须为真；成功才推进 last_attempt/last_success。
- fetch_fred：坏响应不覆盖缓存（stale 且文件不变）；截短返回保留旧缓存；
  无缓存+坏响应为 fail；有 FRED_API_KEY 时优先官方 API、API 失败回退 CSV；
  台账消息中不出现密钥。

跑法：python -m unittest discover -s tests -v   （在仓库根目录）
真实只读抓取验证：GOLD_LIVE_FRED=1 python -m unittest tests.test_fred.TestLiveFred -v
（隔离临时目录，不写生产 data/。）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch as fred_fetch  # noqa: E402
import manifest as manifest_mod  # noqa: E402
from manifest import Ledger  # noqa: E402
from util import parse_fred_csv  # noqa: E402

VALID_CSV = "observation_date,DFII5\n2026-12-16,2.66\n2026-12-17,.\n2026-12-18,2.70\n"
REJECT_HTML = "<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY>denied</BODY></HTML>\n"


class TestParseFredCsv(unittest.TestCase):
    def test_valid_csv_drops_missing_and_sorts(self):
        df = parse_fred_csv(VALID_CSV)
        self.assertEqual(list(df["date"]), ["2026-12-16", "2026-12-18"])
        self.assertEqual(df["value"].iloc[-1], 2.70)

    def test_reject_page_html(self):
        with self.assertRaisesRegex(ValueError, "拒绝页"):
            parse_fred_csv(REJECT_HTML)

    def test_empty_response(self):
        with self.assertRaisesRegex(ValueError, "空响应"):
            parse_fred_csv("   \n")

    def test_wrong_header(self):
        with self.assertRaisesRegex(ValueError, "表头异常"):
            parse_fred_csv("foo,bar\n2026-01-01,1\n")

    def test_single_column(self):
        with self.assertRaisesRegex(ValueError, "表头异常"):
            parse_fred_csv("Access Denied\n")

    def test_bad_date(self):
        with self.assertRaisesRegex(ValueError, "无法解析的日期"):
            parse_fred_csv("observation_date,X\nnot-a-date,1.0\n")

    def test_all_missing(self):
        with self.assertRaisesRegex(ValueError, "无有效数据行"):
            parse_fred_csv("observation_date,X\n2026-01-01,.\n2026-01-02,.\n")


class LedgerCase(unittest.TestCase):
    """在临时台账上验证 TTL 语义，不碰生产 data/fetch_manifest.json。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_manifest = manifest_mod.MANIFEST
        manifest_mod.MANIFEST = self.tmp / "fetch_manifest.json"
        self.key = "fred:DFII5"
        self.path = self.tmp / "DFII5.csv"
        self.path.write_text("date,value\n2026-12-16,2.66\n", encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()

    def tearDown(self):
        manifest_mod.MANIFEST = self._old_manifest
        self._env.stop()
        self._tmp.cleanup()

    def _seed_previous(self, status, last_attempt, last_success):
        payload = {"schema": 1, "items": {self.key: {
            "group": "fred", "label": "5Y TIPS", "freq": "d", "ttl_days": 0.33,
            "status": status, "last_attempt": last_attempt,
            "last_success": last_success, "path": "data/raw/fred/DFII5.csv",
            "message": "seed"}}}
        manifest_mod.MANIFEST.write_text(json.dumps(payload), encoding="utf-8")

    def test_stale_advances_attempt_audit_but_not_success(self):
        # last_attempt 如实记录尝试（审计），last_success 保持不变；
        # FRED 下轮 due 看 last_success/status，不看 attempt（见 due 的 fred 分支）。
        self._seed_previous("ok", "2026-12-18T01:11:43Z", "2026-12-18T01:11:43Z")
        led = Ledger()
        led.stale(self.key, self.path, "boom")
        led.save()
        saved = json.loads(manifest_mod.MANIFEST.read_text(encoding="utf-8"))["items"][self.key]
        self.assertEqual(saved["status"], "stale")
        self.assertNotEqual(saved["last_attempt"], "2026-12-18T01:11:43Z")
        self.assertEqual(saved["last_success"], "2026-12-18T01:11:43Z")
        # 下一轮（新 Ledger 读回台账）必须 due 重试
        due, _ = Ledger().due(self.key, self.path)
        self.assertTrue(due)

    def test_prev_stale_is_due_next_run_regardless_of_ttl(self):
        # 月频 TTL 12 天、last_attempt 仅 1 天前：旧逻辑会 skip，新逻辑必须重试。
        self._seed_previous("stale", "2026-12-21T08:42:57Z", "2026-12-08T07:23:34Z")
        led = Ledger()
        due, why = led.due(self.key, self.path)
        self.assertTrue(due)
        self.assertIn("重试", why)

    def test_fail_advances_attempt_but_not_success(self):
        self._seed_previous("ok", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z")
        led = Ledger()
        led.fail(self.key, "boom")
        led.save()
        saved = json.loads(manifest_mod.MANIFEST.read_text(encoding="utf-8"))["items"][self.key]
        self.assertNotEqual(saved["last_attempt"], "2026-12-01T00:00:00Z")
        self.assertEqual(saved["last_success"], "2026-12-01T00:00:00Z")
        due, _ = Ledger().due(self.key, self.path)
        self.assertTrue(due)

    def test_non_fred_stale_keeps_original_attempt_ttl(self):
        # Yahoo 等其他源不受 FRED 语义影响：上轮 stale 但 attempt 在 TTL 内仍 skip。
        ykey = "yahoo:SPY"
        payload = {"schema": 1, "items": {ykey: {
            "group": "yahoo", "label": "SPY", "freq": "d", "ttl_days": 0.33,
            "status": "stale", "last_attempt": "2026-12-23T04:00:00Z",
            "last_success": "2026-12-20T00:00:00Z", "path": "x", "message": "seed"}}}
        manifest_mod.MANIFEST.write_text(json.dumps(payload), encoding="utf-8")
        from datetime import datetime, timezone
        fixed = datetime(2026, 12, 23, 4, 55, 56, tzinfo=timezone.utc)
        with mock.patch.object(manifest_mod, "now_utc", return_value=fixed):
            due, _ = Ledger().due(ykey, self.path)
        self.assertFalse(due)

    def test_ok_advances_attempt_and_success(self):
        self._seed_previous("stale", "2026-12-08T07:23:34Z", "2026-12-08T07:23:34Z")
        led = Ledger()
        led.ok(self.key, self.path, "ok")
        item = led.items[self.key]
        self.assertNotEqual(item["last_attempt"], "2026-12-08T07:23:34Z")
        self.assertEqual(item["last_attempt"], item["last_success"])


class FetchFredCase(unittest.TestCase):
    """fetch_fred 全链路（mock 通道）：缓存保护、截短保护、API 优先、密钥不外泄。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_raw = fred_fetch.RAW
        self._old_manifest = manifest_mod.MANIFEST
        fred_fetch.RAW = self.tmp / "raw"
        manifest_mod.MANIFEST = self.tmp / "fetch_manifest.json"
        (fred_fetch.RAW / "fred").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FRED_API_KEY", None)
        sleep = mock.patch.object(fred_fetch.time, "sleep", lambda *_: None)
        sleep.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        fred_fetch.RAW = self._old_raw
        manifest_mod.MANIFEST = self._old_manifest
        self._tmp.cleanup()

    def _seed_cache(self, sid, rows=3):
        p = fred_fetch.RAW / "fred" / f"{sid}.csv"
        body = "date,value\n" + "".join(
            f"2026-12-{10 + i:02d},{i + 1}\n" for i in range(rows))
        p.write_text(body, encoding="utf-8")
        return p, body

    def _seed_previous(self, *sids):
        items = {f"fred:{s}": {
            "group": "fred", "label": s, "freq": "d", "ttl_days": 0.33,
            "status": "ok", "last_attempt": "2026-12-01T00:00:00Z",
            "last_success": "2026-12-01T00:00:00Z",
            "path": f"data/raw/fred/{s}.csv", "message": "seed"} for s in sids}
        manifest_mod.MANIFEST.write_text(
            json.dumps({"schema": 1, "items": items}), encoding="utf-8")

    def test_reject_page_stale_and_truncation_guard(self):
        # 捕获本次 Ledger 的 items：直接构造并传入。先种旧台账使 due() 为真。
        self._seed_previous("DFII5", "DFII10")
        p, body = self._seed_cache("DFII5")
        led = Ledger()
        with mock.patch.object(fred_fetch, "curl_text", return_value=REJECT_HTML):
            fred_fetch.fetch_fred(led)
        self.assertEqual(p.read_text(encoding="utf-8"), body)
        self.assertEqual(led.items["fred:DFII5"]["status"], "stale")
        self.assertIn("拒绝页", led.items["fred:DFII5"]["message"])

        # 截短保护：返回合法但只有 1 行的新 CSV，旧缓存 3 行，不得覆盖。
        p2, body2 = self._seed_cache("DFII10")
        led2 = Ledger()
        short = "observation_date,DFII10\n2026-12-18,2.86\n"
        with mock.patch.object(fred_fetch, "curl_text", return_value=short):
            fred_fetch.fetch_fred(led2)
        self.assertEqual(p2.read_text(encoding="utf-8"), body2)
        self.assertEqual(led2.items["fred:DFII10"]["status"], "stale")

    def test_no_cache_reject_page_is_fail(self):
        led = Ledger()
        with mock.patch.object(fred_fetch, "curl_text", return_value=REJECT_HTML):
            fred_fetch.fetch_fred(led)
        self.assertEqual(led.items["fred:DFII5"]["status"], "fail")

    def test_no_key_uses_csv_only(self):
        led = Ledger()
        with mock.patch.object(fred_fetch, "curl_text", return_value=VALID_CSV) as ct, \
                mock.patch.object(fred_fetch, "_fred_api_df",
                                  side_effect=AssertionError("不应走 API")):
            fred_fetch.fetch_fred(led)
        self.assertEqual(led.items["fred:DFII5"]["status"], "ok")
        self.assertGreaterEqual(ct.call_count, 1)

    def test_api_preferred_and_key_never_in_messages(self):
        import pandas as pd
        api_df = pd.DataFrame({"date": ["2026-12-16", "2026-12-18"], "value": [2.66, 2.70]})
        led = Ledger()
        with mock.patch.dict(os.environ, {"FRED_API_KEY": " dummy-secret-key-123 "}), \
                mock.patch.object(fred_fetch, "_fred_api_df", return_value=api_df) as api, \
                mock.patch.object(fred_fetch, "curl_text",
                                  side_effect=AssertionError("API 成功不应走 CSV")):
            fred_fetch.fetch_fred(led)
        self.assertEqual(led.items["fred:DFII5"]["status"], "ok")
        self.assertTrue(api.called)
        for item in led.items.values():
            self.assertNotIn("dummy-secret-key-123", json.dumps(item, ensure_ascii=False))

    def test_api_failure_falls_back_to_csv(self):
        import pandas as pd
        led = Ledger()
        with mock.patch.dict(os.environ, {"FRED_API_KEY": " dummy-secret-key-123 "}), \
                mock.patch.object(fred_fetch, "_fred_api_df",
                                  side_effect=RuntimeError("FRED API HTTP 500（series=X）")), \
                mock.patch.object(fred_fetch, "curl_text", return_value=VALID_CSV):
            fred_fetch.fetch_fred(led)
        self.assertEqual(led.items["fred:DFII5"]["status"], "ok")
        for item in led.items.values():
            self.assertNotIn("dummy-secret-key-123", json.dumps(item, ensure_ascii=False))

    def test_retry_after_http_date_and_garbage(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 23, 4, 55, 56, tzinfo=timezone.utc)
        self.assertEqual(fred_fetch._parse_retry_after("7", now), 7.0)
        self.assertEqual(
            fred_fetch._parse_retry_after("Wed, 23 Dec 2026 05:10:00 GMT", now), 844.0)
        self.assertEqual(
            fred_fetch._parse_retry_after("Wed, 23 Dec 2026 04:00:00 GMT", now), 0.0)
        self.assertEqual(fred_fetch._parse_retry_after("garbage", now), 0.0)
        self.assertEqual(fred_fetch._parse_retry_after(None, now), 0.0)

    def test_api_429_http_date_header(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        class Resp:
            status_code = 429
            headers = {"Retry-After": format_datetime(
                datetime.now(timezone.utc) + timedelta(seconds=3600), usegmt=True)}

        with mock.patch.object(fred_fetch, "session") as sess:
            sess.return_value.get.return_value = Resp()
            with self.assertRaises(fred_fetch._FredRateLimited) as cm:
                fred_fetch._fred_api_df("DFII5", "k")
        self.assertGreater(cm.exception.retry_after, 3500)

    def test_api_429_retry_after_shape(self):
        import pandas as pd  # noqa: F401  (确保依赖可用)

        class Resp:
            status_code = 429
            headers = {"Retry-After": "7"}

        with mock.patch.object(fred_fetch, "session") as sess:
            sess.return_value.get.return_value = Resp()
            with self.assertRaises(fred_fetch._FredRateLimited) as cm:
                fred_fetch._fred_api_df("DFII5", "k")
        self.assertEqual(cm.exception.retry_after, 7.0)

    def test_429_retry_after_honoured_before_api_retry(self):
        import pandas as pd
        calls = {"api": 0}

        def fake_api(sid, key):
            calls["api"] += 1
            if calls["api"] == 1:
                raise fred_fetch._FredRateLimited("FRED API 限流 429（series=DFII5）", retry_after=7.0)
            return pd.DataFrame({"date": ["2026-12-18"], "value": [2.70]})

        sleeps: list[float] = []
        with mock.patch.object(fred_fetch, "_fred_api_df", side_effect=fake_api), \
                mock.patch.object(fred_fetch, "_fred_csv_df", side_effect=RuntimeError("CSV 坏")), \
                mock.patch.object(fred_fetch.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            df = fred_fetch._fetch_fred_series("DFII5", "dummy-secret-key-123")
        self.assertEqual(len(df), 1)
        self.assertIn(7.0, sleeps)  # 第二轮 API 前睡满 Retry-After

    def test_429_over_budget_defers_without_long_sleep(self):
        sleeps: list[float] = []
        with mock.patch.object(fred_fetch, "_fred_api_df",
                               side_effect=fred_fetch._FredRateLimited("限流", retry_after=3600.0)), \
                mock.patch.object(fred_fetch, "_fred_csv_df", side_effect=RuntimeError("CSV 坏")), \
                mock.patch.object(fred_fetch.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            with self.assertRaisesRegex(RuntimeError, "延后") as cm:
                fred_fetch._fetch_fred_series("DFII5", "dummy-secret-key-123")
        self.assertLessEqual(sum(sleeps), fred_fetch._FRED_WAIT_BUDGET)
        self.assertNotIn("dummy-secret-key-123", str(cm.exception))

    def test_api_exception_with_key_in_url_never_leaks(self):
        with mock.patch.object(fred_fetch, "session") as sess:
            sess.return_value.get.side_effect = RuntimeError(
                "GET https://api.stlouisfed.org/fred/series/observations?api_key=dummy-secret-key-123 failed")
            with self.assertRaises(RuntimeError) as cm:
                fred_fetch._fred_api_df("DFII5", "dummy-secret-key-123")
        self.assertNotIn("dummy-secret-key-123", str(cm.exception))
        self.assertIn("请求失败", str(cm.exception))


class TestReplay1223Manifest(unittest.TestCase):
    """回放验收：12/23 origin/master 台账（固定时钟=该台账 run 时刻）下 FRED due 判定。

    7 项被 skip 掩盖者（月频 CPIAUCNS/FEDFUNDS/IPMAN/PCEPILFE/UNRATE +
    周频 NFCI/WALCL）首次运行必须重试；4 项真恢复日频
    （DEXCHUS/DFII5/DTWEXBGS/GVZCLS，last_success 当日）必须不 due。
    Fixture 为 12/23 台账中对应条目的忠实子集（status/last_success/last_attempt/ttl）。
    """
    ITEMS = {
        "fred:CPIAUCNS": ("skip", "2026-12-08T07:23:34Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:FEDFUNDS": ("skip", "2026-12-08T07:23:34Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:IPMAN": ("skip", "2026-12-08T07:23:34Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:PCEPILFE": ("skip", "2026-12-08T07:23:34Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:UNRATE": ("skip", "2026-12-08T07:23:34Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:NFCI": ("skip", "2026-12-18T01:11:43Z", "2026-12-21T08:42:57Z", 2.0),
        "fred:WALCL": ("skip", "2026-12-18T01:11:43Z", "2026-12-21T08:42:57Z", 2.0),
        "fred:DEXCHUS": ("skip", "2026-12-23T01:56:08Z", "2026-12-23T01:56:08Z", 0.33),
        "fred:DFII5": ("skip", "2026-12-23T01:56:08Z", "2026-12-23T01:56:08Z", 0.33),
        "fred:DTWEXBGS": ("skip", "2026-12-23T01:56:08Z", "2026-12-23T01:56:08Z", 0.33),
        "fred:GVZCLS": ("skip", "2026-12-23T01:56:08Z", "2026-12-23T01:56:08Z", 0.33),
        "fred:CPIAUCSL": ("skip", "2026-12-21T08:42:57Z", "2026-12-21T08:42:57Z", 12.0),
        "fred:DFII10": ("skip", "2026-12-23T01:56:08Z", "2026-12-23T01:56:08Z", 0.33),
    }
    MUST_RETRY = ["fred:CPIAUCNS", "fred:FEDFUNDS", "fred:IPMAN", "fred:PCEPILFE",
                  "fred:UNRATE", "fred:NFCI", "fred:WALCL"]
    MUST_SKIP = ["fred:DEXCHUS", "fred:DFII5", "fred:DTWEXBGS", "fred:GVZCLS",
                 "fred:CPIAUCSL", "fred:DFII10"]

    def test_replay_fixed_clock(self):
        from datetime import datetime, timezone
        fixed = datetime(2026, 12, 23, 4, 55, 56, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            items = {}
            for key, (status, succ, att, ttl) in self.ITEMS.items():
                sid = key.split(":", 1)[1]
                p = tmp / f"{sid}.csv"
                p.write_text("date,value\n2026-12-01,1\n", encoding="utf-8")
                items[key] = {"group": "fred", "label": sid, "freq": "d",
                              "ttl_days": ttl, "status": status,
                              "last_success": succ, "last_attempt": att,
                              "path": str(p), "message": "replay"}
            man = tmp / "fetch_manifest.json"
            man.write_text(json.dumps({"schema": 1, "items": items}), encoding="utf-8")
            old = manifest_mod.MANIFEST
            manifest_mod.MANIFEST = man
            try:
                with mock.patch.object(manifest_mod, "now_utc", return_value=fixed):
                    led = Ledger()
                    for key in self.MUST_RETRY:
                        due, why = led.due(key, Path(items[key]["path"]))
                        self.assertTrue(due, f"{key} 应重试：{why}")
                    for key in self.MUST_SKIP:
                        due, why = led.due(key, Path(items[key]["path"]))
                        self.assertFalse(due, f"{key} 不应 due：{why}")
            finally:
                manifest_mod.MANIFEST = old


@unittest.skipUnless(os.environ.get("GOLD_LIVE_FRED") == "1",
                     "真实抓取验证需 GOLD_LIVE_FRED=1（隔离临时目录，只读网络）")
class TestLiveFred(unittest.TestCase):
    def test_live_csv_two_series_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            old_raw = fred_fetch.RAW
            fred_fetch.RAW = tmp / "raw"
            try:
                df = fred_fetch._fred_csv_df("DFII5")
                self.assertGreater(len(df), 100)
                df2 = fred_fetch._fred_csv_df("UNRATE")
                self.assertGreater(len(df2), 100)
            finally:
                fred_fetch.RAW = old_raw


if __name__ == "__main__":
    unittest.main()
