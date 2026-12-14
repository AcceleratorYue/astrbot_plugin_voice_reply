"""配置映射：逻辑名 ↔ 嵌套结构。

为什么需要这一层
----------------
设置界面要按功能区划分组，AstrBot 的 ``_conf_schema.json`` 用
``{"type": "object", "items": {...}}`` 表达分组，落到配置文件里就是嵌套 dict。

但插件代码通篇用平铺的逻辑名读取配置（``_cfg("api_key")`` 之类），
如果直接把嵌套结构塞进 ``_cfg``，每个调用点都要改成点号路径，容易改漏。

所以这里维护一张唯一的映射表：

    逻辑名（代码里用的）  →  (分组, 组内键名, schema 片段)

- ``_conf_schema.json`` 由本表生成（``python -m ...build_schema``）；
- 旧版配置迁移靠本表知道每个平铺键该挪到哪个分组；
- ``_cfg`` 靠本表把逻辑名解析成嵌套路径。

三处共用一张表，就不会出现"界面改了但代码没跟上"的漂移。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Entry:
    """一个配置项：逻辑名 + 组内键名 + schema 定义。"""

    flat: str
    key: str
    schema: dict[str, Any] = field(default_factory=dict)


@dataclass
class Group:
    """一个配置分组，对应界面上的一个折叠区。"""

    key: str
    title: str
    hint: str
    entries: list[Entry] = field(default_factory=list)

    def add(
        self,
        flat: str,
        key: str,
        schema: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        """登记一个配置项。schema 可以直接传 dict，也可以用关键字展开。"""
        item = dict(schema or {})
        item.update(extra)
        self.entries.append(Entry(flat=flat, key=key, schema=item))


def _bool(desc: str, default: bool, hint: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {"description": desc, "type": "bool", "default": default}
    if hint:
        item["hint"] = hint
    return item


def _int(desc: str, default: int, hint: str = "", lo: int | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"description": desc, "type": "int", "default": default}
    if lo is not None:
        item["slider"] = {"min": lo, "max": max(default * 4, 60), "step": 1}
    if hint:
        item["hint"] = hint
    return item


def _str(desc: str, default: str = "", hint: str = "", **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"description": desc, "type": "string", "default": default}
    if hint:
        item["hint"] = hint
    item.update(extra)
    return item


def _text(desc: str, default: str = "", hint: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {"description": desc, "type": "text", "default": default}
    if hint:
        item["hint"] = hint
    return item


def _list(desc: str, default: list[str] | None = None, hint: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {
        "description": desc,
        "type": "list",
        "items": {"type": "string"},
        "default": default or [],
    }
    if hint:
        item["hint"] = hint
    return item


# ---------------------------------------------------------------- 分组定义
# 顺序即界面顺序：最常用的排最上面，调参/底层排下面。

GROUPS: list[Group] = []


def _group(key: str, title: str, hint: str) -> Group:
    group = Group(key=key, title=title, hint=hint)
    GROUPS.append(group)
    return group


# 1. 语音工具（主路径）
g = _group(
    "speak",
    "【语音工具】模型自主发声",
    "这是现在的推荐用法：模型想用声音回应时自己调用 speak 工具，"
    "主模型只给核心意图与情绪，表演细节交给下面的「导演」处理。",
)
g.add(
    "tool_enabled",
    "enabled",
    **_bool(
        "启用 speak 工具",
        True,
        "关闭后模型不能再自主调用语音，只剩下面的关键词/标签触发（旧路径）。",
    ),
)
g.add(
    "tool_max_chars",
    "max_chars",
    **_int(
        "单次朗读上限（字）",
        600,
        "模型一次最多能说多少字。超出会提示模型自己压缩成核心几句，而不是截断。",
        lo=50,
    ),
)

# 2. 子智能体导演
g = _group(
    "director",
    "【导演】子智能体负责表演",
    "主模型只给出 content（核心意图）和 emotion（核心情绪），"
    "由子智能体整理朗读文本、选风格、插音频标签、写导演指令。"
    "程序侧不做情绪判定或标签编排。",
)
g.add(
    "director_enabled",
    "enabled",
    **_bool(
        "启用子智能体导演",
        True,
        "关闭后直接朗读模型给的原话，不做整理与表演设计（省一次模型调用，但听感平淡）。",
    ),
)
g.add(
    "director_provider_id",
    "provider_id",
    **_str(
        "导演模型 Provider ID",
        "",
        "留空=跟随当前会话模型。建议填一个便宜、快的模型专门做导演，"
        "可以在 WebUI「服务提供商」里查到 ID。",
    ),
)
g.add(
    "director_context_enabled",
    "context_enabled",
    **_bool(
        "让导演参考聊天上下文",
        True,
        "把最近几轮对话作为语境传给子智能体，帮助判断语气、亲疏关系和当前氛围。",
    ),
)
g.add(
    "director_context_messages",
    "context_messages",
    **_int("传入的历史消息条数", 6, "只取最近 N 条；调大会增加 token 消耗。", lo=0),
)
g.add(
    "director_timeout",
    "timeout",
    **_int(
        "导演超时（秒）",
        45,
        "子智能体超时或报错时自动退回「原文直接朗读 + 情绪当风格」，不会因此发不出语音。",
        lo=5,
    ),
)
g.add(
    "director_prompt",
    "prompt",
    **_text(
        "导演系统提示词（留空用内置）",
        "",
        "留空使用插件内置的导演提示词。自定义时可用 {max_chars} 占位符。",
    ),
)

# 3. 音色
g = _group("voice", "【音色】用谁的声音说话", "三种模式任选其一；克隆模式需要一段参考音频。")
g.add(
    "voice_mode",
    "mode",
    {
        "description": "音色来源",
        "type": "string",
        "options": ["clone", "preset", "voicedesign"],
        "default": "clone",
        "hint": "clone=用参考音频克隆音色（推荐）；preset=官方预置音色；voicedesign=用文字描述设计音色。",
    },
)
g.add(
    "reference_audio",
    "reference_audio",
    **_str(
        "参考音频路径",
        "",
        "克隆模式必填。支持 wav / mp3，不超过 10MB。建议用一段 5~15 秒、干净人声、无背景音乐的录音。",
    ),
)
g.add(
    "preset_voice",
    "preset",
    {
        "description": "预置音色名",
        "type": "string",
        "options": ["mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"],
        "default": "冰糖",
        "hint": "仅 preset 模式使用。冰糖/茉莉=女声，苏打/白桦=男声，Mi 开头为英文音色。",
    },
)
g.add(
    "voice_description",
    "description",
    **_text(
        "音色描述 / 默认导演词",
        "少女音，清亮甜美，略带撒娇，语速偏快，语气活泼",
        "voicedesign 模式下这是音色设计描述（必填）；"
        "clone/preset 模式下，子智能体没给出导演指令时用它兜底。",
    ),
)
g.add(
    "style_prompt",
    "style_prompt",
    **_text("追加风格指令", "", "会拼在导演指令后面，用来长期固定某种说话习惯。一般留空。"),
)
g.add(
    "fallback_mode",
    "fallback_mode",
    {
        "description": "限流兜底音色",
        "type": "string",
        "options": ["none", "clone", "preset", "voicedesign"],
        "default": "none",
        "hint": "克隆模型被 429 限流时自动改用哪个模式重试。推荐 preset（预置音色成功率高）。",
    },
)
g.add("clone_model", "clone_model", **_str("克隆模型名", "mimo-v2.5-tts-voiceclone", "一般不用改。"))
g.add("preset_model", "preset_model", **_str("预置模型名", "mimo-v2.5-tts", "一般不用改。"))
g.add(
    "design_model",
    "design_model",
    **_str("音色设计模型名", "mimo-v2.5-tts-voicedesign", "一般不用改。"),
)

# 4. 触发（旧路径）
g = _group(
    "trigger",
    "【旧路径】关键词 / 标签触发",
    "启用 speak 工具后，这条路径只在模型没调用工具时兜底，也可以完全关掉。"
    "它不经过导演，直接用固定音色朗读整条回复。",
)
g.add(
    "trigger_mode",
    "mode",
    {
        "description": "触发方式",
        "type": "string",
        "options": ["keyword", "always"],
        "default": "keyword",
        "hint": "keyword=命中关键词/标签才发语音；always=所有 LLM 回复都发语音。",
    },
)
g.add(
    "trigger_on",
    "on",
    {
        "description": "触发来源",
        "type": "string",
        "options": ["both", "user", "reply"],
        "default": "both",
        "hint": "user=用户消息里含触发词；reply=模型回复里含标签；both=两者任一。",
    },
)
g.add(
    "user_keywords",
    "user_keywords",
    **_list("用户消息触发词", ["语音"], "用户消息包含任一关键词时，把这次回复发成语音。"),
)
g.add(
    "reply_tags",
    "reply_tags",
    **_list(
        "回复内触发标签",
        ["（语音）", "[语音]", "【语音】"],
        "模型回复里出现这些标签时发语音；标签本身会被剥掉，不会发给用户。",
    ),
)

# 5. 提示词
g = _group(
    "prompt",
    "【提示词】注入给主模型的内容",
    "这些文字会临时拼到系统提示词末尾，不写入对话历史。"
    "启用 speak 工具后，主模型不再需要自己写 [style:]/[sfx:] 标记——"
    "那是导演的工作，所以「演技标记」默认会自动停用。",
)
g.add(
    "inject_capability_prompt",
    "capability_enabled",
    **_bool("注入能力说明", True, "让角色知道自己有 speak 工具、什么时候该用。"),
)
g.add("capability_prompt", "capability", **_text("能力说明内容", "", "可用占位符：无。"))
g.add(
    "acting_enabled",
    "acting_enabled",
    **_bool(
        "启用演技标记（仅旧路径）",
        True,
        "仅在 speak 工具关闭时生效。启用后旧路径的模型回复可以写 [style:温柔]、[sfx:轻笑] 控制语气；"
        "工具启用时这些标记没有意义，会自动停用。",
    ),
)
g.add(
    "inject_acting_prompt",
    "acting_inject",
    **_bool("注入演技说明（仅旧路径）", True, "同「启用演技标记」，只在旧路径生效。"),
)
g.add("acting_prompt", "acting", **_text("演技说明内容", "", "可用占位符：{styles}、{sfx}。"))
g.add(
    "acting_style_list",
    "styles",
    **_list("可用风格词（导演词表）", [], "留空=用内置 MiMo 官方推荐词表。同时作为导演可选的风格词。"),
)
g.add(
    "acting_sfx_list",
    "sfx",
    **_list("可用音频标签（导演词表）", [], "留空=用内置 MiMo 官方推荐标签表。同时作为导演可选的音频标签。"),
)
g.add(
    "inject_last_voice_note",
    "last_voice_enabled",
    **_bool("注入上一条语音状态", True, "告诉模型它上一条回复是语音发出的（对话记录里只有文字）。"),
)
g.add(
    "last_voice_note_window_min",
    "last_voice_window",
    **_int("状态有效窗口（分钟）", 30, "超过这个时间就不再提示。", lo=1),
)
g.add("last_voice_note", "last_voice", **_text("状态说明内容", "", "可用占位符：{ago}、{chars}。"))

# 6. 长度与清洗
g = _group("limits", "【长度与清洗】", "只影响「旧路径」的整条回复朗读；speak 工具用上面的 tool_max_chars。")
g.add("max_chars", "max_chars", **_int("旧路径朗读上限（字）", 200, "超过就只发文字，不发语音。", lo=10))
g.add("min_chars", "min_chars", **_int("最短朗读长度（字）", 2, "太短不值得单独发一条语音。", lo=1))
g.add(
    "strip_emoji",
    "strip_emoji",
    **_bool("朗读前去掉表情符号", True, "emoji 念不出来，去掉更自然。"),
)

# 7. 定时任务与主动消息
g = _group(
    "proactive",
    "【主动消息】定时任务 / cron",
    "AstrBot 的定时任务不经过发送前钩子，需要单独接管。",
)
g.add(
    "proactive_voice_enabled",
    "enabled",
    **_bool(
        "接管定时任务语音",
        True,
        "定时任务和 send_message_to_user 直接调用 Context.send_message，"
        "绕过普通回复链路；开启后插件会拦截带触发标签的纯文本主动消息。",
    ),
)
g.add(
    "proactive_always_voice",
    "always",
    **_bool("主动消息一律发语音", False, "不开时只转换带「（语音）」等标签的主动消息。"),
)
g.add(
    "cron_fallback_enabled",
    "cron_fallback",
    **_bool(
        "定时任务未发送时兜底补发",
        True,
        "模型只写最终回复、没调 send_message_to_user 时，补发出去，避免消息静默丢失。",
    ),
)
g.add(
    "cron_tool_prompt",
    "cron_prompt",
    **_bool(
        "向定时任务注入发送规则",
        True,
        "告知 cron 环境的模型：必须调用工具把内容发出去，只写回复等于没发。",
    ),
)

# 8. 语音转文字
g = _group("stt", "【语音转文字】听懂用户发来的语音", "用户发语音时自动转写成文字再交给模型。")
g.add(
    "stt_enabled",
    "enabled",
    **_bool("启用语音转文字", True, "AstrBot 内置 STT 开启时本项会自动跳过，避免重复转写。"),
)
g.add("stt_model", "model", **_str("转写模型", "mimo-v2.5-asr", "一般不用改。"))
g.add(
    "stt_language",
    "language",
    {"description": "识别语言", "type": "string", "options": ["auto", "zh", "en"], "default": "auto"},
)
g.add("stt_message_prefix", "prefix", **_str("转写结果前缀", "", "例如填「[语音]」，转写文本会带上前缀，便于模型区分。"))

# 9. 接口与网络
g = _group("api", "【接口与网络】MiMo API", "填错这里插件完全不能发声，排障先看这一组。")
g.add("api_key", "key", **_str("API Key", "", "在 MiMo 开放平台获取，形如 sk-xxxx。"))
g.add("api_base", "base", **_str("API 地址", "https://api.xiaomimimo.com/v1", "国内可直连，一般不用改。"))
g.add("proxy", "proxy", **_str("代理地址", "", "形如 http://127.0.0.1:7890。留空=直连。"))
g.add("timeout", "timeout", **_int("请求超时（秒）", 60, "长文本合成会更慢，不要设太小。", lo=10))
g.add("retry", "retry", **_int("失败重试次数", 1, "仅对网络错误和 5xx 重试；429 交给「限流兜底」。", lo=0))
g.add("concurrency", "concurrency", **_int("并发上限", 2, "同时最多几个合成请求。", lo=1))

# 10. 缓存
g = _group("cache", "【缓存】相同的台词不重复合成", "按「模型+音色+导演指令+文本」做键，命中直接复用音频。")
g.add("cache_enabled", "enabled", **_bool("启用音频缓存", True))
g.add("cache_max_files", "max_files", **_int("最多缓存文件数", 200, "超出后按最近使用时间清理。", lo=10))

# 11. 生效范围
g = _group("scope", "【生效范围】哪些会话可以用语音", "留空表示全部会话生效；填了白名单就只对白名单生效。")
g.add(
    "whitelist",
    "whitelist",
    **_list("白名单", [], "支持 UMO（如 napcat:GroupMessage:123456）或其中的片段。留空=不限制。"),
)
g.add("blacklist", "blacklist", **_list("黑名单", [], "命中即不生效，优先级高于白名单。"))

# ---------------------------------------------------------------- 派生索引
FLAT_TO_PATH: dict[str, tuple[str, str]] = {
    entry.flat: (group.key, entry.key) for group in GROUPS for entry in group.entries
}
PATH_TO_FLAT: dict[tuple[str, str], str] = {
    path: flat for flat, path in FLAT_TO_PATH.items()
}
GROUP_BY_KEY: dict[str, Group] = {group.key: group for group in GROUPS}

# 所有逻辑名（用于校验代码里 _cfg 的键都真实存在）
ALL_FLAT: frozenset[str] = frozenset(FLAT_TO_PATH)

MIGRATION_MARK = "config_layout_version"
LAYOUT_VERSION = 2


def build_schema(extra_top: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成 ``_conf_schema.json`` 内容。

    总开关 ``enabled`` 放在最前面单独一项（不归入任何分组），
    这样它永远在界面最顶端，任何时候都能一键停用整个插件。
    """
    schema: dict[str, Any] = {
        "enabled": _bool(
            "启用插件",
            True,
            "总开关。关闭后不接管任何语音：不注入提示词、不响应工具调用、不处理定时任务。",
        )
    }
    schema.update(extra_top or {})
    for group in GROUPS:
        items: dict[str, Any] = {}
        for entry in group.entries:
            items[entry.key] = entry.schema
        schema[group.key] = {
            "description": group.title,
            "type": "object",
            "hint": group.hint,
            "items": items,
        }
    return schema


def resolve(config: Any, flat: str, default: Any = None) -> Any:
    """按逻辑名从嵌套配置里取值，兼容旧版平铺结构。"""
    path = FLAT_TO_PATH.get(flat)
    if path is None:
        return default
    group_key, inner_key = path
    try:
        group = config.get(group_key)
    except Exception:
        group = None
    if isinstance(group, dict) and inner_key in group:
        return group[inner_key]
    # 旧版平铺结构：值就躺在顶层
    try:
        if flat in config:
            return config.get(flat)
    except Exception:
        pass
    return default


def flatten(config: Any) -> dict[str, Any]:
    """把嵌套配置摊平成逻辑名 -> 值，供状态命令/调试使用。"""
    out: dict[str, Any] = {}
    for flat in FLAT_TO_PATH:
        out[flat] = resolve(config, flat)
    return out


def migrate_flat_to_nested(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """把旧版平铺配置转成嵌套结构。

    返回 (新配置, 被搬迁的逻辑名列表)。已经是嵌套结构时返回原样。
    """
    if not isinstance(data, dict):
        return data, []
    moved: list[str] = []
    result = dict(data)
    # 总开关与迁移标记留在顶层，不参与分组搬迁
    root_keys = {"enabled", MIGRATION_MARK}
    for group in GROUPS:
        existing = result.get(group.key)
        nested = dict(existing) if isinstance(existing, dict) else {}
        for entry in group.entries:
            if entry.flat in root_keys:
                continue
            if entry.flat in result:
                value = result.pop(entry.flat)
                # 嵌套里已有值时不覆盖（避免二次迁移把新值冲掉）
                if entry.key not in nested:
                    nested[entry.key] = value
                moved.append(entry.flat)
        if nested or existing is not None:
            result[group.key] = nested
    # 标记放最前面，人工看配置时一眼能确认版本
    ordered = {MIGRATION_MARK: result.pop(MIGRATION_MARK, LAYOUT_VERSION)}
    ordered.update(result)
    return ordered, moved


def validate_schema(schema: dict[str, Any]) -> list[str]:
    """自检：schema 与本表是否一致，返回问题列表。"""
    problems: list[str] = []
    for group in GROUPS:
        node = schema.get(group.key)
        if not isinstance(node, dict):
            problems.append(f"schema 缺少分组 {group.key}")
            continue
        if node.get("type") != "object":
            problems.append(f"分组 {group.key} 不是 object 类型")
        items = node.get("items") or {}
        for entry in group.entries:
            if entry.key not in items:
                problems.append(f"分组 {group.key} 缺少配置项 {entry.key}")
            elif items[entry.key].get("type") not in {"bool", "int", "float", "string", "text", "list"}:
                problems.append(f"{group.key}.{entry.key} 类型不合法")
    return problems
