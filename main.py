from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.message.components import Plain
from astrbot.core.provider.entities import ProviderRequest

from .constants import MEME_TOOL_NAME
from .models import PluginPaths
from .services.meme_manager import MemeManager
from .services.render import (
    StickerRenderer,
    register_sticker_component,
    unregister_sticker_component,
)
from .services.storage import MemeStorage
from .tools.steal_meme import MemeIngestTool


@register(
    "astrbot_plugin_angel_smile",
    "OpenAI",
    "天使之笑：允许 LLM 在回答中插入表情包，并支持自动偷取表情包入库。",
    "2.4.4",
)
class AngelSmilePlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        # 插件自身配置（AstrBotConfig，dict 子类，带 schema）。
        # 由框架通过 config 参数注入；context.get_config() 返回的是全局
        # AstrBot 配置，不能用于插件配置。
        self.config = config if isinstance(config, dict) else {}

        plugin_dir = Path(__file__).resolve().parent
        data_dir = Path(StarTools.get_data_dir())
        paths = PluginPaths(
            plugin_dir=plugin_dir,
            data_dir=data_dir,
            meme_dir=data_dir / "memes",
        )

        self.storage = MemeStorage(paths=paths)
        self.renderer = StickerRenderer(storage=self.storage)
        self.manager = MemeManager(storage=self.storage)

        # OneBot 表情样式发送（image 段 sub_type=1）需要把 StickerImage 登记进
        # 框架的空消息校验表；登记失败就退回普通图片，不影响发图。
        self._sticker_style_ready = register_sticker_component()

        self.context.provider_manager.llm_tools.remove_func(MEME_TOOL_NAME)
        self.meme_tool = MemeIngestTool(manager=self.manager)
        self.context.add_llm_tools(self.meme_tool)

        # -- 注册 WebUI API 路由（表情库管理页）--
        try:
            from .web_api import register_all_routes

            register_all_routes(self.context, self.storage, self.manager, plugin=self)
            logger.info("AngelSmile: 已注册表情管理 WebUI API 路由")
        except Exception as e:  # pragma: no cover - 兼容旧版 AstrBot
            logger.warning(f"AngelSmile: WebUI API 路由注册失败（不影响核心功能）: {e}")

    async def initialize(self):
        self.storage.initialize()
        self.manager.initialize()
        logger.info("AngelSmile: 插件已初始化")

    async def terminate(self):
        self.context.provider_manager.llm_tools.remove_func(self.meme_tool.name)
        unregister_sticker_component()
        logger.info("AngelSmile: 插件已停止")

    @filter.on_llm_request()
    async def on_llm_req(self, event: AstrMessageEvent, req: ProviderRequest):
        _ = event
        # 工具描述固定在 MemeIngestTool 里，这里不再每轮改写：工具定义位于
        # 请求体最前段，每轮一改就整段前缀缓存失效，代价远大于省下的那点信息。
        instruction_prompt = self.renderer.build_prompt_injection(
            max_stickers=self.config.get("max_stickers_per_message", 1)
        )
        if not instruction_prompt:
            return
        req.system_prompt = f"{req.system_prompt or ''}\n\n{instruction_prompt}"

    @filter.on_using_llm_tool()
    async def strip_stickers_in_tool_messages(
        self, event: AstrMessageEvent, tool, tool_args, *args, **kwargs
    ):
        """`send_message_to_user` 不经过 decorating 钩子，这里补一次剥离。

        工具直发的文本不会被渲染成贴纸，标记留着只会让群里出现 `:坏笑:` 这种
        字面量。钩子拿到的 tool_args 就是随后展开执行的同一个 dict，就地改写生效。
        """
        try:
            if getattr(tool, "name", "") != "send_message_to_user":
                return

            messages = (tool_args or {}).get("messages")
            if not isinstance(messages, list):
                return

            for item in messages:
                if not isinstance(item, dict) or item.get("type") != "plain":
                    continue
                text = item.get("text")
                if not isinstance(text, str) or not text:
                    continue
                stripped = self.renderer.strip_sticker_tokens(text)
                if stripped != text:
                    logger.debug("AngelSmile: 工具直发文本剥离贴纸标记")
                item["text"] = stripped
        except Exception as e:
            logger.warning(f"AngelSmile: 清理工具直发文本失败: {e}")

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent):
        result = event.get_result()
        # OneBot 平台按表情样式发送（image 段 sub_type=1），其它平台维持普通图片
        sticker_style = (
            self._sticker_style_ready and event.get_platform_name() == "aiocqhttp"
        )
        new_chain = []
        for item in result.chain:
            if isinstance(item, Plain):
                new_chain.extend(
                    await self.renderer.render_text(
                        item.text,
                        sticker_style=sticker_style,
                    )
                )
            else:
                new_chain.append(item)
        result.chain = new_chain

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent):
        _ = event
        return None
