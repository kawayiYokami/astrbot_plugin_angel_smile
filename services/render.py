"""StickerRenderer: resolves :meme_name: tokens in LLM output to images."""

import asyncio
import base64
import random
import re
from pathlib import Path
from typing import List

from astrbot.api import logger
from astrbot.core.message.components import (
    BaseMessageComponent,
    ComponentType,
    Image,
    Plain,
)


class StickerImage(BaseMessageComponent):
    """以 OneBot 表情样式（image 段 sub_type=1）发送的图片段。

    刻意不继承 Image：aiocqhttp 发送侧的 _from_segment_to_dict 对 Image 走
    base64 硬编码分支，sub_type / summary 会被丢弃；非 Image 类型则落到
    segment.toDict() 兜底，原样透传给协议端。

    file 必须在构造前就备成 base64:// 或可访问 URL——兜底调用的是同步
    toDict()，里面不能 await。
    """

    type: ComponentType = ComponentType.Image
    file: str = ""
    sub_type: int = 1
    summary: str = "[动画表情]"

    def toDict(self) -> dict:
        return {
            "type": "image",
            "data": {
                "file": self.file,
                "sub_type": self.sub_type,
                "summary": self.summary,
            },
        }


def register_sticker_component() -> bool:
    """把 StickerImage 登记进框架的空消息校验表。

    RespondStage._is_empty_message_chain 用 type(comp) 精确匹配组件类来判断
    消息是否为空；StickerImage 不在表里会被整条丢弃（日志：
    "The message is empty; skipping the respond stage."）。

    Returns:
        True 表示注册成功，可以按表情样式发送。
    """
    try:
        from astrbot.core.pipeline.respond.stage import RespondStage

        RespondStage._component_validators[StickerImage] = lambda comp: bool(comp.file)
        return True
    except Exception as exc:  # pragma: no cover - 依赖框架内部结构
        logger.warning(f"AngelSmile: 注册表情组件校验器失败，退回普通图片: {exc}")
        return False


def unregister_sticker_component() -> None:
    """撤销 register_sticker_component 的注册。"""
    try:
        from astrbot.core.pipeline.respond.stage import RespondStage

        RespondStage._component_validators.pop(StickerImage, None)
    except Exception:  # pragma: no cover - 框架结构变化时静默
        pass


# 贴纸标记两侧可能被 LLM 套上的包裹符号。只有成对出现才剥，单侧一律不动，
# 避免误伤正文里本来就在用的括号。
_WRAPPER_PAIRS = {
    "[": "]",
    "【": "】",
    "（": "）",
    "(": ")",
    "「": "」",
    "『": "』",
    "“": "”",
}


def _expand_wrapper(text: str, start: int, end: int) -> tuple[int, int]:
    """把紧贴贴纸标记的成对包裹符号一并纳入替换范围。

    LLM 常写成 ``[:坏笑:]``、``【:坏笑:】`` 这类形式，只替换 ``:坏笑:``
    会在消息里留下孤零零的括号。这里只在两侧确实成对时向外扩一格。
    """
    if start > 0 and end < len(text):
        opener, closer = text[start - 1], text[end]
        if _WRAPPER_PAIRS.get(opener) == closer:
            return start - 1, end + 1
    return start, end


class StickerRenderer:
    def __init__(self, storage):
        self.storage = storage

    def build_prompt_injection(self, max_stickers: int = 1) -> str:
        """构造追加到系统提示末尾的 `<贴纸>` 块。

        输出只由表情名清单与数量上限决定，两者不变时字节相同——可变部分
        留在提示末尾，前面整段提示词与工具定义都能命中缓存。

        没有可用贴纸名时返回空串：没有名字就没有可指导的内容，整块不注入。
        """
        names = self.storage.get_available_meme_names()
        if not names:
            return ""
        name_list = "、".join(names)
        example = f":{names[0]}:"
        return (
            "<贴纸>\n"
            f"贴纸是表情图片。要发贴纸，就在回复正文里写半角冒号包住名字，例如 {example}\n"
            f"可用贴纸名：{name_list}\n"
            f"发出去之后，群里看到的是那张图，不是 {example} 这几个字；正文其余部分照常显示，位置不变。\n"
            "冒号要半角。写成全角、或者名字不在清单里，那几个字会原样出现在群里。\n"
            "不要在图片前后解释你发了什么，图本身就是那句话。\n"
            "什么时候配：闲聊、语气里有明确情绪（吐槽、委屈、得意、看戏）时配一个。"
            "讲步骤、报进度、写代码、处理正事时不配。\n"
            f"每条回复最多 {max_stickers} 个。名字只能取自上面那行，清单外的写法不会变成图片，"
            "也不要自己拼一个。\n"
            "</贴纸>"
        )

    async def _build_image(self, path: Path, sticker_style: bool):
        """构造贴纸组件。

        sticker_style 为 True 时走 OneBot 表情样式（image 段 sub_type=1），
        否则维持普通图片。读取失败时退回普通图片，不拖垮整条回复。
        """
        if not sticker_style:
            return Image.fromFileSystem(str(path))
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            logger.warning(f"AngelSmile: 读取贴纸失败，退回普通图片 {path}: {exc}")
            return Image.fromFileSystem(str(path))
        return StickerImage(file=f"base64://{base64.b64encode(raw).decode()}")

    @staticmethod
    def _sticker_pattern(index) -> "re.Pattern | None":
        """按表情库构造贴纸标记正则，名字长的优先匹配。"""
        names = sorted((re.escape(name) for name in index), key=len, reverse=True)
        return re.compile(r":(" + "|".join(names) + r"):")

    def strip_sticker_tokens(self, text: str) -> str:
        """剥掉文本里的贴纸标记，供不经过渲染的发送通道使用。

        工具直发的文本不会被 `render_text` 处理，`:坏笑:` 留着只会原样显示成
        文字；标记连着成对的包裹符号一起去掉。只认表情库里真实存在的名字，
        未知的 `:xxx:` 当普通文字保留。
        """
        if not text:
            return text
        try:
            index = self.storage.scan_meme_index()
            if not index:
                return text
            pattern = self._sticker_pattern(index)
            pieces = []
            last_end = 0
            for match in pattern.finditer(text):
                start, end = _expand_wrapper(text, match.start(), match.end())
                if start < last_end:
                    continue
                pieces.append(text[last_end:start])
                last_end = end
            pieces.append(text[last_end:])
            return "".join(pieces)
        except Exception as exc:  # 剥标记失败不该阻断发送
            logger.warning(f"AngelSmile: 剥离贴纸标记失败: {exc}")
            return text

    async def render_text(self, text: str, sticker_style: bool = False) -> List:
        """Replace :meme_name: tokens with Image components.

        Args:
            sticker_style: True 时贴纸按 OneBot 表情样式发送（仅 aiocqhttp
                平台有意义），否则发送普通图片。
        """
        components: List = []
        try:
            index = self.storage.scan_meme_index()
            if not index:
                return [Plain(text)]

            # Build regex matching only available meme names
            pattern = self._sticker_pattern(index)
            last_end = 0

            for match in pattern.finditer(text):
                meme_name = match.group(1)
                variants = index.get(meme_name, [])
                start, end = match.start(), match.end()
                if variants:
                    start, end = _expand_wrapper(text, start, end)

                if start > last_end:
                    components.append(Plain(text[last_end:start]))

                if variants:
                    selected = random.choice(variants)
                    components.append(await self._build_image(selected, sticker_style))
                else:
                    components.append(Plain(match.group(0)))

                last_end = end

            if last_end < len(text):
                components.append(Plain(text[last_end:]))
        except Exception as exc:
            logger.error(f"AngelSmile: 处理表情标签时出错: {exc}", exc_info=True)
            components = [Plain(text)]
        return components
