# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Isolated AstrBot profiles, routes and personas for WeChat chats."""

import copy
from pathlib import Path
from urllib.parse import quote

import aiohttp
from astrbot.api import logger, sp
from astrbot.core.utils.session_lock import session_lock_manager

from . import astrbot_compat as compat
from . import bridge_client as bridge


class ProfileManager:
    """Routes WeChat chats to isolated AstrBot profiles and applies personas."""

    def __init__(self, context, config):
        self.context = context
        self.config = config

    async def configure(self):
        """Set up every enabled platform's groups and private chats."""
        manager = self.context.astrbot_config_mgr
        rules = self.config.setdefault("groups", [])
        indexed = {}
        for rule in rules:
            key = (rule.get("platform_id"), rule.get("group_id"))
            if key in indexed:
                raise ValueError(f"Duplicate WeChat group setting: {key}")
            indexed[key] = rule
        original_rules = copy.deepcopy(rules)
        for platform in compat.enabled_platforms(manager.default_conf):
            await self.configure_private_chats(platform)
            for group in platform.get("allowed_groups", []):
                await self.configure_group(platform, group, rules, indexed)
        if rules != original_rules and hasattr(self.config, "save_config"):
            self.config.save_config()

    async def configure_group(self, platform, group, rules, indexed):
        """Give one group its own profile, a rule in the settings and its persona."""
        manager = self.context.astrbot_config_mgr
        origin = f"{platform['id']}:GroupMessage:{group}"
        if await compat.explicitly_bound(manager, origin):
            logger.warning("Skipping explicitly bound WeChat session: %s", origin)
            return
        profile_id = manager.get_conf_info(origin)["id"]
        routes = manager.ucr.umop_to_conf_id
        if (
            profile_id == "default"
            or routes.get(origin) != profile_id
            or any(k != origin and v == profile_id for k, v in routes.items())
        ):
            profile = self.clone_profile(origin, platform)
            if profile is None:
                return
            if platform.get("context_messages"):
                # Let the model tell group members apart in shared context.
                profile["provider_settings"]["identifier"] = True
            profile_id = await self.route_profile(origin, profile, f"微信 · {group}")
        profile = manager.confs[profile_id]
        options = compat.native_config(profile)
        if options is None:
            logger.warning("Skipping non-local WeChat profile: %s", origin)
            return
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
            profile = self.clone_profile(pattern, platform)
            if profile is None:
                return None
            # Friends share long-term memory with other channels; say who it is.
            profile["provider_settings"]["identifier"] = True
            profile.setdefault("platform_settings", {})["enable_id_white_list"] = False
            profile_id = await self.route_profile(pattern, profile, "微信 · 私聊")
            logger.info("Routed WeChat private chats (%s) to %s", pattern, profile_id)
        return profile_id

    def clone_profile(self, origin, platform):
        """Copy the profile now serving `origin`, using the platform's model.

        Returns None when that profile does not run AstrBot's native agent.
        """
        manager = self.context.astrbot_config_mgr
        profile = copy.deepcopy(dict(compat.base_profile(manager, origin)))
        options = compat.native_config(profile)
        if options is None or not isinstance(options.get("model"), dict):
            logger.warning(
                "Cannot clone non-native or incomplete WeChat profile: %s", origin
            )
            return None
        profile["provider_settings"]["wake_prefix"] = ""
        profile["provider_settings"]["streaming_response"] = False
        options["model"]["provider_id"] = platform["chat_provider_id"]
        options["model"]["fallback_provider_ids"] = []
        return profile

    async def route_profile(self, origin, profile, name):
        """Save a cloned profile and route `origin` to it ahead of other routes."""
        manager = self.context.astrbot_config_mgr
        routes = manager.ucr.umop_to_conf_id
        profile_id = await manager.create_conf(profile, name=name)
        Path(manager.confs[profile_id].config_path).chmod(0o600)
        await manager.ucr.update_routing_data(
            {
                origin: profile_id,
                **{k: v for k, v in routes.items() if k != origin},
            }
        )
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
