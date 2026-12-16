"""语音接管：关键词触发的整条语音回复。

实现要点
--------
AstrBot 内置 TTS 的触发点位于 ResultDecorateStage：分段回复之后、只处理 Plain 段、
且受 provider_tts_settings.trigger_probability 概率控制。本插件改在更早的
on_decorating_result 钩子里，把整条回复的纯文本一次性合成为一条语音，
并用 Record 替换消息链。链里不再有 Plain，于是分段、内置 TTS、文本转图片
都不会再介入，语音只发一条、触发完全确定。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from typing import Any

from astrbot.api.star import Context, Star, StarTools, register

try:
    from .service_compat import provide_services
    from .service_protocol import VoiceSynthesisService
except ImportError:  # pragma: no cover
    from service_compat import provide_services  # type: ignore[no-redef]
    from service_protocol import VoiceSynthesisService  # type: ignore[no-redef]


class _VoiceSynthesisServiceImpl:
    def __init__(self, plugin: "VoiceReply") -> None:
        self._plugin = plugin

    async def status(self) -> dict[str, Any]:
        desc = self._plugin.tts.describe() if self._plugin.tts else {}
        return {
            "enabled": bool(self._plugin._cfg("enabled", True)),
            "tts_ready": bool(desc.get("api_key_set")) and (
                bool(desc.get("sample")) or desc.get("voice_mode") == "preset"
            ),
            **desc,
        }

    async def synthesize(self, text: str) -> str:
        if not self._plugin.tts:
            raise RuntimeError("TTS not initialized")
        cleaned = clean_for_tts(
            str(text or "").strip(),
            strip_emoji=bool(self._plugin._cfg("strip_emoji", True)),
        )
        if not cleaned:
            raise ValueError("empty text")
        path = await self._plugin.tts.synthesize(cleaned)
        return str(path)
from astrbot.core.message.message_event_result import ResultContentType
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.filter.permission import PermissionType

try:  # 临时内容块：动态状态说明放用户消息尾部，保护提示词前缀缓存
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover - 极简环境兜底
    TextPart = None  # type: ignore[assignment]

from .acting import DOC_SFX, DOC_STYLES, apply_acting, strip_acting_markers
from . import config_map
from .cache import AudioCache
from .director import (
    SUBAGENT_SYSTEM_PROMPT,
    DirectorPlan,
    build_subagent_prompt,
    compose_channels,
    fallback_plan,
    parse_plan,
)
from .media import cleanup_tmp, to_wav
from .mimo import MiMoTTS
from .text_clean import clean_for_tts, contains_any, strip_tags

PLUGIN_NAME = "astrbot_plugin_voice_reply"
_MISSING = object()


@register("voice_reply", "AcceleratorYue", "模型自主调用 + 子智能体导演的语音回复（MiMo 音色克隆）", "1.8.3")
class VoiceReply(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.conf = config
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        try:
            cache_max = int(config_map.resolve(config, "cache_max_files", 200))
        except (TypeError, ValueError):
            cache_max = 200
        self.cache = AudioCache(self.data_dir / "cache", cache_max)
        self.tts = MiMoTTS(self.conf, self.data_dir, self.cache)
        self.stats = {"spoken": 0, "too_long": 0, "failed": 0, "skipped": 0}
        self._reply_state: dict[str, dict] = {}
        self._streaming_warned = False

    # ------------------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        provide_services(self.context, (VoiceSynthesisService, _VoiceSynthesisServiceImpl(self)))
        cleanup_tmp(self.data_dir / "tmp")
        if self._cfg("proactive_voice_enabled", True):
            self._install_send_hook()
        ok = self.tts.reload()
        if not ok:
            logger.warning(f"[voice_reply] 参考音频不可用：{self.tts.sample_error}")
        self._self_check()

    async def terminate(self) -> None:
        self._remove_send_hook()
        await self.tts.aclose()

    def _self_check(self) -> None:
        try:
            conf = self.context.get_config()
        except Exception:
            return
        tts_conf = conf.get("provider_tts_settings", {}) or {}
        provider_conf = conf.get("provider_settings", {}) or {}
        if tts_conf.get("enable"):
            logger.info(
                "[voice_reply] 检测到 AstrBot 内置 TTS 已开启：本插件会把回复替换为语音，"
                "内置 TTS 不会触发，建议在配置里关闭「语音回复」以免混淆。"
            )
        if (self.context.get_config().get("provider_stt_settings") or {}).get(
            "enable"
        ) and self._cfg("stt_enabled", True):
            logger.info(
                "[voice_reply] 检测到 AstrBot 内置语音转文字已开启：插件转写会自动跳过，"
                "避免重复转写；如需由插件接管，请关闭内置 STT。"
            )
        if provider_conf.get("streaming_response"):
            logger.warning(
                "[voice_reply] streaming_response=true：流式回复无法被本插件接管，"
                "关键词触发将不生效。如需语音请关闭流式输出。"
            )

    # ------------------------------------------------------------ 配置读取
    def _cfg(self, key: str, default=None):
        """按逻辑名读配置。

        设置界面已改成按功能区分组（嵌套结构），代码里仍用平铺的逻辑名，
        由 config_map 负责解析成嵌套路径；旧版平铺配置也能兼容。
        """
        value = config_map.resolve(self.conf, key, _MISSING)
        return default if value is _MISSING else value

    def _group(self, group_key: str) -> dict:
        """取某个分组的配置字典（用于批量读取）。"""
        try:
            value = self.conf.get(group_key)
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    def _str_list(self, key: str) -> list[str]:
        value = self._cfg(key, [])
        if not isinstance(value, (list, tuple)):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    def _refresh_conf_from_disk(self) -> None:
        path = getattr(self.conf, "config_path", None)
        if not path:
            return
        try:
            raw = Path(path).read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            logger.warning(f"[voice_reply] 重新读取配置失败：{exc}")
            return
        if isinstance(data, dict):
            self.conf.update(data)

    # ------------------------------------------------------------ 触发判定
    def _in_scope(self, umo: str) -> bool:
        def hit(keys: list[str]) -> bool:
            return any(key == umo or key in umo for key in keys)

        if hit(self._str_list("blacklist")):
            return False
        whitelist = self._str_list("whitelist")
        if whitelist:
            return hit(whitelist)
        return True

    def _triggered(self, user_text: str, reply_text: str) -> bool:
        if str(self._cfg("trigger_mode", "keyword")) == "always":
            return True
        trigger_on = str(self._cfg("trigger_on", "both"))
        hit_user = trigger_on in ("user", "both") and contains_any(
            user_text, self._str_list("user_keywords")
        )
        hit_reply = trigger_on in ("reply", "both") and contains_any(
            reply_text, self._str_list("reply_tags")
        )
        return hit_user or hit_reply

    # ------------------------------------------------------------ 钩子主体
    # 100000 = smart_reply_tag（剥离 [quote]/[at] 等标签并插入 Reply/At），必须排在它之后
    @filter.on_decorating_result(priority=99000)
    async def take_over_voice(self, event: AstrMessageEvent) -> None:
        try:
            await self._take_over(event)
        except Exception:
            logger.exception("[voice_reply] 语音接管异常，本次按原样发送")

    async def _take_over(self, event: AstrMessageEvent) -> None:
        if not self._cfg("enabled", True):
            return
        result = event.get_result()
        if result is None or not result.chain:
            return
        if not result.is_llm_result():
            return
        content_type = getattr(result, "result_content_type", None)
        if content_type in (
            ResultContentType.STREAMING_RESULT,
            ResultContentType.STREAMING_FINISH,
        ):
            if not self._streaming_warned:
                self._streaming_warned = True
                logger.warning("[voice_reply] 收到流式回复，跳过语音接管")
            return
        if not self._in_scope(event.unified_msg_origin):
            return

        user_text = event.message_str or ""
        raw_text, has_text = self._join_plain(result.chain)
        if not has_text or not raw_text.strip():
            return

        # 工具已经把语音发出去了：这条回复里的文字不要再发一遍，避免重复
        if event.get_extra("_voice_reply_tool_sent"):
            result.chain = [
                comp for comp in result.chain if not isinstance(comp, Comp.Plain)
            ]
            logger.debug("[voice_reply] 工具已发语音，丢弃本次回复的重复文字")
            return

        # 控制标签任何时候都要从消息里去掉（避免泄漏给用户，也不能被念出来）
        self._strip_tags_in_chain(result.chain)
        spoken_text, _ = self._join_plain(result.chain)
        # 演技标记无论是否触发语音都不该显示在聊天文字里
        if self._acting_enabled():
            self._strip_acting_in_chain(result.chain)
        umo = event.unified_msg_origin
        if not self._triggered(user_text, raw_text):
            self._record_reply_state(umo, voiced=False)
            return

        spoken = clean_for_tts(
            spoken_text, strip_emoji=bool(self._cfg("strip_emoji", True))
        )
        if self._acting_enabled():
            payload_text, spoken = apply_acting(
                spoken, self._style_allow(), self._sfx_allow()
            )
        else:
            payload_text = spoken
        min_chars = self._int_cfg("min_chars", 2, 1)
        max_chars = self._int_cfg("max_chars", 200, 1)
        if len(spoken) < min_chars:
            self.stats["skipped"] += 1
            self._record_reply_state(umo, voiced=False)
            return
        if len(spoken) > max_chars:
            self.stats["too_long"] += 1
            logger.info(
                f"[voice_reply] 回复 {len(spoken)} 字超过上限 {max_chars}，本次只发文字"
            )
            self._record_reply_state(umo, voiced=False)
            return

        try:
            audio_path = await self.tts.synthesize(payload_text)
        except Exception as exc:
            self.stats["failed"] += 1
            logger.warning(f"[voice_reply] 合成失败，退回文字：{exc}")
            self._record_reply_state(umo, voiced=False)
            return

        keep = [comp for comp in result.chain if not isinstance(comp, Comp.Plain)]
        keep.append(Comp.Record.fromFileSystem(str(audio_path)))
        result.chain = keep
        self.stats["spoken"] += 1
        self._record_reply_state(umo, voiced=True, chars=len(spoken))
        event.set_extra("_voice_reply_spoken", True)
        logger.info(
            f"[voice_reply] 已发送语音：{len(spoken)} 字 -> {audio_path.name}"
        )

    # ------------------------------------------------------------ 语音工具（主路径）
    def _tool_enabled(self) -> bool:
        return bool(self._cfg("tool_enabled", True))

    async def _director_provider_id(self, umo: str) -> str:
        """子智能体用的模型：配置优先，否则跟随当前会话模型。"""
        configured = str(self._cfg("director_provider_id", "") or "").strip()
        if configured:
            return configured
        try:
            if umo:
                provider_id = await self.context.get_current_chat_provider_id(umo)
                if provider_id:
                    return provider_id
        except Exception:
            pass
        # 没有会话上下文（定时任务兜底）时退回全局默认模型
        try:
            providers = list(self.context.get_all_providers())
            if providers:
                return providers[0].meta().id
        except Exception:
            pass
        return ""

    async def _capture_context(self, event: AstrMessageEvent) -> str:
        """抓最近几轮对话，给子智能体判断语气和关系用。"""
        limit = self._int_cfg("director_context_messages", 6, 0)
        if limit <= 0:
            return ""
        parts: list[str] = []
        try:
            manager = getattr(self.context, "conversation_manager", None)
            if manager is not None:
                umo = event.unified_msg_origin
                cid = await manager.get_curr_conversation_id(umo)
                if cid:
                    conversation = await manager.get_conversation(umo, cid)
                    history = json.loads(
                        getattr(conversation, "history", "") or "[]"
                    )
                    for item in history[-limit:]:
                        if not isinstance(item, dict):
                            continue
                        role = str(item.get("role") or "")
                        content = item.get("content")
                        if role in ("user", "assistant") and isinstance(content, str):
                            text = content.strip()
                            if text:
                                label = "用户" if role == "user" else "你"
                                parts.append(f"{label}: {text[:280]}")
        except Exception:
            logger.debug("[voice_reply] 读取导演上下文失败", exc_info=True)
        current = str(getattr(event, "message_str", "") or "").strip()
        if current:
            parts.append("用户（这次触发发声的消息）: " + current[:300])
        return "\n".join(parts[-max(1, limit + 1):])[:1200]

    async def _run_director(
        self,
        event: AstrMessageEvent | None,
        *,
        content: str,
        emotion: str,
        style_hint: str,
        intensity: float | None,
        use_context: bool,
        max_chars: int = 0,
        umo: str = "",
    ) -> DirectorPlan:
        """调用子智能体把「核心意图」整理成可演的台本。

        ``event`` 可以为 None（定时任务兜底场景），此时用 ``umo`` 定位会话。
        """
        if max_chars <= 0:
            max_chars = self._int_cfg("max_chars", 600, 1)
        if not self._cfg("director_enabled", True):
            return fallback_plan(
                content=content,
                emotion=emotion,
                max_chars=max_chars,
                allowed_tags=self._sfx_allow(),
            )
        if event is None:
            use_context = False
        if not umo:
            umo = getattr(event, "unified_msg_origin", "") if event else ""
        provider_id = await self._director_provider_id(umo)
        if not provider_id:
            logger.warning("[voice_reply] 没有可用的模型，跳过子智能体")
            return fallback_plan(
                content=content, emotion=emotion, max_chars=max_chars,
                allowed_tags=self._sfx_allow(),
            )
        context_text = ""
        if event is not None and use_context and self._cfg(
            "director_context_enabled", True
        ):
            context_text = await self._capture_context(event)
        prompt = build_subagent_prompt(
            content=content,
            emotion=emotion,
            intensity=intensity,
            style_hint=style_hint,
            context_text=context_text,
            max_chars=max_chars,
            allowed_styles=self._style_allow(),
            allowed_tags=self._sfx_allow(),
        )
        system_prompt = (
            str(self._cfg("director_prompt", "") or "").strip()
            or SUBAGENT_SYSTEM_PROMPT
        ).replace("{max_chars}", str(max_chars))
        timeout = self._int_cfg("director_timeout", 45, 5)
        try:
            resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=system_prompt,
                    request_max_retries=1,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(f"[voice_reply] 子智能体超时（{timeout}s），退回原文朗读")
            self.stats["director_failed"] = self.stats.get("director_failed", 0) + 1
            return fallback_plan(
                content=content, emotion=emotion, max_chars=max_chars,
                allowed_tags=self._sfx_allow(),
            )
        except Exception as exc:
            logger.warning(f"[voice_reply] 子智能体调用失败：{exc}")
            self.stats["director_failed"] = self.stats.get("director_failed", 0) + 1
            return fallback_plan(
                content=content, emotion=emotion, max_chars=max_chars,
                allowed_tags=self._sfx_allow(),
            )
        raw = str(getattr(resp, "completion_text", "") or "")
        plan = parse_plan(
            raw,
            max_chars=max_chars,
            allowed_styles=self._style_allow(),
            allowed_tags=self._sfx_allow(),
        )
        if plan.fallback:
            logger.warning(f"[voice_reply] 子智能体输出不可用（{plan.error}），退回原文朗读")
            self.stats["director_failed"] = self.stats.get("director_failed", 0) + 1
            return fallback_plan(
                content=content, emotion=emotion, max_chars=max_chars,
                allowed_tags=self._sfx_allow(),
            )
        self.stats["directed"] = self.stats.get("directed", 0) + 1
        logger.info(
            f"[voice_reply] 导演完成：{len(plan.speech_text)} 字 | 风格={plan.style or '无'} "
            f"| 标签={plan.tags_used} | 丢弃={plan.dropped_tags}"
        )
        return plan

    @filter.llm_tool(name="speak")
    async def speak_tool(
        self,
        event: AstrMessageEvent,
        content: str,
        emotion: str = "",
        style_hint: str = "",
        intensity: float = 0.5,
        include_context: bool = True,
    ):
        """用语音把一段话发给用户。想用声音回应、而不是打字时调用。

        什么时候调用：
        - 你想让对方"听到"这句话，而不是读到它（哄睡、撒娇、道晚安、道歉、表白、
          唱一小段、学某个语气说话，或对方明确说「发语音」「用语音说」）；
        - 这段内容适合口述，且长度适合朗读（一般 1~300 字）。
        什么时候不要调用：纯信息/链接/代码/列表/需要对方反复查看的内容；对方没有
        语音需求且打字更自然时，直接正常回复。

        调用之后：语音会立刻单独发出。你**不要**在最终回复里重复这段话，也不要
        再写一遍台词；如果确实需要补充，只用一句话带过（例如「听一下吧」）。
        不要自己编造音频链接或文件路径。同一个回复里只调用一次。

        Args:
            content(string): 你想让对方听到的话，用你平时的口吻写完整句子即可，不用加括号或标签；这是核心意图，系统会据此再做一次表演整理
            emotion(string): 这句话的核心情绪，如 温柔、俏皮、慵懒、委屈、兴奋、平静、无奈；留空表示按内容自然判断
            style_hint(string): 可选的补充要求，如「气声」「语速慢一点」「像刚睡醒」；一般留空
            intensity(number): 情绪强度 0~1，默认 0.5；越大表演越明显
            include_context(boolean): 是否让导演参考最近的聊天上下文，默认 true；内容本身已自足时可设 false
        """
        try:
            if not self._cfg("enabled", True):
                return "语音功能已关闭，请改用普通文字回复。"
            if not self._tool_enabled():
                return "语音工具未启用，请改用普通文字回复。"
            umo = event.unified_msg_origin
            if not self._in_scope(umo):
                return "当前会话没有开启语音，请改用普通文字回复。"
            text = str(content or "").strip()
            if not text:
                return "content 为空，没有可朗读的内容。"
            max_chars = self._int_cfg("tool_max_chars", 600, 1)
            if len(text) > max_chars:
                return (
                    f"这段话有 {len(text)} 字，超过语音上限 {max_chars} 字。"
                    "请自己压缩成核心几句后再调用一次，或改用文字回复。"
                )
            min_chars = self._int_cfg("min_chars", 2, 1)
            if len(text) < min_chars:
                return "内容太短，不值得单独发一条语音，请改写或直接用文字。"
            try:
                level = float(intensity)
            except (TypeError, ValueError):
                level = 0.5
            level = min(1.0, max(0.0, level))
            # 导演也按工具上限压缩，避免整理后反而被截断
            plan = await self._run_director(
                event,
                content=text,
                emotion=str(emotion or "").strip(),
                style_hint=str(style_hint or "").strip(),
                intensity=level,
                use_context=bool(include_context),
                max_chars=max_chars,
            )
            if not plan.speech_text:
                return "这段内容没能整理成可朗读的文本，请改用文字回复。"

            director_channel, speech_channel = compose_channels(
                plan=plan, voice_description=self.tts.voice_description
            )
            try:
                audio_path = await self.tts.synthesize(
                    speech_channel, director=director_channel
                )
            except Exception as exc:
                self.stats["failed"] += 1
                logger.warning(f"[voice_reply] 工具合成失败：{exc}")
                return (
                    "语音合成失败（可能是平台限流或网络问题），这条没有发出去。"
                    "请改用文字回复，不要重复调用本工具。"
                )

            await event.send(
                MessageChain([Comp.Record.fromFileSystem(str(audio_path))])
            )
            self.stats["spoken"] += 1
            self._record_reply_state(umo, voiced=True, chars=len(plan.speech_text))
            event.set_extra(
                "_voice_reply_tool_sent",
                {
                    "chars": len(plan.speech_text),
                    "tags": plan.tags_used,
                    "style": plan.style,
                    "fallback": plan.fallback,
                },
            )
            return (
                "语音已经发给对方了。"
                "不要在最终回复里重复这段内容、也不要再写一遍台词；"
                "如果确实需要补充，只用一句话带过，或者干脆空着不写。"
            )
        except Exception:
            logger.exception("[voice_reply] 语音工具执行异常")
            return "语音工具出错，请改用文字回复。"

    # ------------------------------------------------------------ 主动消息接管
    def _install_send_hook(self) -> None:
        """拦截 Context.send_message：定时任务/主动消息不经过发送前钩子。

        AstrBot 的 cron 消息由 send_message_to_user 工具发出，直接走
        Context.send_message，不经过 ResultDecorateStage，所以 on_decorating_result
        看不到它。这里在类级别包一层，把带触发标签的主动消息也合成成语音。
        """
        from astrbot.core.star.context import Context

        if getattr(Context, "_voice_reply_original_send", None) is None:
            Context._voice_reply_original_send = Context.send_message

            async def _patched_send(ctx_self, session, message_chain):
                owner = getattr(Context, "_voice_reply_owner", None)
                chain = message_chain
                if owner is not None:
                    try:
                        chain = await owner._maybe_voice_proactive(session, message_chain)
                    except Exception:
                        logger.exception("[voice_reply] 主动消息语音接管失败")
                original = Context._voice_reply_original_send
                return await original(ctx_self, session, chain)

            Context.send_message = _patched_send
            logger.info("[voice_reply] 已接管 Context.send_message（主动消息/定时任务）")
        Context._voice_reply_owner = self

    def _remove_send_hook(self) -> None:
        from astrbot.core.star.context import Context

        if getattr(Context, "_voice_reply_owner", None) is not self:
            return
        original = getattr(Context, "_voice_reply_original_send", None)
        if original is not None:
            Context.send_message = original
        for attr in ("_voice_reply_original_send", "_voice_reply_owner"):
            try:
                delattr(Context, attr)
            except AttributeError:
                pass
        logger.debug("[voice_reply] 已恢复 Context.send_message")

    async def _maybe_voice_proactive(self, session, message_chain):
        """定时任务等主动纯文本消息：命中触发标签就改发语音。"""
        if not self._cfg("enabled", True):
            return message_chain
        if not self._cfg("proactive_voice_enabled", True):
            return message_chain
        chain = getattr(message_chain, "chain", None)
        if not chain:
            return message_chain
        texts = [
            comp.text for comp in chain if isinstance(comp, Comp.Plain) and comp.text
        ]
        if not texts:
            return message_chain
        if any(not isinstance(comp, Comp.Plain) for comp in chain):
            return message_chain  # 含图片/文件等的消息不动

        umo = str(session)
        if not self._in_scope(umo):
            return message_chain

        raw_text = chr(10).join(texts)
        tags = self._str_list("reply_tags")
        triggered = contains_any(raw_text, tags) or bool(
            self._cfg("proactive_always_voice", False)
        )
        base_text = strip_tags(raw_text, tags)  # 控制标签一定剥掉
        acting = self._acting_enabled()
        display_text = (
            strip_acting_markers(base_text, self._style_allow(), self._sfx_allow())
            if acting
            else base_text
        )
        if not triggered:
            if display_text == raw_text:
                return message_chain
            return MessageChain([Comp.Plain(display_text)])

        cleaned = clean_for_tts(
            base_text, strip_emoji=bool(self._cfg("strip_emoji", True))
        )
        if acting:
            payload_text, spoken = apply_acting(
                cleaned, self._style_allow(), self._sfx_allow()
            )
        else:
            payload_text = spoken = cleaned
        if len(spoken) < self._int_cfg("min_chars", 2, 1):
            return MessageChain([Comp.Plain(display_text)])
        if len(spoken) > self._int_cfg("max_chars", 200, 1):
            logger.info(
                f"[voice_reply] 主动消息 {len(spoken)} 字超过上限，只发文字"
            )
            return MessageChain([Comp.Plain(display_text)])

        try:
            audio_path = await self.tts.synthesize(payload_text)
        except Exception as exc:
            logger.warning(f"[voice_reply] 主动消息合成失败，退回文字：{exc}")
            return MessageChain([Comp.Plain(display_text)])

        logger.info(
            f"[voice_reply] 主动消息改发语音：{len(spoken)} 字 -> {audio_path.name}"
        )
        self._record_reply_state(umo, voiced=True, chars=len(spoken))
        return MessageChain([Comp.Record.fromFileSystem(str(audio_path))])

    # ------------------------------------------------------------ 定时任务保底
    def _is_cron_event(self, event) -> bool:
        """判断是否定时任务触发的合成事件（4.30 起叫 AgentWakeupEvent）。"""
        try:
            if event.get_platform_name() == "cron":
                return True
        except Exception:
            pass
        if getattr(event, "source", None) == "cron":
            return True
        return type(event).__name__ in ("CronMessageEvent", "AgentWakeupEvent") and getattr(
            event, "source", ""
        ) == "cron"

    def _cron_tool_prompt(self) -> str:
        return (
            "【定时任务发送规则｜系统注入】这是定时任务，用户不会看到你的最终回复文本。"
            "要发的内容必须通过工具送出去：文字用 send_message_to_user，"
            "语音用 speak（它会把语音直接发到这个会话）。只写最终回复等于没发。"
            "如果这一条需要语音，直接调 speak，不要在工具参数里手写「（语音）」标签。"
        )

    @filter.on_agent_done()
    async def cron_fallback_delivery(self, event, run_context, response) -> None:
        """定时任务兜底：agent 没调用发送工具时，补发最终回复。

        AstrBot 的 cron 任务靠模型自己调用 send_message_to_user；如果模型把内容
        写在最终回复里而没调工具，消息不会发给用户。这里在 agent 结束时检查
        `_has_send_oper`，没有发送过就补发（并走本插件的语音接管）。
        """
        try:
            if not self._cfg("enabled", True):
                return
            if not self._cfg("cron_fallback_enabled", True):
                return
            if not self._is_cron_event(event):
                return
            if event.get_extra("_voice_reply_cron_fallback_done"):
                return
            event.set_extra("_voice_reply_cron_fallback_done", True)
            if getattr(event, "_has_send_oper", False):
                return
            text = ""
            if response is not None:
                text = str(getattr(response, "completion_text", "") or "").strip()
            if len(text) < self._int_cfg("min_chars", 2, 1):
                return
            umo = event.unified_msg_origin
            if not self._in_scope(umo):
                return
            logger.warning(
                f"[voice_reply] 定时任务没有调用发送工具，兜底补发：{text[:60]}"
            )
            # 兜底也先过导演：工具模式下静默走子智能体，旧路径走标记解析。
            chain = await self._voice_chain_for_text(umo, text)
            await self.context.send_message(umo, chain)
            voiced = any(isinstance(c, Comp.Record) for c in chain.chain)
            self._record_reply_state(umo, voiced=voiced, chars=len(text))
        except Exception:
            logger.exception("[voice_reply] 定时任务兜底发送失败")

    async def _voice_chain_for_text(self, umo: str, text: str):
        """把一段纯文本变成消息链：工具模式下走导演，否则走旧路径。"""
        if not self._tool_enabled():
            return await self._maybe_voice_proactive(
                umo, MessageChain([Comp.Plain(text)])
            )
        max_chars = self._int_cfg("tool_max_chars", 600, 1)
        cleaned = clean_for_tts(text, strip_emoji=bool(self._cfg("strip_emoji", True)))
        if not cleaned:
            return MessageChain([Comp.Plain(text)])
        plan = await self._run_director(
            None,
            content=cleaned[:max_chars],
            emotion="",
            style_hint="",
            intensity=0.5,
            use_context=False,
            max_chars=max_chars,
            umo=umo,
        )
        if not plan.speech_text:
            return MessageChain([Comp.Plain(text)])
        director_channel, speech_channel = compose_channels(
            plan=plan, voice_description=self.tts.voice_description
        )
        try:
            audio_path = await self.tts.synthesize(
                speech_channel, director=director_channel
            )
        except Exception as exc:
            logger.warning(f"[voice_reply] 兜底语音合成失败，改发文字：{exc}")
            return MessageChain([Comp.Plain(text)])
        self.stats["spoken"] += 1
        return MessageChain([Comp.Record.fromFileSystem(str(audio_path))])

    # ------------------------------------------------------------ 语音转文字
    @filter.on_llm_request(priority=100000)
    async def transcribe_voice_input(self, event: AstrMessageEvent, req) -> None:
        """把消息里的语音转成文字，注入本轮 prompt 与 event.message_str。

        优先在 AstrBot 预处理器之前？不——预处理器已经把 Record 归一化成 wav，
        这里直接复用；若 AstrBot 内置 STT 已开启则跳过，避免重复转写。
        """
        try:
            if not self._cfg("enabled", True) or not self._cfg("stt_enabled", True):
                return
            if event.get_extra("_voice_reply_stt_done"):
                return
            event.set_extra("_voice_reply_stt_done", True)
            if self._builtin_stt_enabled():
                logger.debug("[voice_reply] AstrBot 内置 STT 已开启，插件转写跳过")
                return
            records: list = []
            for comp in event.get_messages():
                if isinstance(comp, Comp.Record):
                    records.append(comp)
                elif isinstance(comp, Comp.Reply) and getattr(comp, "chain", None):
                    # 引用消息里的语音也一并转写（与 AstrBot 内置 STT 行为一致）
                    records.extend(
                        sub for sub in comp.chain if isinstance(sub, Comp.Record)
                    )
            if not records:
                return
            texts: list[str] = []
            for record in records:
                try:
                    path = await to_wav(record, self.data_dir / "tmp")
                    text = await self.tts.transcribe(path)
                except Exception as exc:
                    self.tts.stats["stt_failures"] = (
                        self.tts.stats.get("stt_failures", 0) + 1
                    )
                    logger.warning(f"[voice_reply] 语音转文字失败：{exc}")
                    continue
                if text:
                    texts.append(text)
            if not texts:
                return
            transcript = "\n".join(texts).strip()
            prefix = str(self._cfg("stt_message_prefix", "") or "")
            injected = prefix + transcript
            req.prompt = (
                (req.prompt + "\n\n" + injected).strip()
                if getattr(req, "prompt", None)
                else injected
            )
            try:
                base = event.message_str or ""
                event.message_str = (base + injected) if base else injected
                message_obj = getattr(event, "message_obj", None)
                if message_obj is not None:
                    obj_text = getattr(message_obj, "message_str", None) or ""
                    message_obj.message_str = (
                        (obj_text + injected) if obj_text else injected
                    )
            except Exception:
                pass
            try:
                chain = event.get_messages()
                for index, comp in enumerate(chain):
                    if isinstance(comp, Comp.Record):
                        chain[index] = Comp.Plain(injected)
                        break
            except Exception:
                pass
            logger.info(f"[voice_reply] 语音转文字：{transcript[:80]}")
        except Exception:
            logger.debug("[voice_reply] 语音转文字异常", exc_info=True)

    def _builtin_stt_enabled(self) -> bool:
        try:
            conf = self.context.get_config()
            return bool((conf.get("provider_stt_settings") or {}).get("enable"))
        except Exception:
            return False

    # ------------------------------------------------------------ 提示词注入
    @filter.on_llm_request()
    async def inject_prompt_notes(self, event: AstrMessageEvent, req) -> None:
        """向提示词追加说明（不写入对话历史）。

        静态说明（能力说明 / 演技说明 / 定时任务规则）仍追加到 system_prompt；
        每轮可能变化的“上一条回复是否语音”改走 ``extra_user_content_parts``
        （TextPart 临时块，位于本轮用户消息尾部），避免动态内容改写 system 段
        导致提示词前缀缓存整段失效。
        """
        try:
            if not self._cfg("enabled", True):
                return
            if not self._in_scope(event.unified_msg_origin):
                return
            if event.get_extra("_voice_reply_prompt_injected"):
                return
            static_parts: list[str] = []
            if self._cfg("inject_capability_prompt", True):
                note = str(self._cfg("capability_prompt", "") or "").strip()
                if note:
                    static_parts.append(note)
            if self._acting_enabled() and self._cfg("inject_acting_prompt", True):
                acting_note = self._acting_prompt()
                if acting_note:
                    static_parts.append(acting_note)
            if self._cfg("cron_tool_prompt", True) and self._is_cron_event(event):
                static_parts.append(self._cron_tool_prompt())
            dynamic = self._last_voice_note(event.unified_msg_origin)
            if not static_parts and not dynamic:
                return
            event.set_extra("_voice_reply_prompt_injected", True)
            if static_parts:
                req.system_prompt = (
                    (getattr(req, "system_prompt", "") or "")
                    + "\n\n"
                    + "\n\n".join(static_parts)
                )
            if dynamic:
                self._inject_dynamic_note(req, dynamic)
            logger.debug(
                "[voice_reply] 已注入提示词说明（静态 %s 段，动态 %s 段）",
                len(static_parts),
                1 if dynamic else 0,
            )
        except Exception:
            logger.debug("[voice_reply] 注入提示词说明失败", exc_info=True)

    @staticmethod
    def _inject_dynamic_note(req, text: str) -> None:
        """把每轮变化的语音状态说明挂到用户消息尾部（临时块）。"""
        if TextPart is not None:
            parts = getattr(req, "extra_user_content_parts", None)
            if isinstance(parts, list):
                for part in parts:
                    if getattr(part, "text", None) == text:
                        return
                try:
                    part = TextPart(text=text)
                    mark = getattr(part, "mark_as_temp", None)
                    if callable(mark):
                        part = mark() or part
                    parts.append(part)
                    return
                except Exception:
                    logger.debug(
                        "[voice_reply] 动态说明写入 extra 失败，回退 system_prompt",
                        exc_info=True,
                    )
        # 老版本/极端环境兜底：仍写 system_prompt，保证状态说明不丢
        try:
            req.system_prompt = (
                (getattr(req, "system_prompt", "") or "") + "\n\n" + text
            )
        except Exception:
            logger.debug("[voice_reply] 动态说明回退 system_prompt 失败", exc_info=True)

    # ------------------------------------------------------------ 演技配置
    def _style_allow(self) -> list[str]:
        items = self._str_list("acting_style_list")
        return items or list(DOC_STYLES)

    def _sfx_allow(self) -> list[str]:
        items = self._str_list("acting_sfx_list")
        return items or list(DOC_SFX)

    def _acting_enabled(self) -> bool:
        """演技标记只在「旧路径」有意义。

        speak 工具启用后，风格与音频标签由子智能体负责，主模型不该再写
        [style:]/[sfx:]——那会和导演的判断打架，还会被当成台词念出来。
        所以工具模式下自动停用，避免两套机制互相干扰。
        """
        if not bool(self._cfg("acting_enabled", True)):
            return False
        return not self._tool_enabled()

    # ------------------------------------------------------------ 工具方法
    def _int_cfg(self, key: str, default: int, low: int = 0) -> int:
        try:
            return max(low, int(self._cfg(key, default)))
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------ 回复状态
    def _record_reply_state(self, umo: str, *, voiced: bool, chars: int = 0) -> None:
        """记录某个会话最近一条回复是否以语音发出（仅内存，重启失效）。"""
        self._reply_state[umo] = {
            "voiced": bool(voiced),
            "ts": time.time(),
            "chars": int(chars),
            "mode": getattr(self.tts, "last_mode", "") or "",
        }

    def _last_voice_note(self, umo: str) -> str:
        """上一条回复是语音时，生成一段临时状态说明。"""
        if not self._cfg("inject_last_voice_note", True):
            return ""
        state = self._reply_state.get(umo)
        if not state or not state.get("voiced"):
            return ""
        window = self._int_cfg("last_voice_note_window_min", 30, 1) * 60
        age = time.time() - float(state.get("ts", 0.0))
        if age < 0 or age > window:
            return ""
        ago = "刚刚" if age < 90 else f"{int(round(age / 60))} 分钟前"
        template = str(self._cfg("last_voice_note", "") or "").strip()
        if not template:
            return ""
        try:
            return template.format(ago=ago, chars=state.get("chars", 0))
        except (KeyError, IndexError, ValueError):
            return template.replace("{ago}", ago)

    @staticmethod
    def _join_plain(chain) -> tuple[str, bool]:
        parts: list[str] = []
        found = False
        for comp in chain:
            if isinstance(comp, Comp.Plain):
                text = comp.text or ""
                if text.strip():
                    found = True
                parts.append(text)
        return "\n".join(parts), found

    def _strip_tags_in_chain(self, chain) -> None:
        tags = self._str_list("reply_tags")
        if not tags:
            return
        for comp in chain:
            if isinstance(comp, Comp.Plain) and comp.text:
                stripped = strip_tags(comp.text, tags)
                if stripped != comp.text:
                    comp.text = stripped

    def _strip_acting_in_chain(self, chain) -> None:
        """聊天文字里不显示 [style:]/[sfx:] 标记。"""
        styles, sfx = self._style_allow(), self._sfx_allow()
        for comp in chain:
            if isinstance(comp, Comp.Plain) and comp.text:
                cleaned = strip_acting_markers(comp.text, styles, sfx)
                if cleaned != comp.text:
                    comp.text = cleaned

    def _acting_prompt(self) -> str:
        template = str(self._cfg("acting_prompt", "") or "").strip()
        if not template:
            return ""
        styles = "、".join(self._style_allow()[:36])
        sfx = "、".join(self._sfx_allow()[:24])
        return template.replace("{styles}", styles).replace("{sfx}", sfx)

    # ------------------------------------------------------------ 命令
    @filter.command("语音")
    async def voice_status(self, event: AstrMessageEvent):
        info = self.tts.describe()
        stats = info["stats"]
        trigger = str(self._cfg("trigger_mode", "keyword"))
        if trigger == "always":
            trigger_text = "always（所有 LLM 回复）"
        else:
            on = str(self._cfg("trigger_on", "both"))
            pieces = []
            if on in ("user", "both"):
                pieces.append("用户消息含 " + " / ".join(self._str_list("user_keywords")))
            if on in ("reply", "both"):
                pieces.append("回复含 " + " / ".join(self._str_list("reply_tags")))
            trigger_text = "keyword（" + "；".join(pieces) + "）"
        if info["mode"] == "clone":
            voice_text = (
                f"克隆（样本 {info['sample'] or '未配置'}，"
                f"{'可用' if info['sample_ok'] else '不可用：' + str(info['sample_error'])}）"
            )
        elif info["mode"] == "voicedesign":
            voice_text = "音色设计（" + (info["description"] or "未填写 voice_description") + "）"
        else:
            voice_text = "预置音色 " + str(self._cfg("preset_voice", "冰糖"))
        fallback = info.get("fallback") or "none"
        tool_text = (
            f"开（导演：{'开' if self._cfg('director_enabled', True) else '关'}"
            f"，上限 {self._int_cfg('tool_max_chars', 600)} 字）"
            if self._cfg("tool_enabled", True)
            else "关"
        )
        directed = self.stats.get("directed", 0)
        director_failed = self.stats.get("director_failed", 0)
        lines = [
            "语音接管 v1.8.3",
            f"工具调用：{tool_text}",
            f"导演统计：成功 {directed}｜退回原文 {director_failed}",
            f"触发：{trigger_text}",
            f"音色：{voice_text}（429 兜底：{'无' if fallback == 'none' else fallback}）",
            f"API Key：{'已配置' if info['api_key_set'] else '未配置'}",
            f"能力说明注入：{'开' if self._cfg('inject_capability_prompt', True) else '关'}",
            f"状态注入：{'开' if self._cfg('inject_last_voice_note', True) else '关'}（窗口 {self._int_cfg('last_voice_note_window_min', 30, 1)} 分钟）",
            (
                f"语音转文字：{'开' if self._cfg('stt_enabled', True) else '关'}"
                f"（{info.get('stt_model', 'mimo-v2.5-asr')}，已转 {stats.get('transcribed', 0)} 条，"
                f"失败 {stats.get('stt_failures', 0)}）"
            ),
            f"上限：{self._int_cfg('min_chars', 2)}~{self._int_cfg('max_chars', 200)} 字（超长只发文字）",
            f"缓存：{info['cache_files']} 个文件 / {info['cache_bytes'] / 1024:.1f}KB",
            (
                f"统计：语音 {self.stats.get('spoken', 0)} 次｜"
                f"缓存命中 {stats.get('cache_hits', 0)}｜"
                f"兜底 {stats.get('fallbacks', 0)}｜"
                f"超长转文字 {self.stats.get('too_long', 0)}｜"
                f"失败 {self.stats.get('failed', 0)}｜"
                f"最近 {stats.get('last_ms', 0)}ms"
            ),
        ]
        yield event.plain_result("\n".join(lines))

    @filter.command("语音试听", alias={"语音测试"})
    async def voice_test(self, event: AstrMessageEvent, text: GreedyStr):
        content = clean_for_tts(
            str(text).strip(), strip_emoji=bool(self._cfg("strip_emoji", True))
        )
        if not content:
            yield event.plain_result("格式：/语音试听 要念的内容")
            return
        try:
            audio_path = await self.tts.synthesize(content)
        except Exception as exc:
            yield event.plain_result(f"合成失败：{exc}")
            return
        yield event.chain_result([Comp.Record.fromFileSystem(str(audio_path))])

    @filter.command("语音重载")
    @filter.permission_type(PermissionType.ADMIN)
    async def voice_reload(self, event: AstrMessageEvent):
        self._refresh_conf_from_disk()
        ok = self.tts.reload()
        if ok:
            yield event.plain_result(f"已重载。参考音频：{self.tts.sample_path or '（预置音色模式）'}")
        else:
            yield event.plain_result(f"重载失败：{self.tts.sample_error}")
