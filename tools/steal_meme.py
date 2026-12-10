"""Meme tool: ingest images into .meme/ sticker library."""

from dataclasses import dataclass, field
from typing import Protocol

from astrbot.api import FunctionTool
from astrbot.api.event import AstrMessageEvent

from ..constants import MEME_TOOL_NAME


class MemeManagerProtocol(Protocol):
    async def ingest_meme(self, emotion: str, path: str) -> str: ...


@dataclass
class MemeIngestTool(FunctionTool):
    manager: MemeManagerProtocol | None = field(repr=False, default=None)
    name: str = MEME_TOOL_NAME
    description: str = (
        "把一张图片存进贴纸库，之后就能在聊天里用 :名字: 发送。"
        "只在需要新增贴纸时调用；发送贴纸不需要调用任何工具。"
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "emotion": {
                    "type": "string",
                    "description": "保存后即 :这个名字: 里的名字。用短词，不要带冒号、空格、斜杠。",
                },
                "path": {
                    "type": "string",
                    "description": "图片来源：本地绝对路径、file:/// 或 http(s) 链接。",
                },
            },
            "required": ["emotion", "path"],
        }
    )

    async def run(
        self,
        event: AstrMessageEvent,
        emotion: str,
        path: str,
    ) -> str:
        _ = event
        if self.manager is None:
            raise RuntimeError("MemeIngestTool manager is not initialized")
        return await self.manager.ingest_meme(emotion=emotion, path=path)
