"""VoiceReply 官方插件间服务协议（AstrBot 4.30.4+）。"""

from __future__ import annotations

from typing import Any, Protocol

try:
    from .service_compat import service_contract
except ImportError:  # pragma: no cover
    from service_compat import service_contract  # type: ignore[no-redef]


@service_contract("voice-synthesis")
class VoiceSynthesisService(Protocol):
    """供其他插件查询语音接管就绪状态与合成一段语音文件。"""

    async def status(self) -> dict[str, Any]:
        """返回语音合成配置与参考音频就绪状态。"""
        ...

    async def synthesize(self, text: str) -> str:
        """按当前插件人设音色合成一段本地音频并返回路径。"""
        ...
