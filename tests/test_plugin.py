import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from support import Profile

from main import NativeWeChatPlugin


class ProfileAndAlertTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.origin = "wechat:GroupMessage:1@chatroom"
        self.platform = {"id": "wechat", "context_messages": True}
        self.plugin = NativeWeChatPlugin(
            SimpleNamespace(send_message=AsyncMock()),
            {"alert_sessions": ["qq:FriendMessage:1", " "], "alert_after_seconds": 60},
        )

    def test_profile_defaults_whitelist_and_proactive_reply(self):
        profile = Profile(
            {
                "platform_settings": {
                    "enable_id_white_list": True,
                    "id_whitelist": ["qq:FriendMessage:1"],
                },
                "provider_ltm_settings": {"active_reply": {"enable": True}},
            }
        )
        self.assertTrue(
            self.plugin.profiles.apply_profile_defaults(
                self.origin, profile, self.platform
            )
        )
        self.assertEqual(
            profile["platform_settings"]["id_whitelist"],
            ["qq:FriendMessage:1", self.origin],
        )
        self.assertFalse(profile["provider_ltm_settings"]["active_reply"]["enable"])
        profile.save_config.assert_called_once()
        self.assertFalse(
            self.plugin.profiles.apply_profile_defaults(
                self.origin, profile, self.platform
            )
        )
        profile.save_config.assert_called_once()

    def test_profile_defaults_leave_disabled_whitelist_and_mention_only_mode(self):
        profile = Profile(
            {
                "platform_settings": {"enable_id_white_list": False},
                "provider_ltm_settings": {"active_reply": {"enable": True}},
            }
        )
        self.assertFalse(
            self.plugin.profiles.apply_profile_defaults(
                self.origin, profile, {"id": "wechat", "context_messages": False}
            )
        )
        self.assertNotIn("id_whitelist", profile["platform_settings"])
        self.assertTrue(profile["provider_ltm_settings"]["active_reply"]["enable"])

    async def test_offline_alert_after_delay_then_recovery(self):
        statuses = iter(
            [(False, "账号已退出登录")] * 3 + [(True, "在线"), (True, "在线")]
        )
        self.plugin.monitor.account_status = AsyncMock(
            side_effect=lambda _: next(statuses)
        )
        send = self.plugin.context.send_message
        await self.plugin.monitor.check_accounts([self.platform], 0)
        await self.plugin.monitor.check_accounts([self.platform], 30)
        send.assert_not_awaited()
        await self.plugin.monitor.check_accounts([self.platform], 61)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], "qq:FriendMessage:1")
        self.assertIn("离线", send.await_args.args[1].chain[0].text)
        await self.plugin.monitor.check_accounts([self.platform], 90)
        self.assertEqual(send.await_count, 2)
        self.assertIn("恢复", send.await_args.args[1].chain[0].text)
        await self.plugin.monitor.check_accounts([self.platform], 120)
        self.assertEqual(send.await_count, 2)

    async def test_brief_disconnect_does_not_alert(self):
        statuses = iter([(False, "连接状态 connecting"), (True, "在线")])
        self.plugin.monitor.account_status = AsyncMock(
            side_effect=lambda _: next(statuses)
        )
        await self.plugin.monitor.check_accounts([self.platform], 0)
        await self.plugin.monitor.check_accounts([self.platform], 30)
        self.plugin.context.send_message.assert_not_awaited()

    async def test_failed_alert_session_does_not_block_others(self):
        self.plugin.config["alert_sessions"] = ["bad", "qq:FriendMessage:1"]
        send = self.plugin.context.send_message
        send.side_effect = [ValueError("bad session"), True]
        await self.plugin.monitor.alert("test")
        self.assertEqual(send.await_count, 2)

    async def test_account_status_rejects_nonlocal_bridge(self):
        online, detail = await self.plugin.monitor.account_status(
            {"server_url": "https://example.com"}
        )
        self.assertFalse(online)


class PersonaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = Profile(
            {"agent_runner": {"config": {"persona": {"persona_id": "old"}}}}
        )
        self.conversation = SimpleNamespace(persona_id=None)
        self.cm = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="old-conversation"),
            get_conversation=AsyncMock(return_value=self.conversation),
            new_conversation=AsyncMock(),
            update_conversation=AsyncMock(),
        )
        self.pm = SimpleNamespace(get_persona=AsyncMock(return_value=object()))
        self.plugin = NativeWeChatPlugin(
            SimpleNamespace(
                conversation_manager=self.cm,
                persona_manager=self.pm,
            )
        )
        self.get = AsyncMock(return_value={})
        self.put = AsyncMock()
        self.patches = [
            patch("wechat.profiles.sp.get_async", self.get),
            patch("wechat.profiles.sp.put_async", self.put),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.rule = {
            "persona_id": "new",
            "group_name": "Test group",
            "new_conversation_on_change": True,
        }

    async def test_switch_preserves_history_and_only_changes_target(self):
        await self.plugin.profiles.apply_group_persona(
            "wechat:GroupMessage:1@chatroom", self.profile, self.rule
        )
        self.cm.new_conversation.assert_awaited_once_with(
            "wechat:GroupMessage:1@chatroom",
            title="Test group · new",
            persona_id="new",
        )
        self.cm.update_conversation.assert_not_awaited()
        self.profile.save_config.assert_called_once()
        self.assertEqual(
            self.profile["agent_runner"]["config"]["persona"]["persona_id"], "new"
        )

    async def test_repeated_save_does_not_start_another_conversation(self):
        self.conversation.persona_id = "new"
        await self.plugin.profiles.apply_group_persona("group", self.profile, self.rule)
        await self.plugin.profiles.apply_group_persona("group", self.profile, self.rule)
        self.cm.new_conversation.assert_not_awaited()

    async def test_keep_history_updates_existing_conversation(self):
        self.rule["new_conversation_on_change"] = False
        await self.plugin.profiles.apply_group_persona("group", self.profile, self.rule)
        self.cm.new_conversation.assert_not_awaited()
        self.cm.update_conversation.assert_awaited_once_with(
            "group", conversation_id="old-conversation", persona_id="new"
        )

    async def test_invalid_persona_keeps_existing_settings(self):
        self.pm.get_persona.side_effect = ValueError("not found")
        await self.plugin.profiles.apply_group_persona("group", self.profile, self.rule)
        self.profile.save_config.assert_not_called()
        self.cm.new_conversation.assert_not_awaited()
        self.get.assert_not_awaited()

    async def test_session_override_is_changed_without_losing_other_options(self):
        self.get.return_value = {"persona_id": "override", "provider_id": "model"}
        await self.plugin.profiles.apply_group_persona("group", self.profile, self.rule)
        self.put.assert_awaited_once_with(
            "umo",
            "group",
            "session_service_config",
            {"persona_id": "new", "provider_id": "model"},
        )

    async def test_different_groups_use_different_personas(self):
        other = copy.deepcopy(self.profile)
        await self.plugin.profiles.apply_group_persona(
            "group-a", self.profile, self.rule
        )
        await self.plugin.profiles.apply_group_persona(
            "group-b", other, self.rule | {"persona_id": "another"}
        )
        self.assertEqual(
            self.profile["agent_runner"]["config"]["persona"]["persona_id"], "new"
        )
        self.assertEqual(
            other["agent_runner"]["config"]["persona"]["persona_id"], "another"
        )

    async def test_duplicate_group_rows_are_rejected_before_changes(self):
        rule = {"platform_id": "wechat", "group_id": "1@chatroom"}
        plugin = NativeWeChatPlugin(
            SimpleNamespace(astrbot_config_mgr=object()), {"groups": [rule, rule]}
        )
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            await plugin.initialize()

    async def test_group_name_refresh_and_outside_whitelist_ignored(self):
        profile = Profile(
            {
                "agent_runner": {
                    "runner_type": "local",
                    "config": {"persona": {"persona_id": "old"}},
                }
            }
        )
        origin = "wechat:GroupMessage:1@chatroom"
        manager = SimpleNamespace(
            default_conf={
                "platform": [
                    {
                        "id": "wechat",
                        "type": "native_wechat",
                        "enable": True,
                        "allowed_groups": ["1@chatroom"],
                        "friend_whitelist": True,
                    }
                ]
            },
            get_conf_info=lambda origin: {"id": "profile", "name": "old title"},
            ucr=SimpleNamespace(umop_to_conf_id={origin: "profile"}),
            confs={"profile": profile},
            update_conf_info=AsyncMock(),
        )
        config = Profile(
            {
                "groups": [
                    dict(self.rule, platform_id="wechat", group_id="1@chatroom"),
                    dict(self.rule, platform_id="wechat", group_id="outside@chatroom"),
                ]
            }
        )
        plugin = NativeWeChatPlugin(SimpleNamespace(astrbot_config_mgr=manager), config)
        plugin.profiles.fetch_group_name = AsyncMock(return_value="Renamed group")
        plugin.profiles.apply_group_persona = AsyncMock()
        await plugin.initialize()
        self.assertEqual(config["groups"][0]["group_name"], "Renamed group")
        plugin.profiles.apply_group_persona.assert_awaited_once()
        self.assertEqual(plugin.profiles.apply_group_persona.await_args.args[0], origin)
        config.save_config.assert_called_once()
        plugin.profiles.fetch_group_name.return_value = None
        await plugin.initialize()
        self.assertEqual(config["groups"][0]["group_name"], "Renamed group")

    async def test_shared_profile_is_cloned_with_exact_route_first(self):
        with tempfile.TemporaryDirectory() as temp:
            old = Profile(
                {
                    "provider_settings": {"wake_prefix": "old"},
                    "agent_runner": {
                        "config": {
                            "model": {"provider_id": "model"},
                            "persona": {"persona_id": "old"},
                        }
                    },
                }
            )
            before = copy.deepcopy(dict(old))
            path = Path(temp) / "isolated.json"
            path.write_text("{}")
            isolated = Profile(copy.deepcopy(dict(old)), path)
            origin = "wechat:GroupMessage:1@chatroom"
            routes = {"wechat::": "shared", origin: "shared", "qq::": "shared"}
            manager = SimpleNamespace(
                default_conf={
                    "platform": [
                        {
                            "id": "wechat",
                            "type": "native_wechat",
                            "enable": True,
                            "allowed_groups": ["1@chatroom"],
                            "chat_provider_id": "model",
                            "friend_whitelist": True,
                        }
                    ]
                },
                get_conf_info=lambda _: {"id": "shared", "name": "Shared"},
                get_conf=lambda _: old,
                confs={"shared": old, "isolated": isolated},
                create_conf=AsyncMock(return_value="isolated"),
                update_conf_info=AsyncMock(),
                ucr=SimpleNamespace(
                    umop_to_conf_id=routes, update_routing_data=AsyncMock()
                ),
            )
            plugin = NativeWeChatPlugin(SimpleNamespace(astrbot_config_mgr=manager))
            plugin.profiles.fetch_group_name = AsyncMock(return_value=None)
            plugin.profiles.apply_group_persona = AsyncMock()
            await plugin.initialize()
            updated = manager.ucr.update_routing_data.await_args.args[0]
            self.assertEqual(next(iter(updated)), origin)
            self.assertEqual(updated[origin], "isolated")
            self.assertEqual(updated["qq::"], "shared")
            self.assertEqual(updated["wechat::"], "shared")
            self.assertEqual(dict(old), before)

    async def test_group_name_fetch_rejects_nonlocal_host_before_reading_token(self):
        result = await self.plugin.profiles.fetch_group_name(
            {"server_url": "https://example.com"}, "1@chatroom"
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
