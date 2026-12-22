import asyncio
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import astrbot
from astrbot.api.message_components import File
from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.platform.astr_message_event import event_context
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.umop_config_router import UmopConfigRouter
from support import use_data_root

from main import NativeWeChatPlugin
from wechat import astrbot_compat as compat
from wechat import bridge_client as bridge
from wechat import runtime as runtime_state
from wechat.adapter import NativeWeChatAdapter

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "wechat:GroupMessage:123@chatroom"


class UpgradeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        use_data_root(self, self.temp.name)
        self.root = Path(self.temp.name)
        self.platform = {
            "id": "wechat",
            "account_id": "offline",
            "allowed_groups": ["123@chatroom"],
            "type": "native_wechat",
            "enable": True,
            "server_url": bridge.LOCAL_BRIDGE,
            "chat_provider_id": "demo",
            "proactive_messages": True,
            "mention_sender": True,
        }
        self.adapter = NativeWeChatAdapter(self.platform, {}, asyncio.Queue())
        self.adapter.account.modern = True
        self.adapter.account.own_id = "bot"
        self.adapter.account.request = AsyncMock()
        self.context = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(
                default_conf={"platform": [self.platform]}
            ),
            send_message=AsyncMock(),
            register_web_api=Mock(),
        )
        self.plugin = NativeWeChatPlugin(self.context, {})
        self.addCleanup(runtime_state.RUNTIME.clear)

    def test_install_and_reject_duplicate_or_external_runtime(self):
        for name, runtime in [
            ("old", {"agent_runner": {"runner_type": "local", "config": {}}}),
            ("new", {"agent": {"runtime": "astrbot", "config": {}}}),
            (
                "external",
                {
                    "agent": {"runtime": "dify", "config": {}},
                    "agent_runner": {"runner_type": "local", "config": {}},
                },
            ),
        ]:
            with self.subTest(name=name):
                target = self.root / name
                (target / "data").mkdir(parents=True)
                (target / "private").mkdir()
                (target / "private/api-token").touch()
                config = target / "data/cmd_config.json"
                config.write_text(
                    json.dumps(
                        {**runtime, "provider": [{"id": "demo", "enable": True}]}
                    )
                )
                before = config.read_bytes()
                command = [
                    sys.executable,
                    ROOT / "scripts/install_plugin.py",
                    "--astrbot-root",
                    target,
                    "--runtime-dir",
                    target,
                    "--account-id",
                    "offline",
                    "--group-id",
                    "123@chatroom",
                    "--provider-id",
                    "demo",
                ]
                result = subprocess.run(command, capture_output=True)
                installed = target / "data/plugins/astrbot_plugin_personal_wechat"
                if name == "external":
                    self.assertEqual(result.returncode, 2)
                    self.assertFalse(installed.exists())
                    self.assertEqual(before, config.read_bytes())
                    continue
                self.assertEqual(result.returncode, 0)
                for module in (
                    "main.py",
                    "wechat/__init__.py",
                    "wechat/adapter.py",
                    "wechat/panel.py",
                    "views/panel/app.js",
                ):
                    self.assertTrue((installed / module).is_file())
                self.assertEqual(
                    next(
                        (target / "private/backups").glob("*/cmd_config.json")
                    ).read_bytes(),
                    before,
                )
                if name == "new":
                    # A clean interpreter exercises relative imports and registration.
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            "from data.plugins.astrbot_plugin_personal_wechat import main; "
                            "from astrbot.core.platform.register import platform_cls_map; "
                            "assert platform_cls_map['native_wechat'] is main.NativeWeChatAdapter; "
                            "assert main.WeChatPanel.__module__.startswith('data.plugins.'); "
                            # AstrBot binds hooks only when the main module defines them.
                            "from astrbot.core.star.star_handler import star_handlers_registry as r; "
                            "assert len(r.get_handlers_by_module_name(main.__name__)) == 3 == len(list(r)); "
                            # The logo resolves next to the installed adapter module.
                            "import inspect, pathlib; "
                            "from astrbot.core.platform.register import platform_registry; "
                            "logo = next(p for p in platform_registry if p.name == 'native_wechat').logo_path; "
                            "adapter = pathlib.Path(inspect.getfile(main.NativeWeChatAdapter)); "
                            "assert (adapter.parent / logo).is_file()",
                        ],
                        env={
                            **os.environ,
                            "ASTRBOT_ROOT": str(self.root / "package-check"),
                            "PYTHONPATH": os.pathsep.join(
                                [
                                    str(target),
                                    str(Path(astrbot.__file__).resolve().parent.parent),
                                ]
                            ),
                        },
                        cwd=target,
                        capture_output=True,
                        timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr[-500:])
                after = config.read_bytes()
                self.assertEqual(
                    subprocess.run(command, capture_output=True).returncode, 2
                )
                self.assertEqual(after, config.read_bytes())

    async def test_real_manager_reload_does_not_clone_overrides(self):
        defaults = copy.deepcopy(DEFAULT_CONFIG)
        defaults["platform"] = [self.platform]
        profile = AstrBotConfig(str(self.root / "config.json"), default_config=defaults)
        store = {}

        async def put(k, value):
            store[k] = value

        prefs = SimpleNamespace(
            global_get=AsyncMock(side_effect=store.get),
            global_put=put,
            replace_scope_key=AsyncMock(),
            session_get=AsyncMock(return_value={}),
            get=Mock(return_value={}),
        )
        manager = AstrBotConfigManager(profile, UmopConfigRouter(prefs), prefs)
        await manager.initialize()
        self.context.astrbot_config_mgr = manager
        self.context.persona_manager = SimpleNamespace(get_persona=AsyncMock())
        self.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value=None)
        )
        self.plugin.profiles.fetch_group_name = AsyncMock(return_value="Group")
        with (
            patch(
                "astrbot.core.astrbot_config_mgr.get_astrbot_config_path",
                return_value=str(self.root),
            ),
            patch("wechat.profiles.sp.get_async", AsyncMock(return_value={})),
            patch(
                "wechat.astrbot_compat.persona_overrides", AsyncMock(return_value={})
            ),
        ):
            await self.plugin.initialize()
            routes = dict(manager.ucr.umop_to_conf_id)
            self.assertEqual(set(routes), {ORIGIN, "wechat:FriendMessage:*"})
            self.assertEqual(len(set(routes.values())), 2)
            for pid in routes.values():
                self.assertEqual(
                    compat.native_config(manager.confs[pid])["model"]["provider_id"],
                    "demo",
                )
            await manager.initialize()
            await self.plugin.initialize()
            self.assertEqual(routes, manager.ucr.umop_to_conf_id)
            self.assertEqual(len(manager.confs), 3)
            self.assertNotEqual(
                compat.native_config(profile)["model"]["provider_id"], "demo"
            )
            if "agent" in defaults:
                prefs.session_get.return_value = {"profile_id": "manual"}
                self.plugin.profiles.apply_group_persona = AsyncMock()
                await self.plugin.initialize()
                self.plugin.profiles.apply_group_persona.assert_not_awaited()
                self.assertEqual(len(manager.confs), 3)
            await self.plugin.terminate()

    async def test_modern_persona_patches_only_active_override(self):
        config = {
            "agent": {
                "runtime": "astrbot",
                "config": {"persona": {"persona_id": "old"}},
            }
        }
        native = AstrBotConfig(str(self.root / "profile.json"), default_config=config)
        self.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid"),
            new_conversation=AsyncMock(),
            update_conversation=AsyncMock(),
        )
        self.context.persona_manager = SimpleNamespace(get_persona=AsyncMock())
        overrides = {compat.PERSONA_PATH: "override", "kb_names": ["local"]}

        async def update(umo, value):
            self.assertEqual(umo, ORIGIN)
            overrides[compat.PERSONA_PATH] = value

        with (
            patch(
                "wechat.astrbot_compat.persona_overrides",
                AsyncMock(return_value=overrides),
            ),
            patch(
                "wechat.astrbot_compat.set_persona_override",
                AsyncMock(side_effect=update),
            ) as setter,
            patch("wechat.profiles.sp.put_async", AsyncMock()) as legacy,
        ):
            for _ in range(2):
                await self.plugin.profiles.apply_group_persona(
                    ORIGIN, native, {"persona_id": "new"}
                )
            self.context.conversation_manager.new_conversation.assert_awaited_once()
            setter.assert_awaited_once_with(ORIGIN, "new")
            legacy.assert_not_awaited()
            self.assertEqual(
                overrides, {compat.PERSONA_PATH: "new", "kb_names": ["local"]}
            )

    async def test_wakeup_uses_only_the_final_answer_once(self):
        if "agent" in DEFAULT_CONFIG:
            from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent

            event = AgentWakeupEvent(
                context=self.context,
                session=MessageSession.from_str(ORIGIN),
                platform_meta=self.adapter.meta(),
                prompt="test",
                source="cron",
                source_id="job",
            )
        else:
            from astrbot.api.platform import AstrBotMessage, MessageMember
            from astrbot.core.platform.astr_message_event import AstrMessageEvent

            msg = AstrBotMessage()
            msg.type = MessageSession.from_str(ORIGIN).message_type
            msg.message = []
            msg.sender = MessageMember("test", "Test")
            msg.self_id = "bot"
            msg.message_id = "job"
            event = AstrMessageEvent("test", msg, self.adapter.meta(), "123@chatroom")
            event.source = "cron"
            event.source_id = "job"
            event.event_kind = "agent_wakeup"
            event.context_obj = self.context
        self.context.cron_manager = SimpleNamespace(
            db=SimpleNamespace(
                get_cron_job=AsyncMock(
                    return_value=SimpleNamespace(
                        payload={"session": ORIGIN, "sender_id": "member"}
                    )
                )
            )
        )
        self.adapter.sender.send_text = AsyncMock()
        self.adapter.names.member_name = AsyncMock(return_value="Member")

        async def send(session, chain):
            await self.adapter.send_by_session(MessageSession.from_str(session), chain)
            return True

        self.context.send_message.side_effect = send
        done = SimpleNamespace(run_end_reason="completed")
        text = SimpleNamespace(role="assistant", completion_text="Reminder")
        with event_context(event):
            await self.plugin.deliver_cron_result(event, text)
            await self.plugin.deliver_wakeup_result(
                event, SimpleNamespace(run_end_reason="error"), text
            )
            await self.plugin.deliver_wakeup_result(
                event, done, SimpleNamespace(completion_text="Task complete.")
            )
            event.source = "background_task"
            await self.plugin.deliver_wakeup_result(event, done, text)
            self.context.send_message.assert_not_awaited()
            event.source = "cron"
            await self.plugin.deliver_wakeup_result(event, done, text)
            await self.plugin.deliver_wakeup_result(event, done, text)
            self.context.send_message.assert_awaited_once()
            self.assertEqual(
                self.adapter.sender.send_text.await_args.args[3]["userId"], "member"
            )

    async def test_expired_cursor_resumes_before_busy_window(self):
        now = datetime.now(UTC)
        events = [
            {
                "cursor": str(i),
                "createdAt": (now + timedelta(seconds=i - 201)).isoformat(),
            }
            for i in range(100, 301)
        ]

        async def request(method, path):
            query = parse_qs(urlsplit(path).query)
            if "newest" in query:
                self.assertNotIn("after", query)
                return {"items": events[-100:]}
            after = int(query["after"][0])
            if after < 99:
                raise bridge.BridgeHTTPError(410, "event_cursor_expired")
            return {
                "items": [e for e in events if int(e["cursor"]) > after][
                    : int(query["limit"][0])
                ]
            }

        self.adapter.started = now - timedelta(seconds=50)
        self.adapter.cursor = "1"
        self.adapter.account.request.side_effect = request
        page = await self.adapter.event_page()
        self.assertEqual(page["items"][0]["cursor"], "151")
        self.assertLess(self.adapter.account.request.await_count, 15)
        self.assertEqual(self.adapter.cursor, "1")

    async def test_empty_page_and_auth_failure(self):
        self.adapter.account.request.return_value = {"items": [], "nextCursor": "123"}
        await self.adapter.event_page()
        self.assertEqual(self.adapter.cursor, "123")
        self.adapter.account.request.side_effect = bridge.BridgeHTTPError(
            403, "forbidden"
        )
        with self.assertRaises(bridge.BridgeHTTPError):
            await self.adapter.event_page()
        self.assertEqual(self.adapter.cursor, "123")
        self.assertEqual(self.adapter.account.request.await_count, 2)
        with self.assertRaises(ValueError):
            self.adapter.checkpoint("invalid")

    async def test_friend_relation_and_classification(self):
        thread = {
            "kind": "direct",
            "id": "user",
            "peerId": "user",
            "accountId": "offline",
        }
        friend = {"username": "user", "relation": "friend", "blocked": False}
        for changes, expected in [
            ({}, True),
            ({"blocked": True}, False),
            ({"relation": "unknown"}, False),
            ({"relation": "non_contact"}, False),
            ({"classification": {"category": "business"}}, False),
            ({"username": "other"}, False),
        ]:
            self.adapter.policy.thread_kinds.clear()
            self.adapter.account.request.side_effect = [thread, friend | changes]
            self.assertEqual(await self.adapter.policy.thread_allowed("user"), expected)
        self.adapter.policy.thread_kinds.clear()
        self.adapter.account.request.side_effect = [
            thread | {"classification": {"category": "openim"}}
        ]
        self.assertFalse(await self.adapter.policy.thread_allowed("user"))

    async def test_reconcile_timeout_by_key_without_resending(self):
        self.adapter.account.request.side_effect = [
            TimeoutError(),
            {
                "state": "accepted",
                "accountId": "offline",
                "destination": "123@chatroom",
            },
        ]
        await self.adapter.sender.send_text("123@chatroom", "test", "one")
        self.assertEqual(
            [c.args[0] for c in self.adapter.account.request.await_args_list],
            ["POST", "GET"],
        )
        self.assertEqual(
            self.adapter.account.request.await_args.args[1],
            "/sends/by-idempotency-key?key=one",
        )

    async def test_media_unsupported_is_terminal(self):
        file = self.root / "note.txt"
        file.write_text("test")
        job = {
            "id": "job",
            "state": "queued",
            "accountId": "offline",
            "threadId": "123@chatroom",
        }
        self.adapter.account.request.side_effect = [
            {"id": "source"},
            job,
            job | {"state": "unsupported"},
        ]
        with (
            patch("wechat.adapter.asyncio.sleep", AsyncMock()),
            self.assertRaisesRegex(RuntimeError, "unsupported"),
        ):
            await self.adapter.sender.send_file(
                "123@chatroom", File(name="note.txt", file=str(file)), "once"
            )
        self.assertEqual(
            self.adapter.account.request.await_args.args[1], "/media-jobs/job"
        )

    async def test_panel_uses_new_routes_and_filters_event_fields(self):
        view = self.plugin.panel
        view.modern_platforms["wechat"] = True
        self.assertEqual(
            view.operation_path(self.platform, "op"), "/account-operations/op"
        )
        view.platform = Mock(return_value=self.platform)
        view.query = Mock(return_value="1")
        view.bridge = AsyncMock(
            return_value={"items": [{"kind": "unknown", "data": {"extra": "private"}}]}
        )
        result = await view.events()
        self.assertEqual(
            view.bridge.await_args.args[2], "/events?newest=true&limit=200"
        )
        self.assertNotIn("private", str(result))
        view.body = AsyncMock(return_value={"action": "connect"})
        view.bridge.return_value = {
            "id": "op",
            "state": "queued",
            "result": {"sensitive": "hidden"},
        }
        response = await view.connection()
        self.assertEqual(response["operation"]["id"], "op")
        self.assertNotIn("hidden", str(response))

    async def test_incomplete_tool_delivery_is_not_repeated(self):
        from astrbot.core.platform.astr_message_event import current_message_event

        event = SimpleNamespace(
            get_platform_name=lambda: "native_wechat",
            event_kind="agent_wakeup",
            source="cron",
            unified_msg_origin=ORIGIN,
        )
        extras = {}
        event.get_extra = extras.get
        event.set_extra = extras.__setitem__
        self.adapter.sender.send_text = AsyncMock(side_effect=TimeoutError())
        token = current_message_event.set(event)
        try:
            from astrbot.api.event import MessageChain

            with self.assertRaises(TimeoutError):
                await self.adapter.send_by_session(
                    MessageSession.from_str(ORIGIN), MessageChain().message("test")
                )
            await self.plugin.deliver_wakeup_result(
                event,
                SimpleNamespace(run_end_reason="completed"),
                SimpleNamespace(completion_text="test"),
            )
        finally:
            current_message_event.reset(token)
        self.context.send_message.assert_not_awaited()
        self.assertIsNone(self.adapter.sender.send_text.await_args.args[3])

    async def test_modern_image_transfer_when_automatic_download_is_off(self):
        asset = {
            "kind": "image",
            "variant": "standard",
            "state": "pending",
            "id": "asset",
            "accountId": "offline",
            "messageId": "msg",
        }
        self.adapter.account.request.side_effect = [
            {"items": [asset]},
            {"id": "job"},
            {"items": [asset | {"state": "available"}]},
        ]
        self.adapter.media.save_asset = AsyncMock(return_value="image")
        with patch("wechat.adapter.asyncio.sleep", AsyncMock()):
            self.assertEqual(
                await self.adapter.media.download_media("msg", "image"), "image"
            )
        self.assertEqual(
            self.adapter.account.request.await_args_list[1].args,
            ("POST", "/messages/msg/media-transfers"),
        )

    async def test_modern_poll_invalidates_friend_on_contact_change(self):
        self.platform["token_file"] = str(self.root / "token")
        Path(self.platform["token_file"]).write_text("test")
        self.adapter.policy.thread_kinds["user"] = ("direct", float("inf"))
        self.adapter.account.request.side_effect = [
            {"version": {"apiVersion": 1, "version": "4.13.0"}},
            {"id": "offline", "authenticated": True, "ownUsername": "bot"},
            {
                "items": [
                    {
                        "kind": "contact.updated",
                        "data": {"contactId": "user"},
                        "cursor": "10",
                    },
                    {
                        "kind": "message.committed",
                        "data": {
                            "origin": "live",
                            "messageId": "m",
                            "direction": "incoming",
                            "threadId": "user",
                        },
                        "cursor": "11",
                    },
                ]
            },
            {"kind": "direct", "id": "user", "peerId": "user", "accountId": "offline"},
            {"username": "user", "relation": "non_contact"},
            asyncio.CancelledError(),
        ]
        with (
            patch("wechat.adapter.asyncio.sleep", AsyncMock()),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.adapter.run()
        self.assertFalse(self.adapter.policy.is_private_thread("user"))
        self.assertEqual(self.adapter.cursor, "11")
        self.assertTrue(self.adapter._event_queue.empty())
