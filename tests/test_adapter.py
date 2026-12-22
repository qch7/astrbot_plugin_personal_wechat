import asyncio
import copy
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, Image, Plain
from support import Profile

from main import NativeWeChatPlugin
from wechat.adapter import NativeWeChatAdapter
from wechat.event import NativeWeChatEvent


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "id": "wechat-test",
            "type": "native_wechat",
            "enable": True,
            "server_url": "http://127.0.0.1:6174",
            "account_id": "account-test",
            "allowed_groups": ["123@chatroom"],
            "state_file": str(Path(self.temp.name) / "state.json"),
            "token_file": str(Path(self.temp.name) / "token"),
            "chat_provider_id": "test-model",
        }
        Path(self.config["token_file"]).write_text("test")
        self.adapter = NativeWeChatAdapter(self.config, {}, asyncio.Queue())
        self.adapter.account.own_id = "wxid_bot"
        self.native = {
            "id": "message1",
            "accountId": "account-test",
            "threadId": "123@chatroom",
            "senderId": "wxid_person",
            "type": 1,
            "direction": "incoming",
            "body": "@bot hello",
            "mentions": {"state": "known", "self": True, "all": False},
            "createdAt": datetime.now(UTC).isoformat(),
        }

    def test_only_explicit_mentions_in_target_group(self):
        message = self.adapter.convert(self.native, "live")
        self.assertIsNotNone(message)
        event = NativeWeChatEvent(message, self.adapter)
        self.assertEqual(event.get_group_id(), "123@chatroom")
        self.assertEqual(event.get_self_id(), "wxid_bot")
        variants = [
            {"threadId": "other@chatroom"},
            {"threadId": "wxid_person"},
            {"accountId": "another-account"},
            {"direction": "outgoing"},
            {"senderId": "wxid_bot"},
            {"type": 43},
            {"mentions": {"state": "unknown", "self": True}},
            {"mentions": {"state": "known", "all": True, "self": False}},
            {"createdAt": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
            {"recall": {"state": "recalled"}},
            {"createdAt": "invalid"},
        ]
        for change in variants:
            with self.subTest(change=change):
                self.assertIsNone(self.adapter.convert(self.native | change, "live"))
        self.assertIsNone(self.adapter.convert(self.native, "history"))

    async def test_poll_deduplicates_and_checkpoints(self):
        event = {
            "cursor": "1",
            "kind": "message.committed",
            "data": {
                "threadId": "123@chatroom",
                "messageId": "message1",
                "origin": "live",
            },
        }
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"version": {"version": "1.5.1"}},
                {
                    "authenticated": True,
                    "ownUsername": "wxid_bot",
                    "connection": "online",
                },
                {"items": [event, event | {"cursor": "2"}]},
                self.native,
                {"state": "present", "member": {"displayName": "Person"}},
                self.native,
                asyncio.CancelledError(),
            ]
        )
        with self.assertRaises(asyncio.CancelledError):
            await self.adapter.run()
        self.assertEqual(self.adapter._event_queue.qsize(), 1)
        sender = self.adapter._event_queue.get_nowait().message_obj.sender
        self.assertEqual(
            (sender.user_id, sender.nickname), ("wxid_person", "Person(wxid_person)")
        )
        state = json.loads(Path(self.config["state_file"]).read_text())
        self.assertEqual(state["cursor"], "2")
        self.assertEqual(state["seen"], ["message1"])
        self.assertTrue(self.adapter.account.http.closed)

    async def test_recall_before_reply_blocks_send(self):
        source = self.adapter.convert(self.native, "live")
        self.adapter.account.request = AsyncMock(
            return_value=self.native | {"recall": {"state": "recalled"}}
        )
        with self.assertRaises(ValueError):
            await self.adapter.reply(source, "reply", "key")
        self.adapter.account.request.assert_awaited_once()

    async def test_submit_once_and_check_receipt(self):
        source = self.adapter.convert(self.native, "live")
        self.adapter.account.request = AsyncMock(
            side_effect=[
                self.native,
                {"id": "send1", "state": "queued"},
                {
                    "id": "send1",
                    "state": "server_accepted",
                    "accountId": "account-test",
                    "destination": "123@chatroom",
                },
            ]
        )
        await self.adapter.reply(source, "reply", "stable-key")
        posts = [
            x
            for x in self.adapter.account.request.await_args_list
            if x.args[0] == "POST"
        ]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].kwargs["headers"]["Idempotency-Key"], "stable-key")

    async def test_profile_does_not_change_global_settings(self):
        profile_path = Path(self.temp.name) / "profile.json"
        profile_path.write_text("{}")
        default = {
            "platform": [self.config],
            "provider_settings": {"wake_prefix": "咪咪", "streaming_response": True},
            "agent_runner": {"config": {"model": {"provider_id": "old-model"}}},
        }
        previous = copy.deepcopy(default)
        manager = SimpleNamespace(
            default_conf=default,
            get_conf_info=lambda origin: {"id": "default"},
            get_conf=lambda origin: default,
            update_conf_info=AsyncMock(),
            create_conf=AsyncMock(return_value="profile-id"),
            confs={"profile-id": Profile(copy.deepcopy(default), profile_path)},
            ucr=SimpleNamespace(
                umop_to_conf_id={"qq::": "qq-profile"}, update_routing_data=AsyncMock()
            ),
        )
        plugin = NativeWeChatPlugin(SimpleNamespace(astrbot_config_mgr=manager))
        plugin.profiles.fetch_group_name = AsyncMock(return_value="Test group")
        plugin.profiles.apply_group_persona = AsyncMock()
        await plugin.initialize()
        self.assertEqual(plugin.config["groups"][0]["group_name"], "Test group")
        self.assertEqual(default, previous)
        supplied = manager.create_conf.await_args.args[0]
        self.assertEqual(supplied["provider_settings"]["wake_prefix"], "")
        self.assertEqual(
            supplied["agent_runner"]["config"]["model"]["provider_id"], "test-model"
        )
        routes = manager.ucr.update_routing_data.await_args.args[0]
        self.assertEqual(routes["wechat-test:GroupMessage:123@chatroom"], "profile-id")
        self.assertEqual(routes["qq::"], "qq-profile")


class ContextMessageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "id": "wechat-test",
            "type": "native_wechat",
            "enable": True,
            "server_url": "http://127.0.0.1:6174",
            "account_id": "account-test",
            "allowed_groups": ["123@chatroom"],
            "state_file": str(Path(self.temp.name) / "state.json"),
            "token_file": str(Path(self.temp.name) / "token"),
            "chat_provider_id": "test-model",
            "context_messages": True,
        }
        Path(self.config["token_file"]).write_text("test")
        self.adapter = NativeWeChatAdapter(self.config, {}, asyncio.Queue())
        self.adapter.account.own_id = "wxid_bot"
        self.plain = {
            "id": "message2",
            "accountId": "account-test",
            "threadId": "123@chatroom",
            "senderId": "wxid_person",
            "type": 1,
            "direction": "incoming",
            "body": "我叫小明",
            "mentions": {"state": "known", "self": False, "all": False},
            "createdAt": datetime.now(UTC).isoformat(),
        }

    def test_unmentioned_text_is_context_without_at(self):
        message = self.adapter.convert(self.plain, "live", require_mention=False)
        self.assertIsNotNone(message)
        self.assertFalse(any(isinstance(c, At) for c in message.message))
        self.assertIsInstance(message.message[0], Plain)
        self.assertIsNone(self.adapter.convert(self.plain, "live"))
        mentioned = self.plain | {"mentions": {"state": "known", "self": True}}
        message = self.adapter.convert(mentioned, "live", require_mention=False)
        self.assertIsInstance(message.message[0], At)

    def test_context_keeps_other_admission_rules(self):
        variants = [
            {"threadId": "other@chatroom"},
            {"senderId": "wxid_bot"},
            {"direction": "outgoing"},
            {"type": 43},
            {"recall": {"state": "recalled"}},
            {"createdAt": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
            {"body": "/reset"},
            {"body": "  /new"},
        ]
        for change in variants:
            with self.subTest(change=change):
                self.assertIsNone(
                    self.adapter.convert(self.plain | change, "live", False)
                )
        command = self.plain | {
            "body": "/help",
            "mentions": {"state": "known", "self": True},
        }
        self.assertIsNotNone(self.adapter.convert(command, "live", False))

    async def test_context_messages_are_never_answered(self):
        message = self.adapter.convert(self.plain, "live", require_mention=False)
        event = NativeWeChatEvent(message, self.adapter)
        self.adapter.account.request = AsyncMock()
        await event.send(MessageChain([Plain("插话"), Image.fromFileSystem("x.png")]))
        self.adapter.account.request.assert_not_awaited()

    async def test_reply_requires_mention_even_for_context_source(self):
        source = self.adapter.convert(self.plain, "live", require_mention=False)
        self.adapter.account.request = AsyncMock(return_value=self.plain)
        with self.assertRaises(ValueError):
            await self.adapter.reply(source, "reply", "key")
        posts = [
            x
            for x in self.adapter.account.request.await_args_list
            if x.args[0] == "POST"
        ]
        self.assertEqual(posts, [])

    async def test_poll_uses_member_nickname(self):
        event = {
            "cursor": "1",
            "kind": "message.committed",
            "data": {
                "threadId": "123@chatroom",
                "messageId": "message2",
                "origin": "live",
            },
        }
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"version": {"version": "1.5.1"}},
                {
                    "authenticated": True,
                    "ownUsername": "wxid_bot",
                    "connection": "online",
                },
                {"items": [event]},
                self.plain,
                {
                    "state": "present",
                    "member": {"displayName": "小明", "roomDisplayName": None},
                },
                asyncio.CancelledError(),
            ]
        )
        with self.assertRaises(asyncio.CancelledError):
            await self.adapter.run()
        committed = self.adapter._event_queue.get_nowait()
        self.assertEqual(committed.message_obj.sender.user_id, "wxid_person")
        self.assertEqual(committed.message_obj.sender.nickname, "小明(wxid_person)")
        self.assertEqual(committed.message_obj.wechat_sender_name, "小明")

    async def test_member_name_cache_refresh_and_fallback(self):
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"state": "absent", "member": None},
                {"id": "refresh", "state": "queued"},
                {"state": "absent", "member": None},
            ]
        )
        self.assertEqual(
            await self.adapter.names.member_name("123@chatroom", "wxid_new"), "wxid_new"
        )
        calls = self.adapter.account.request.await_args_list
        self.assertEqual(calls[1].args[0], "POST")
        self.assertTrue(calls[1].args[1].endswith("/members/refresh"))
        # Cached fallback: no further bridge calls within its short TTL.
        self.assertEqual(
            await self.adapter.names.member_name("123@chatroom", "wxid_new"), "wxid_new"
        )
        self.assertEqual(len(self.adapter.account.request.await_args_list), 2)
        self.adapter.names.member_names.clear()
        await self.adapter.names.member_name("123@chatroom", "wxid_new")
        # No second refresh within the refresh interval.
        self.assertEqual(
            [x.args[0] for x in self.adapter.account.request.await_args_list],
            ["GET", "POST", "GET"],
        )
        self.adapter.account.request = AsyncMock(
            side_effect=RuntimeError("WeChat bridge HTTP 500")
        )
        self.adapter.names.member_names.clear()
        self.assertEqual(
            await self.adapter.names.member_name("123@chatroom", "wxid_x"), "wxid_x"
        )
        self.adapter.names.resolve_member_names = False
        self.assertEqual(
            await self.adapter.names.member_name("1@chatroom", "wxid_y"), "wxid_y"
        )


if __name__ == "__main__":
    unittest.main()
