# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7 (fork): group context messages, member nicknames,
# per-group whitelist/profile defaults, bot-offline alerts, image replies,
# @-mentioning the asker, WeChat reply-style hints, incoming images/voice,
# quote replies, incoming files, private chats with friends and a WebUI
# management panel (wechat/panel.py, views/panel).

from astrbot.api import logger
from astrbot.api.event import filter as event_filter
from astrbot.api.star import Star, register

if __package__:  # Inside AstrBot; tests import main as a top-level module.
    from .wechat import astrbot_compat as compat
    from .wechat import cron
    from .wechat.adapter import NativeWeChatAdapter
    from .wechat.monitor import AccountMonitor
    from .wechat.panel import WeChatPanel
    from .wechat.profiles import ProfileManager
    from .wechat.runtime import LogBuffer
else:
    from wechat import astrbot_compat as compat
    from wechat import cron
    from wechat.adapter import NativeWeChatAdapter
    from wechat.monitor import AccountMonitor
    from wechat.panel import WeChatPanel
    from wechat.profiles import ProfileManager
    from wechat.runtime import LogBuffer

# Importing the adapter registers the platform with AstrBot.
__all__ = ["NativeWeChatAdapter", "NativeWeChatPlugin"]

STYLE_HINT_BODY = (
    "微信不渲染 Markdown：不要用 **加粗**、# 标题、表格或代码块，"
    "用自然的短段落。可以适当使用微信自带表情代码，例如 [捂脸] [旺柴] [破涕为笑] "
    "[抱拳] [机智] [裂开] [OK] [强] [爱心]，微信会把它们显示成表情；不要用 [微笑]，"
    "它在中文网络里常被理解为嘲讽。"
)
DEFAULT_STYLE_HINT = (
    "你正在微信群里回复。"
    + STYLE_HINT_BODY
    + "群成员显示为「昵称(微信ID)」：昵称可以随意修改甚至"
    "和别人重名，判断谁是谁、某人@了谁时，以括号里的微信 ID 为准。"
)
DEFAULT_PRIVATE_STYLE_HINT = "你正在微信私聊里回复。" + STYLE_HINT_BODY


@register(
    "astrbot_plugin_personal_wechat",
    "shuizhaodemumu",
    "本机微信指定群及好友接入",
    "0.11.0",
)
class NativeWeChatPlugin(Star):
    """AstrBot only binds hooks defined in this module, so they all live here."""

    def __init__(self, context, config=None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.profiles = ProfileManager(context, self.config)
        self.monitor = AccountMonitor(context, self.config)
        self.panel_logs = LogBuffer()
        self.panel = WeChatPanel(self, self.panel_logs)
        try:
            self.panel.register(context)
        except Exception as exc:  # the adapter must work without its panel
            logger.error("Could not register the WeChat panel: %s", str(exc))

    async def initialize(self):
        """Discover allowed groups, apply their personas and start offline alerts."""
        self.panel_logs.attach()
        await self.profiles.configure()
        await self.monitor.start(
            compat.enabled_platforms(self.context.astrbot_config_mgr.default_conf)
        )

    async def terminate(self):
        await self.monitor.stop()
        self.panel_logs.detach()

    @event_filter.on_llm_response()
    async def deliver_cron_result(self, event, resp):
        """Legacy CronMessageEvent has no 4.30 wakeup metadata."""
        if event.get_platform_name() == "cron":
            payload = event.get_extra("cron_payload") or {}
            await cron.deliver_result(
                self.context, event, resp, str(payload.get("session") or "")
            )

    @event_filter.on_agent_done()
    async def deliver_wakeup_result(self, event, run_context, resp):
        """Only the completed main turn may supply a fallback on AstrBot 4.30."""
        session = cron.wakeup_session(event)
        if session and getattr(run_context, "run_end_reason", None) == "completed":
            await cron.deliver_result(self.context, event, resp, session)

    @event_filter.on_llm_request()
    async def add_wechat_style_hint(self, event, req):
        """Tell the model how WeChat renders replies (no Markdown, face codes)."""
        if event.get_platform_name() != compat.PLATFORM_TYPE:
            return
        if event.is_private_chat():
            hint = self.config.get(
                "private_reply_style_hint", DEFAULT_PRIVATE_STYLE_HINT
            )
        else:
            hint = self.config.get("reply_style_hint", DEFAULT_STYLE_HINT)
        if isinstance(hint, str) and hint.strip():
            req.system_prompt = f"{req.system_prompt or ''}\n\n{hint.strip()}".strip()
