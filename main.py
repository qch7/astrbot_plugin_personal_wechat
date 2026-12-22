# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7 (fork): group context messages, member nicknames,
# per-group whitelist/profile defaults, bot-offline alerts, image replies,
# @-mentioning the asker, WeChat reply-style hints, incoming images/voice,
# quote replies, incoming files, private chats with friends and a WebUI
# management panel (wechat/panel.py, views/panel).

import asyncio
import copy
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp
from astrbot.api import logger, sp
from astrbot.api.event import MessageChain
from astrbot.api.event import filter as event_filter
from astrbot.api.star import Star, register
from astrbot.core.utils.session_lock import session_lock_manager

if __package__:  # Inside AstrBot; tests import main as a top-level module.
    from .wechat import astrbot_compat as compat
    from .wechat import bridge_client as bridge
    from .wechat import cron
    from .wechat.adapter import NativeWeChatAdapter
    from .wechat.panel import WeChatPanel
    from .wechat.runtime import LogBuffer
else:
    from wechat import astrbot_compat as compat
    from wechat import bridge_client as bridge
    from wechat import cron
    from wechat.adapter import NativeWeChatAdapter
    from wechat.panel import WeChatPanel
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
    def __init__(self, context, config=None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.watch_task = None
        # Offline-alert tracking per platform ID, also shown in the panel.
        self.alert_state = {}
        self.panel_logs = LogBuffer()
        self.panel = WeChatPanel(self, self.panel_logs)
        try:
            self.panel.register(context)
        except Exception as exc:  # the adapter must work without its panel
            logger.error("Could not register the WeChat panel: %s", str(exc))

    async def initialize(self):
        """Discover allowed groups, apply their personas and start offline alerts."""
        self.panel_logs.attach()
        await self.configure_groups()
        platforms = [
            p
            for p in self.context.astrbot_config_mgr.default_conf.get("platform", [])
            if p.get("type") == "native_wechat" and p.get("enable")
        ]
        await self._stop_watch()
        if platforms and self.alert_sessions():
            self.watch_task = asyncio.create_task(self.watch_accounts(platforms))

    async def _stop_watch(self):
        if self.watch_task:
            task, self.watch_task = self.watch_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def terminate(self):
        await self._stop_watch()
        self.panel_logs.detach()

    @event_filter.on_llm_response()
    async def deliver_cron_result(self, event, resp):
        """Legacy CronMessageEvent has no 4.30 wakeup metadata."""
        if event.get_platform_name() == "cron":
            payload = event.get_extra("cron_payload") or {}
            await self._deliver_cron(event, resp, str(payload.get("session") or ""))

    @event_filter.on_agent_done()
    async def deliver_wakeup_result(self, event, run_context, resp):
        """Only the completed main turn may supply a fallback on AstrBot 4.30."""
        session = cron.wakeup_session(event)
        if session and getattr(run_context, "run_end_reason", None) == "completed":
            await self._deliver_cron(event, resp, session)

    async def _deliver_cron(self, event, resp, session):
        if event.get_extra(cron.CRON_DELIVERED_EXTRA) or event.get_extra(
            cron.CRON_ATTEMPT_EXTRA
        ):
            return
        parts = session.split(":", 2)
        if (
            len(parts) != 3
            or parts[1] not in ("GroupMessage", "FriendMessage")
            or not parts[2]
        ):
            return
        platform_id = parts[0]
        platforms = self.context.astrbot_config_mgr.default_conf.get("platform", [])
        if not any(
            p.get("id") == platform_id
            and p.get("type") == "native_wechat"
            and p.get("enable")
            for p in platforms
        ):
            return
        if resp is None or getattr(resp, "role", "assistant") != "assistant":
            return
        text = cron.cron_result_text(getattr(resp, "completion_text", "") or "")
        if not text:
            return
        try:
            event.set_extra(cron.CRON_ATTEMPT_EXTRA, True)
            if await self.context.send_message(session, MessageChain().message(text)):
                event.set_extra(cron.CRON_DELIVERED_EXTRA, True)
        except Exception as exc:  # e.g. proactive messages disabled
            logger.error("Could not deliver scheduled WeChat message: %s", str(exc))

    @event_filter.on_llm_request()
    async def add_wechat_style_hint(self, event, req):
        """Tell the model how WeChat renders replies (no Markdown, face codes)."""
        if event.get_platform_name() != "native_wechat":
            return
        if event.is_private_chat():
            hint = self.config.get(
                "private_reply_style_hint", DEFAULT_PRIVATE_STYLE_HINT
            )
        else:
            hint = self.config.get("reply_style_hint", DEFAULT_STYLE_HINT)
        if isinstance(hint, str) and hint.strip():
            req.system_prompt = f"{req.system_prompt or ''}\n\n{hint.strip()}".strip()

    async def configure_groups(self):
        manager = self.context.astrbot_config_mgr
        rules = self.config.setdefault("groups", [])
        indexed = {}
        for rule in rules:
            key = (rule.get("platform_id"), rule.get("group_id"))
            if key in indexed:
                raise ValueError(f"Duplicate WeChat group setting: {key}")
            indexed[key] = rule
        original_rules = copy.deepcopy(rules)
        for platform in manager.default_conf.get("platform", []):
            if platform.get("type") != "native_wechat" or not platform.get("enable"):
                continue
            await self.configure_private_chats(platform)
            for group in platform.get("allowed_groups", []):
                origin = f"{platform['id']}:GroupMessage:{group}"
                if await compat.explicitly_bound(manager, origin):
                    logger.warning(
                        "Skipping explicitly bound WeChat session: %s", origin
                    )
                    continue
                profile_id = manager.get_conf_info(origin)["id"]
                routes = manager.ucr.umop_to_conf_id
                if (
                    profile_id == "default"
                    or routes.get(origin) != profile_id
                    or any(k != origin and v == profile_id for k, v in routes.items())
                ):
                    profile = copy.deepcopy(dict(compat.base_profile(manager, origin)))
                    options = compat.native_config(profile)
                    if options is None or not isinstance(options.get("model"), dict):
                        logger.warning(
                            "Cannot clone non-native or incomplete WeChat profile: %s",
                            origin,
                        )
                        continue
                    profile["provider_settings"]["wake_prefix"] = ""
                    profile["provider_settings"]["streaming_response"] = False
                    model = options["model"]
                    model["provider_id"] = platform["chat_provider_id"]
                    model["fallback_provider_ids"] = []
                    if platform.get("context_messages"):
                        # Let the model tell group members apart in shared context.
                        profile["provider_settings"]["identifier"] = True
                    profile_id = await manager.create_conf(
                        profile, name=f"微信 · {group}"
                    )
                    Path(manager.confs[profile_id].config_path).chmod(0o600)
                    await manager.ucr.update_routing_data(
                        {
                            origin: profile_id,
                            **{k: v for k, v in routes.items() if k != origin},
                        }
                    )
                profile = manager.confs[profile_id]
                options = compat.native_config(profile)
                if options is None:
                    logger.warning("Skipping non-local WeChat profile: %s", origin)
                    continue
                self.apply_profile_defaults(origin, profile, platform)
                persona_config = options.get("persona", {})
                key = (platform["id"], group)
                rule = indexed.get(key)
                if rule is None:
                    selected = persona_config.get("persona_id", "default")
                    if "agent" in profile:
                        overrides = await compat.persona_overrides(origin)
                        selected = overrides.get(compat.PERSONA_PATH, selected)
                    rule = {
                        "__template_key": "group",
                        "platform_id": platform["id"],
                        "group_id": group,
                        "group_name": group,
                        "persona_id": selected,
                        "new_conversation_on_change": True,
                    }
                    rules.append(rule)
                    indexed[key] = rule
                name = await self.fetch_group_name(platform, group)
                if name:
                    rule["group_name"] = name
                name = rule.get("group_name") or group
                if manager.get_conf_info(origin).get("name") != f"微信 · {name}":
                    await manager.update_conf_info(profile_id, name=f"微信 · {name}")
                await self.apply_group_persona(origin, profile, rule)
        if rules != original_rules and hasattr(self.config, "save_config"):
            self.config.save_config()

    async def configure_private_chats(self, platform):
        """Route the platform's private chats to one isolated profile.

        The profile is created once from whatever applied to them before (a
        copy, so other channels keep their settings) and routed with
        "<platform>:FriendMessage:*". Its AstrBot ID whitelist is switched off
        on creation: inherited entries would silently drop every friend, and
        the adapter already enforces friend_whitelist/allowed_friends itself.
        Nothing happens when the friend whitelist is on and empty.
        """
        if platform.get("friend_whitelist") and not any(
            str(friend).strip() for friend in platform.get("allowed_friends") or []
        ):
            return None
        manager = self.context.astrbot_config_mgr
        pattern = f"{platform['id']}:FriendMessage:*"
        routes = manager.ucr.umop_to_conf_id
        profile_id = routes.get(pattern)
        if (
            not profile_id
            or profile_id == "default"
            or profile_id not in manager.confs
            or any(k != pattern and v == profile_id for k, v in routes.items())
        ):
            profile = copy.deepcopy(dict(compat.base_profile(manager, pattern)))
            options = compat.native_config(profile)
            if options is None or not isinstance(options.get("model"), dict):
                logger.warning(
                    "Cannot clone non-native or incomplete WeChat profile: %s", pattern
                )
                return None
            settings = profile["provider_settings"]
            settings["wake_prefix"] = ""
            settings["streaming_response"] = False
            # Friends share long-term memory with other channels; say who it is.
            settings["identifier"] = True
            model = options["model"]
            model["provider_id"] = platform["chat_provider_id"]
            model["fallback_provider_ids"] = []
            profile.setdefault("platform_settings", {})["enable_id_white_list"] = False
            profile_id = await manager.create_conf(profile, name="微信 · 私聊")
            Path(manager.confs[profile_id].config_path).chmod(0o600)
            await manager.ucr.update_routing_data(
                {
                    pattern: profile_id,
                    **{k: v for k, v in routes.items() if k != pattern},
                }
            )
            logger.info("Routed WeChat private chats (%s) to %s", pattern, profile_id)
        return profile_id

    async def fetch_group_name(self, platform, group):
        """Read a group label without changing membership or sending messages.

        Args:
            platform: Enabled local bridge platform configuration.
            group: An already allowed group ID.

        Returns:
            The bridge label, or None if unavailable.
        """
        if platform.get("server_url", "").rstrip("/") != bridge.LOCAL_BRIDGE:
            return None
        try:
            data = await bridge.account_get(
                platform, "/groups/" + quote(group, safe=""), timeout=3
            )
            if data.get("id") != group:
                return None
            name = data.get("displayName") or data.get("name")
            return name if isinstance(name, str) and name.strip() else None
        except (
            TimeoutError,
            OSError,
            aiohttp.ClientError,
            ValueError,
            bridge.BridgeHTTPError,
            KeyError,
        ):
            logger.warning("Could not refresh WeChat group label: %s", group)
            return None

    def apply_profile_defaults(self, origin, profile, platform):
        """Keep a group's isolated profile usable for this adapter.

        Adds the group session to the profile's ID whitelist when the whitelist
        is enabled (it is inherited from the default profile and would silently
        stop every event), and disables proactive replies when context messages
        are forwarded, because only explicit mentions may be answered.

        Returns:
            Whether the profile was changed and saved.
        """
        changed = False
        settings = profile.setdefault("platform_settings", {})
        if settings.get("enable_id_white_list"):
            whitelist = settings.setdefault("id_whitelist", [])
            if origin not in whitelist:
                whitelist.append(origin)
                changed = True
                logger.info("Added %s to its profile's ID whitelist", origin)
        if platform.get("context_messages"):
            active = (profile.get("provider_ltm_settings") or {}).get("active_reply")
            if isinstance(active, dict) and active.get("enable"):
                active["enable"] = False
                changed = True
                logger.info("Disabled proactive replies for %s", origin)
        if changed:
            profile.save_config()
        return changed

    def alert_sessions(self):
        sessions = self.config.get("alert_sessions") or []
        return [s.strip() for s in sessions if isinstance(s, str) and s.strip()]

    async def account_status(self, platform):
        """Return (online, detail) for a platform's bridge account."""
        if platform.get("server_url", "").rstrip("/") != bridge.LOCAL_BRIDGE:
            return False, "桥接地址无效"
        try:
            account = await bridge.account_get(platform, "", timeout=10)
        except bridge.BridgeHTTPError as exc:
            return False, f"桥接返回 HTTP {exc.status}"
        except (
            TimeoutError,
            OSError,
            aiohttp.ClientError,
            ValueError,
            KeyError,
        ) as exc:
            return False, f"桥接不可达（{type(exc).__name__}）"
        if not account.get("authenticated"):
            return False, "账号已退出登录"
        if account.get("connection") != "online":
            return False, f"连接状态 {account.get('connection')}"
        return True, "在线"

    async def check_accounts(self, platforms, state, now):
        """One offline-alert round; state maps platform ID to its tracking dict."""
        delay = max(30, int(self.config.get("alert_after_seconds", 120) or 120))
        for platform in platforms:
            entry = state.setdefault(platform["id"], {"since": None, "alerted": False})
            online, detail = await self.account_status(platform)
            entry.update(detail=detail, checked_at=time.time())
            if online:
                if entry["alerted"]:
                    await self.alert(f"✅ 微信机器人（{platform['id']}）已恢复在线。")
                entry.update(since=None, alerted=False)
                continue
            if entry["since"] is None:
                entry["since"] = now
            if not entry["alerted"] and now - entry["since"] >= delay:
                entry["alerted"] = True
                await self.alert(
                    f"⚠️ 微信机器人（{platform['id']}）离线：{detail}。"
                    "请确认小号仍在手机上登录，然后在服务器上重新登录桥接。"
                )

    async def watch_accounts(self, platforms):
        state = self.alert_state
        state.clear()
        while True:
            try:
                await self.check_accounts(platforms, state, time.monotonic())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the watcher alive
                logger.error("WeChat offline watcher failed: %s", str(exc))
            await asyncio.sleep(30)

    async def alert(self, text):
        logger.warning(text)
        for session in self.alert_sessions():
            try:
                await self.context.send_message(session, MessageChain().message(text))
            except Exception as exc:  # one broken session must not block others
                logger.error("Could not send WeChat alert to %s: %s", session, str(exc))

    async def apply_group_persona(self, origin, profile, rule):
        """Apply a selection under the same lock used by incoming model requests.

        Args:
            origin: Exact platform and group session identity.
            profile: The group's isolated AstrBot configuration.
            rule: Persona selection and conversation-switch preference.
        """
        selected = rule.get("persona_id")
        if not selected:
            return
        try:
            await self.context.persona_manager.get_persona(selected)
        except ValueError:
            logger.warning(
                "Unknown WeChat persona %r for %s; keeping current setting",
                selected,
                origin,
            )
            return
        async with session_lock_manager.acquire_lock(origin):
            conversations = self.context.conversation_manager
            cid = await conversations.get_curr_conversation_id(origin)
            options = compat.native_config(profile)
            if options is None:
                return
            persona = options.setdefault("persona", {})
            modern = "agent" in profile
            if modern:
                overrides = await compat.persona_overrides(origin)
                previous = overrides.get(
                    compat.PERSONA_PATH, persona.get("persona_id", "default")
                )
            else:
                conversation = (
                    await conversations.get_conversation(origin, cid) if cid else None
                )
                service = (
                    await sp.get_async("umo", origin, "session_service_config", {})
                    or {}
                )
                previous = (
                    service.get("persona_id")
                    or (conversation.persona_id if conversation else None)
                    or persona.get("persona_id", "default")
                )
            updated_conversation = False
            if previous != selected:
                if rule.get("new_conversation_on_change", True):
                    await conversations.new_conversation(
                        origin,
                        title=f"{rule.get('group_name') or origin} · {selected}",
                        persona_id=selected,
                    )
                elif cid:
                    updated_conversation = True
                    await conversations.update_conversation(
                        origin,
                        conversation_id=cid,
                        persona_id=selected,
                    )
            if persona.get("persona_id") != selected:
                persona["persona_id"] = selected
                profile.save_config()
            if modern:
                # update_conversation already writes this override in 4.30.
                if (
                    not updated_conversation
                    and compat.PERSONA_PATH in overrides
                    and previous != selected
                ):
                    await compat.set_persona_override(origin, selected)
            elif service.get("persona_id") and service["persona_id"] != selected:
                service["persona_id"] = selected
                await sp.put_async("umo", origin, "session_service_config", service)
            logger.info(
                "WeChat persona for %s (%s): %s",
                rule.get("group_name"),
                origin,
                selected,
            )
