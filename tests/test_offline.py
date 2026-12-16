# -*- coding: utf-8 -*-
"""语音接管离线回归：动态状态说明走 extra 尾部（保护前缀缓存）+ 配置迁移校验/回滚。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PLUGIN_DIR.parents[1]
sys.path.insert(0, str(DATA_DIR))

import plugins.astrbot_plugin_voice_reply as pkg  # noqa: E402
from plugins.astrbot_plugin_voice_reply import main as vr  # noqa: E402


class FakeEvent:
    def __init__(self) -> None:
        self.unified_msg_origin = "napcat:GroupMessage:123"
        self._extras: dict = {}
        self.source = None

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_platform_name(self):
        return "aiocqhttp"


class FakeReq:
    def __init__(self) -> None:
        self.system_prompt = "BASE"
        self.extra_user_content_parts = []


def make_plugin() -> vr.VoiceReply:
    plugin = object.__new__(vr.VoiceReply)
    plugin.conf = {
        "enabled": True,
        "inject_capability_prompt": True,
        "capability_prompt": "【能力】你可以发语音",
        "acting_enabled": False,
        "inject_acting_prompt": False,
        "cron_tool_prompt": False,
        "inject_last_voice_note": True,
        "last_voice_note_window_min": 30,
        "last_voice_note": "上一条回复是语音（{ago}，{chars} 字）",
        "blacklist": [],
        "whitelist": [],
        "tool_enabled": True,
    }
    plugin._reply_state = {}
    return plugin


class VoicePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_note_goes_to_extra_not_system(self) -> None:
        plugin = make_plugin()
        umo = "napcat:GroupMessage:123"
        plugin._reply_state[umo] = {"voiced": True, "ts": time.time(), "chars": 12, "mode": "x"}

        ev1 = FakeEvent()
        req1 = FakeReq()
        await plugin.inject_prompt_notes(ev1, req1)
        # 静态说明在 system，动态说明在 extra 尾部
        self.assertEqual(req1.system_prompt, "BASE\n\n【能力】你可以发语音")
        self.assertEqual(len(req1.extra_user_content_parts), 1)
        dynamic = req1.extra_user_content_parts[0].text
        self.assertIn("上一条回复是语音", dynamic)
        self.assertIn("12 字", dynamic)
        self.assertNotIn("上一条回复是语音", req1.system_prompt)

        # 下一轮状态变为“上一条不是语音”：system_prompt 应保持一致（前缀缓存友好）
        plugin._reply_state[umo] = {"voiced": False, "ts": time.time(), "chars": 0, "mode": ""}
        ev2 = FakeEvent()
        req2 = FakeReq()
        await plugin.inject_prompt_notes(ev2, req2)
        self.assertEqual(req2.system_prompt, req1.system_prompt)
        self.assertEqual(req2.extra_user_content_parts, [])

    async def test_dynamic_note_fallback_without_textpart(self) -> None:
        plugin = make_plugin()
        umo = "napcat:GroupMessage:123"
        plugin._reply_state[umo] = {"voiced": True, "ts": time.time(), "chars": 3, "mode": "x"}
        ev = FakeEvent()
        req = FakeReq()
        original = vr.TextPart
        vr.TextPart = None  # type: ignore[assignment]
        try:
            await plugin.inject_prompt_notes(ev, req)
        finally:
            vr.TextPart = original  # type: ignore[assignment]
        self.assertIn("上一条回复是语音", req.system_prompt)
        self.assertEqual(req.extra_user_content_parts, [])

    def test_dynamic_note_dedupes_same_text(self) -> None:
        req = FakeReq()
        vr.VoiceReply._inject_dynamic_note(req, "SAME")
        vr.VoiceReply._inject_dynamic_note(req, "SAME")
        self.assertEqual(len(req.extra_user_content_parts), 1)


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vr_cfg_"))
        self.cfg = self.tmp / "astrbot_plugin_voice_reply_config.json"
        self.orig_path = pkg._config_path
        pkg._config_path = lambda: str(self.cfg)  # type: ignore[assignment]

    def tearDown(self) -> None:
        pkg._config_path = self.orig_path  # type: ignore[assignment]

    def test_migrate_old_flat_config_and_validate(self) -> None:
        old = {"tool_enabled": True, "last_voice_note": "x", "inject_last_voice_note": True}
        self.cfg.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(pkg._migrate())
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        self.assertEqual(data.get(pkg.MIGRATION_MARK), pkg.LAYOUT_VERSION)
        self.assertTrue((self.tmp / "astrbot_plugin_voice_reply_config.json.bak_flat_layout").is_file())
        # 幂等：第二次不再改写
        raw = self.cfg.read_text(encoding="utf-8")
        self.assertTrue(pkg._migrate())
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), raw)

    def test_invalid_json_is_kept_and_warns(self) -> None:
        self.cfg.write_text("{not json", encoding="utf-8")
        self.assertFalse(pkg._migrate())
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), "{not json")

    def test_non_object_json_is_kept(self) -> None:
        self.cfg.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertFalse(pkg._migrate())
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), "[1, 2, 3]")

    def test_validation_failure_rolls_back(self) -> None:
        old = {"tool_enabled": True}
        raw = json.dumps(old, ensure_ascii=False)
        self.cfg.write_text(raw, encoding="utf-8")
        orig_validate = pkg._validate
        pkg._validate = lambda path: False  # type: ignore[assignment]
        try:
            self.assertFalse(pkg._migrate())
        finally:
            pkg._validate = orig_validate  # type: ignore[assignment]
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf-8")), old)


    def test_voice_service(self) -> None:
        import asyncio
        import sys
        import tempfile
        from unittest.mock import patch
        from astrbot.core.star.plugin_service import PluginServiceRegistry
        from astrbot.core.star.star import StarMetadata
        from astrbot.core.utils.plugin_scope import plugin_scope

        ROOT = Path(__file__).resolve().parents[1]
        if str(ROOT.parent) not in sys.path:
            sys.path.insert(0, str(ROOT.parent))
        import astrbot_plugin_voice_reply.main as vr_main  # type: ignore

        reg = PluginServiceRegistry()
        meta = StarMetadata(author="AcceleratorYue", name="astrbot_plugin_voice_reply", version="1.8.3")

        class FakeCtx:
            service = reg
            def get_config(self): return {}

        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                with patch.object(vr_main.StarTools, "get_data_dir", return_value=Path(tmp)):
                    plugin = vr_main.VoiceReply(FakeCtx(), {})
                    with plugin_scope(meta.plugin_id), reg._lifecycle(meta):
                        await plugin.initialize()
                    h = await reg.require("acceleratoryue/astrbot_plugin_voice_reply", "voice-synthesis", timeout=0)
                    st = await h.status()
                    self.assertIn("enabled", st)
                    await plugin.terminate()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
