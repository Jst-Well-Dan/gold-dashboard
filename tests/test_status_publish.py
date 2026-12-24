"""status.json 生成与发布前硬校验测试（离线，临时目录，不碰生产 data/ 与 docs/）。

覆盖：有效状态分类（合法缓存/低频未到期/未知/降级/失败不能混同）、
来源完整（含全部 FRED 各项）、generated_at 显式时区、页面数据日 = hero.gold.date、
脱敏（原始错误/URL/IP/本机路径/凭据不进 status.json）、
门禁拦截（篡改页面日期、缺源、旧时间戳、敏感信息、误报全绿 → 失败且删文件）。

跑法：python -m unittest tests.test_status_publish -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_status_json as bsj  # noqa: E402
import manifest as manifest_mod  # noqa: E402
import validate_publish as vp  # noqa: E402
from manifest import registry  # noqa: E402

FIXED_NOW = datetime(2026, 12, 24, 5, 0, 55, tzinfo=timezone.utc)
EVIL = "GET https://api.example.com/x?api_key=dummy-secret-123 failed from 127.0.0.1 C:\\Users\\A\\secret.txt"


class TestClassify(unittest.TestCase):
    def test_ok_with_data(self):
        eff, _ = bsj.classify("ok", has_success=True, has_data=True, freq="d")
        self.assertEqual(eff, "ok")

    def test_ok_without_readable_data_is_unknown(self):
        eff, _ = bsj.classify("ok", has_success=True, has_data=False, freq="d")
        self.assertEqual(eff, "unknown")

    def test_skip_daily_is_cached(self):
        eff, _ = bsj.classify("skip", has_success=True, has_data=True, freq="d")
        self.assertEqual(eff, "cached")

    def test_skip_low_frequency_not_due(self):
        for freq in ("m", "q", "a"):
            eff, _ = bsj.classify("skip", has_success=True, has_data=True, freq=freq)
            self.assertEqual(eff, "not_due_low_frequency", freq)

    def test_skip_without_success_is_unknown_not_cached(self):
        eff, _ = bsj.classify("skip", has_success=False, has_data=True, freq="m")
        self.assertEqual(eff, "unknown")

    def test_skip_without_data_is_unknown(self):
        eff, _ = bsj.classify("skip", has_success=True, has_data=False, freq="d")
        self.assertEqual(eff, "unknown")

    def test_stale_degraded_fail_failed_manual(self):
        self.assertEqual(bsj.classify("stale", has_success=True, has_data=True, freq="d")[0], "degraded")
        self.assertEqual(bsj.classify("fail", has_success=False, has_data=False, freq="d")[0], "failed")
        self.assertEqual(bsj.classify("manual", has_success=False, has_data=True, freq="d")[0], "manual")
        self.assertEqual(bsj.classify(None, has_success=False, has_data=False, freq="d")[0], "unknown")


class TestDesensitize(unittest.TestCase):
    def test_evil_stripped(self):
        out = bsj.desensitize(EVIL)
        self.assertNotIn("dummy-secret-123", out)
        self.assertNotIn("127.0.0.1", out)
        self.assertNotIn("C:\\Users", out)
        self.assertNotIn("https://", out)
        self.assertNotIn("api.example.com", out)

    def test_reason_never_copies_raw_message(self):
        # classify 的 reason 是固定文案，与原始错误无关
        _, reason = bsj.classify("stale", has_success=True, has_data=True, freq="d")
        self.assertNotIn("http", reason)
        self.assertNotIn(EVIL, reason)


class Sandbox(unittest.TestCase):
    """临时 ROOT：board.json + 台账（子集）+ 少量数据文件；其余源应判 unknown。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.docs = self.tmp / "docs"
        self.docs.mkdir()
        # 数据文件：DFII5（skip 日频合法缓存）、UNRATE（skip 月频低频未到期）、
        # VIXCLS（stale 降级，台账 message 带恶意原始错误）、CPIAUCSL（fail）
        files = {
            "fred/DFII5.csv": "date,value\n2026-12-22,2.66\n2026-12-23,2.70\n",
            "fred/UNRATE.csv": "date,value\n2026-10-01,4.4\n2026-11-01,4.5\n",
            "fred/VIXCLS.csv": "date,value\n2026-12-22,14.0\n2026-12-23,15.0\n",
        }
        for rel, body in files.items():
            p = self.tmp / "data" / "raw" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        def item(status, sid, freq, ttl, path, extra=None):
            d = dict(group="fred", label=sid, freq=freq, ttl_days=ttl, status=status,
                     last_attempt="2026-12-24T02:11:15Z",
                     last_success="2026-12-24T02:11:15Z",
                     path=f"data/raw/{path}", message="seed")
            d.update(extra or {})
            return d

        items = {
            "fred:DFII5": item("skip", "DFII5", "d", 0.33, "fred/DFII5.csv"),
            "fred:UNRATE": item("skip", "UNRATE", "m", 12.0, "fred/UNRATE.csv"),
            "fred:VIXCLS": item("stale", "VIXCLS", "d", 0.33, "fred/VIXCLS.csv",
                                {"message": f"抓取失败，沿用旧数据：{EVIL}"}),
            "fred:CPIAUCSL": item("fail", "CPIAUCSL", "m", 12.0, "fred/CPIAUCSL.csv",
                                 {"last_success": None, "path": "data/raw/fred/CPIAUCSL.csv"}),
        }
        (self.tmp / "data").mkdir(exist_ok=True)
        man = self.tmp / "fetch_manifest.json"
        man.write_text(json.dumps({
            "schema": 1, "updated_at": "2026-12-24T05:00:55Z",
            "run": {"at": "2026-12-24T05:00:55Z", "force": False, "trigger": "schedule",
                    "counts": {"ok": 0, "skip": 2, "stale": 1, "fail": 1, "manual": 0}},
            "items": items}), encoding="utf-8")
        board_path = self.tmp / "board.json"
        board_path.write_text(json.dumps({
            "generated_at": "2026-12-24 05:00 UTC",
            "generated_at_local": "2026-12-24 05:00",
            "hero": {"gold": {"date": "2026-12-24", "value": 3640.1}},
        }), encoding="utf-8")

        self._patches = [
            mock.patch.object(manifest_mod, "MANIFEST", man),
            mock.patch.object(bsj, "BOARD_JSON", board_path),
            mock.patch.object(bsj, "ROOT", self.tmp),
            mock.patch.object(bsj, "DOCS", self.docs),
            mock.patch.object(vp, "ROOT", self.tmp),
            mock.patch.object(vp, "DOCS", self.docs),
            mock.patch.object(vp, "DATA", self.tmp),
        ]
        for p in self._patches:
            p.start()
        self.board_path = board_path
        self.addCleanup(self._restore)

    def _restore(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def build(self):
        out = bsj.write_status_json(now=FIXED_NOW, docs_dir=self.docs)
        # 同批页面假件：首页内嵌本轮 generated_at_local+hero 日期，状态页带本轮时刻戳
        (self.docs / "index.html").write_text(
            '<html>2026-12-24 05:00 {"date":"2026-12-24"}</html>', encoding="utf-8")
        (self.docs / "status.html").write_text(
            "<html>2026-12-24 13:00</html>", encoding="utf-8")  # 北京时间戳 = FIXED_NOW+8h
        return out

    def tamper(self, fn):
        p = self.docs / "status.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        fn(data)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def validate(self, now=FIXED_NOW):
        return vp.validate(now=now, docs_dir=self.docs, board_path=self.board_path)


class TestBuildPayload(Sandbox):
    def test_completeness_and_fields(self):
        self.build()
        data = json.loads((self.docs / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(data["page_date"], "2026-12-24")
        self.assertEqual(data["hero_gold_date"], "2026-12-24")
        self.assertTrue(data["generated_at"].endswith("+08:00"), data["generated_at"])
        keys = [s["key"] for s in data["sources"]]
        self.assertEqual(set(keys), set(registry()), "来源必须与 registry 全量一致")
        fred_keys = [k for k in keys if k.startswith("fred:")]
        self.assertEqual(len(fred_keys), len([k for k in registry() if k.startswith("fred:")]))
        by_key = {s["key"]: s for s in data["sources"]}
        self.assertEqual(by_key["fred:DFII5"]["status"], "cached")
        self.assertEqual(by_key["fred:DFII5"]["latest_data_date"], "2026-12-23")
        self.assertEqual(by_key["fred:UNRATE"]["status"], "not_due_low_frequency")
        self.assertEqual(by_key["fred:VIXCLS"]["status"], "degraded")
        self.assertEqual(by_key["fred:CPIAUCSL"]["status"], "failed")
        # 未在台账子集里的源一律 unknown，不得默认全绿
        self.assertEqual(by_key["yahoo:SPY"]["status"], "unknown")
        self.assertEqual(data["overall_status"], "partial_failure")
        self.assertFalse(data["all_ok"])
        warn_keys = {w["key"] for w in data["warnings"]}
        self.assertIn("fred:VIXCLS", warn_keys)
        self.assertIn("fred:CPIAUCSL", warn_keys)

    def test_no_sensitive_leak(self):
        self.build()
        text = (self.docs / "status.json").read_text(encoding="utf-8")
        self.assertFalse(bsj.contains_sensitive(text), text[:500])
        self.assertNotIn("dummy-secret-123", text)
        self.assertNotIn(EVIL, text)
        data = json.loads(text)
        for s in data["sources"]:
            self.assertNotIn("message", s)
            self.assertNotIn("path", s)
            self.assertNotIn("url", {k.lower() for k in s})
            self.assertTrue(s["reason"])

    def test_failed_build_leaves_no_stale_file(self):
        self.build()
        self.assertTrue((self.docs / "status.json").exists())
        self.board_path.write_text('{"hero": {}}', encoding="utf-8")  # hero 日期缺失
        with self.assertRaises(Exception):
            bsj.write_status_json(now=FIXED_NOW, docs_dir=self.docs)
        self.assertFalse((self.docs / "status.json").exists(), "失败时不得沿用旧 status.json")


class TestGate(Sandbox):
    def test_happy_path_passes(self):
        self.build()
        self.assertEqual(self.validate(), [])

    def test_missing_status_json_blocked(self):
        (self.docs / "status.json").unlink(missing_ok=True)
        errs = self.validate()
        self.assertTrue(any("缺失" in e for e in errs), errs)

    def test_tampered_page_date_blocked(self):
        self.build()
        self.tamper(lambda d: d.update(page_date="2026-01-01"))
        self.assertTrue(any("page_date" in e for e in self.validate()))

    def test_missing_source_blocked(self):
        self.build()
        self.tamper(lambda d: d.update(sources=[s for s in d["sources"] if s["key"] != "fred:DFII5"]))
        self.assertTrue(any("缺少" in e for e in self.validate()))

    def test_stale_timestamp_blocked(self):
        self.build()
        errs = self.validate(now=FIXED_NOW + timedelta(hours=2))
        self.assertTrue(any("本轮" in e for e in errs), errs)

    def test_sensitive_injection_blocked(self):
        self.build()
        self.tamper(lambda d: d["sources"].__setitem__(0, {**d["sources"][0], "reason": EVIL}))
        errs = self.validate()
        self.assertTrue(any("敏感" in e for e in errs), errs)

    def test_false_all_green_blocked(self):
        self.build()
        self.tamper(lambda d: d.update(all_ok=True, overall_status="ok"))
        errs = self.validate()
        self.assertTrue(any("全绿" in e for e in errs), errs)

    def test_gate_deletes_status_on_failure(self):
        self.build()
        self.tamper(lambda d: d.update(page_date="2026-01-01"))
        with self.assertRaises(SystemExit) as cm:
            vp.gate(docs_dir=self.docs, now=FIXED_NOW, board_path=self.board_path)
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse((self.docs / "status.json").exists())


if __name__ == "__main__":
    unittest.main()
