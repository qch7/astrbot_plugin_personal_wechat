import asyncio
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, File, Image, Plain
from astrbot.api.platform import MessageType
from support import PNG_1X1, FakeCronEvent

from main import DEFAULT_STYLE_HINT, NativeWeChatPlugin
from wechat import cron
from wechat.adapter import NativeWeChatAdapter
from wechat.cron import CRON_DELIVERED_EXTRA, cron_result_text
from wechat.event import NativeWeChatEvent
from wechat.text import clean_markdown, outgoing_segments


class OutgoingMediaTests(unittest.IsolatedAsyncioTestCase):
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
            "mention_sender": True,
        }
        self.adapter = NativeWeChatAdapter(self.config, {}, asyncio.Queue())
        self.adapter.account.own_id = "wxid_bot"
        self.native = {
            "id": "message1",
            "accountId": "account-test",
            "threadId": "123@chatroom",
            "senderId": "wxid_person",
            "type": 1,
            "direction": "incoming",
            "body": "@bot 来个表情",
            "mentions": {"state": "known", "self": True, "all": False},
            "createdAt": datetime.now(UTC).isoformat(),
        }
        self.source = self.adapter.convert(self.native, "live")
        self.source.sender.nickname = "小明😀"
        self.png = Path(self.temp.name) / "meme.png"
        self.png.write_bytes(PNG_1X1)
        self.accepted = {
            "id": "send1",
            "state": "server_accepted",
            "accountId": "account-test",
            "destination": "123@chatroom",
        }
        self.job_done = {
            "id": "job1",
            "state": "completed",
            "accountId": "account-test",
            "threadId": "123@chatroom",
        }

    def test_segments_and_markdown_cleanup(self):
        image = Image.fromFileSystem(str(self.png))
        segments = outgoing_segments([Plain("a"), Plain("b"), image, Plain(" ")])
        self.assertEqual(
            segments, [("text", [("plain", "a"), ("plain", "b")]), ("image", image)]
        )
        self.assertEqual(outgoing_segments([image], images=False), [])
        self.assertEqual(
            clean_markdown("## 标题\n**重点** 和 __强调__\n```py\ncode\n```"),
            "标题\n重点 和 强调\ncode",
        )

    async def test_text_reply_mentions_asker_with_utf16_positions(self):
        self.adapter.account.request = AsyncMock(
            side_effect=[self.native, self.accepted]
        )
        await self.adapter.reply(
            self.source, "**你好**", "key", self.adapter.sender.mention_for(self.source)
        )
        body = self.adapter.account.request.await_args_list[1].kwargs["json"]
        prefix = "@小明😀\u2005"
        self.assertEqual(body["kind"], "text")
        self.assertEqual(body["text"], prefix + "你好")
        self.assertEqual(body["mentions"]["userIds"], ["wxid_person"])
        # The emoji is two UTF-16 code units, as the bridge counts positions.
        self.assertEqual(
            body["mentions"]["positions"], [{"start": 0, "end": 6, "index": 0}]
        )

    def test_unsafe_or_disabled_mentions_are_skipped(self):
        self.source.sender.nickname = "bad\u2005name"
        self.assertIsNone(self.adapter.sender.mention_for(self.source))
        self.source.sender.nickname = "ok"
        self.adapter.sender.mention_sender = False
        self.assertIsNone(self.adapter.sender.mention_for(self.source))

    def test_mention_label_uses_plain_nickname_not_id_form(self):
        self.source.sender.nickname = "-(wxid_person)"
        self.source.wechat_sender_name = "-"
        self.assertEqual(
            self.adapter.sender.mention_for(self.source),
            {"userId": "wxid_person", "label": "-"},
        )

    async def test_duplicate_nicknames_are_told_apart_by_id(self):
        # Two members share the nickname "-"; the message mentions the other one.
        native = self.native | {
            "body": "@martyr\u2005@-\u2005\u8fd9\u4e2a\u662f\u732b\u5a18",
            "mentions": {
                "state": "known",
                "self": True,
                "userIds": ["wxid_bot", "wxid_other"],
            },
        }
        message = self.adapter.convert(native, "live")
        names = {"wxid_person": "-", "wxid_other": "-"}
        self.adapter.names.member_name = AsyncMock(side_effect=lambda g, u: names[u])
        await self.adapter.names.describe_people(message, native)
        self.assertEqual(message.sender.nickname, "-(wxid_person)")
        self.assertEqual(message.wechat_sender_name, "-")
        self.assertTrue(
            message.message_str.endswith(
                "\uff08\u8fd9\u6761\u6d88\u606f@\u4e86\uff1a-(wxid_other)\uff09"
            )
        )
        plain = [p for p in message.message if isinstance(p, Plain)][0]
        self.assertTrue(plain.text.endswith("-(wxid_other)\uff09"))
        self.adapter.names.show_member_ids = False
        message = self.adapter.convert(native, "live")
        await self.adapter.names.describe_people(message, native)
        self.assertEqual(message.sender.nickname, "-")
        self.assertNotIn("\u8fd9\u6761\u6d88\u606f@\u4e86", message.message_str)

    def test_typed_bot_nickname_counts_as_mention_when_enabled(self):
        typed = self.native | {
            "body": "@martyr\u2005\u90a3\u4f60\u77e5\u4e0d\u77e5\u9053\u662f\u8c01",
            "mentions": {"state": "known", "self": False, "userIds": []},
        }
        self.assertIsNone(self.adapter.convert(typed, "live"))
        self.adapter.policy.text_mentions = True
        self.assertIsNone(self.adapter.convert(typed, "live"))  # own name unknown
        self.adapter.names.member_names[("123@chatroom", "wxid_bot")] = (
            "martyr",
            time.monotonic() + 60,
        )
        message = self.adapter.convert(typed, "live")
        self.assertIsInstance(message.message[0], At)
        self.assertIsNone(
            self.adapter.convert(
                typed | {"body": "@martyrs \u4e0d\u662f\u6211"}, "live"
            )
        )
        self.assertIsNotNone(
            self.adapter.convert(typed | {"body": "hi @martyr"}, "live")
        )

    async def test_image_upload_send_and_job_wait(self):
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"id": "upload_1", "mediaType": "image/png"},
                {"id": "job1", "state": "queued", "accountId": "account-test"},
                self.job_done,
            ]
        )
        with patch("wechat.sender.asyncio.sleep", AsyncMock()):
            await self.adapter.sender.send_image(
                "123@chatroom", Image.fromFileSystem(str(self.png)), "img-key"
            )
        upload, send, poll = self.adapter.account.request.await_args_list
        self.assertEqual(upload.args[:2], ("POST", "/uploads"))
        self.assertEqual(send.kwargs["json"]["kind"], "image")
        self.assertEqual(send.kwargs["json"]["sourceId"], "upload_1")
        self.assertEqual(send.kwargs["headers"]["Idempotency-Key"], "img-key")
        self.assertEqual(poll.args, ("GET", "/jobs/job1"))

    async def test_image_failures_are_not_reported_as_sent(self):
        self.adapter.account.request = AsyncMock(
            side_effect=[{"id": "upload_1"}, self.job_done | {"state": "failed"}]
        )
        with self.assertRaises(RuntimeError):
            await self.adapter.sender.send_image(
                "123@chatroom", Image.fromFileSystem(str(self.png)), "k"
            )
        bad = Path(self.temp.name) / "bad.png"
        bad.write_bytes(b"not an image")
        self.adapter.account.request = AsyncMock()
        with self.assertRaises(ValueError):
            await self.adapter.sender.send_image(
                "123@chatroom", Image.fromFileSystem(str(bad)), "k"
            )
        with self.assertRaises(ValueError):
            await self.adapter.sender.send_image(
                "other@chatroom", Image.fromFileSystem(str(self.png)), "k"
            )
        self.adapter.account.request.assert_not_awaited()

    async def test_event_send_checks_once_then_sends_text_and_image(self):
        event = NativeWeChatEvent(self.source, self.adapter)
        self.adapter.ensure_reply_allowed = AsyncMock()
        self.adapter.sender.send_text = AsyncMock()
        self.adapter.sender.send_image = AsyncMock()
        image = Image.fromFileSystem(str(self.png))
        await event.send(MessageChain([Plain("给你"), image]))
        self.adapter.ensure_reply_allowed.assert_awaited_once()
        text_call = self.adapter.sender.send_text.await_args
        self.assertEqual(text_call.args[1], [("plain", "给你")])
        self.assertEqual(text_call.args[3]["userId"], "wxid_person")
        self.adapter.sender.send_image.assert_awaited_once()
        self.assertIs(self.adapter.sender.send_image.await_args.args[1], image)
        await event.send(MessageChain([Plain("第二条")]))
        self.assertIsNone(self.adapter.sender.send_text.await_args.args[3])

    async def test_file_upload_preserves_name_for_group_and_private(self):
        for thread in ("123@chatroom", "wxid_friend"):
            self.adapter.policy.thread_kinds["wxid_friend"] = (
                "direct",
                time.monotonic() + 3600,
            )
            self.adapter.account.request = AsyncMock(
                side_effect=[
                    {"id": "upload_file"},
                    {"id": "job1", "state": "queued"},
                    self.job_done | {"threadId": thread},
                ]
            )
            with patch("wechat.sender.asyncio.sleep", AsyncMock()):
                await self.adapter.sender.send_file(
                    thread, File(name="../报告.pdf", file=str(self.png)), "file-key"
                )
            upload, send, poll = self.adapter.account.request.await_args_list
            form_field = upload.kwargs["data"]._fields[0]
            self.assertEqual(form_field[0]["filename"], "报告.pdf")
            self.assertEqual(form_field[2], PNG_1X1)
            self.assertEqual(send.kwargs["json"]["kind"], "file")
            self.assertEqual(send.kwargs["json"]["threadId"], thread)
            self.assertEqual(send.kwargs["headers"]["Idempotency-Key"], "file-key")
            self.assertEqual(poll.args, ("GET", "/jobs/job1"))

    async def test_file_send_rejects_missing_oversized_and_unapproved_inputs(self):
        self.adapter.account.request = AsyncMock()
        for thread, attachment in (
            ("other@chatroom", File(name="x", file=str(self.png))),
            ("123@chatroom", File(name="x", file=str(self.png.parent / "missing"))),
        ):
            with self.assertRaises(ValueError):
                await self.adapter.sender.send_file(thread, attachment, "key")
        with patch("wechat.sender.FILE_MAX_BYTES", 4), self.assertRaises(ValueError):
            await self.adapter.sender.send_file(
                "123@chatroom", File(name="x", file=str(self.png)), "key"
            )
        self.adapter.account.request.assert_not_awaited()

    async def test_file_failed_or_uncertain_jobs_are_not_retried(self):
        for result in (
            self.job_done | {"state": "failed"},
            self.job_done | {"state": "needs_review"},
            self.job_done | {"accountId": "other"},
            self.job_done | {"threadId": "other@chatroom"},
        ):
            self.adapter.account.request = AsyncMock(
                side_effect=[{"id": "upload"}, result]
            )
            with self.assertRaises(RuntimeError):
                await self.adapter.sender.send_file(
                    "123@chatroom", File(name="x.pdf", file=str(self.png)), "key"
                )
            self.assertEqual(self.adapter.account.request.await_count, 2)

    async def test_files_survive_normal_and_streaming_reply_chains(self):
        attachment = File(name="report.pdf", file=str(self.png))
        image = Image.fromFileSystem(str(self.png))
        self.assertEqual(
            outgoing_segments(
                [Plain("a"), attachment, image, Plain("b")], images=False
            ),
            [
                ("text", [("plain", "a")]),
                ("file", attachment),
                ("text", [("plain", "b")]),
            ],
        )
        event = NativeWeChatEvent(self.source, self.adapter)
        self.adapter.ensure_reply_allowed = AsyncMock()
        self.adapter.sender.send_file = AsyncMock()
        self.adapter.sender.send_text = AsyncMock()
        await event.send(MessageChain([Plain("文件"), attachment]))
        self.adapter.sender.send_file.assert_awaited_once()
        self.assertIs(self.adapter.sender.send_file.await_args.args[1], attachment)
        first_key = self.adapter.sender.send_file.await_args.args[2]

        async def stream():
            yield MessageChain([attachment])

        await event.send_streaming(stream())
        self.assertEqual(self.adapter.sender.send_file.await_count, 2)
        self.assertNotEqual(self.adapter.sender.send_file.await_args.args[2], first_key)

    async def test_proactive_file_chain_uses_group_and_friend_admission(self):
        self.adapter.proactive_messages = True
        self.adapter.policy.thread_kinds["wxid_friend"] = (
            "direct",
            time.monotonic() + 3600,
        )
        self.adapter.sender.send_file = AsyncMock()
        attachment = File(name="report.pdf", file=str(self.png))
        for thread, message_type in (
            ("123@chatroom", MessageType.GROUP_MESSAGE),
            ("wxid_friend", MessageType.FRIEND_MESSAGE),
        ):
            session = SimpleNamespace(session_id=thread, message_type=message_type)
            await self.adapter.send_by_session(session, MessageChain([attachment]))
            self.assertEqual(
                self.adapter.sender.send_file.await_args.args[:2], (thread, attachment)
            )

    async def test_follow_up_only_shortly_after_a_mention(self):
        session = SimpleNamespace(
            session_id="123@chatroom", message_type=MessageType.GROUP_MESSAGE
        )
        chain = MessageChain([Image.fromFileSystem(str(self.png))])
        self.adapter.ensure_reply_allowed = AsyncMock()
        self.adapter.sender.send_image = AsyncMock()
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(session, chain)
        self.adapter.recent_mentions["123@chatroom"] = (time.monotonic(), self.source)
        await self.adapter.send_by_session(session, chain)
        self.adapter.ensure_reply_allowed.assert_awaited_once_with(self.source)
        self.adapter.sender.send_image.assert_awaited_once()
        self.adapter.recent_mentions["123@chatroom"] = (
            time.monotonic() - 500,
            self.source,
        )
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(session, chain)
        other = SimpleNamespace(
            session_id="other@chatroom", message_type=MessageType.GROUP_MESSAGE
        )
        self.adapter.recent_mentions["other@chatroom"] = (time.monotonic(), self.source)
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(other, chain)
        self.assertEqual(self.adapter.sender.send_image.await_count, 1)

    async def test_style_hint_only_for_wechat_requests(self):
        plugin = NativeWeChatPlugin(SimpleNamespace(), {})
        req = SimpleNamespace(system_prompt="人设")
        wechat = SimpleNamespace(
            get_platform_name=lambda: "native_wechat", is_private_chat=lambda: False
        )
        await plugin.add_wechat_style_hint(wechat, req)
        self.assertEqual(req.system_prompt, "人设\n\n" + DEFAULT_STYLE_HINT)
        other = SimpleNamespace(system_prompt="人设")
        await plugin.add_wechat_style_hint(
            SimpleNamespace(get_platform_name=lambda: "aiocqhttp"), other
        )
        self.assertEqual(other.system_prompt, "人设")
        plugin.config["reply_style_hint"] = " "
        empty = SimpleNamespace(system_prompt="人设")
        await plugin.add_wechat_style_hint(wechat, empty)
        self.assertEqual(empty.system_prompt, "人设")


class ProactiveAndMentionTests(unittest.IsolatedAsyncioTestCase):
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
            "mention_sender": True,
            "proactive_messages": True,
        }
        self.adapter = NativeWeChatAdapter(self.config, {}, asyncio.Queue())
        self.adapter.account.own_id = "wxid_bot"
        names = {"wxid_a": "小明", "wxid_b": "小红", "astrbot": "astrbot"}
        self.adapter.names.member_name = AsyncMock(
            side_effect=lambda g, u: names.get(u, u)
        )
        self.session = SimpleNamespace(
            session_id="123@chatroom", message_type=MessageType.GROUP_MESSAGE
        )

    def cron(self, payload):
        from astrbot.core.platform.astr_message_event import current_message_event

        event = FakeCronEvent(payload)
        token = current_message_event.set(event)
        self.addCleanup(current_message_event.reset, token)
        return event

    def test_at_components_become_tokens(self):
        segments = outgoing_segments(
            [Plain("提醒 "), At(qq="wxid_b"), Plain(" 喝水"), At(qq="all")]
        )
        self.assertEqual(
            segments,
            [("text", [("plain", "提醒 "), ("at", "wxid_b"), ("plain", " 喝水")])],
        )
        self.assertEqual(
            outgoing_segments([At(qq="wxid_b")]), [("text", [("at", "wxid_b")])]
        )

    async def test_compose_text_positions_and_fallbacks(self):
        body = await self.adapter.sender.compose_text(
            "123@chatroom",
            [
                ("plain", "  **早上好** "),
                ("at", "wxid_a"),
                ("plain", "和"),
                ("at", "wxid_b"),
                ("at", "wxid_a"),
                ("plain", "  "),
            ],
        )
        sep = "\u2005"
        self.assertEqual(body["text"], f"早上好 @小明{sep}和@小红{sep}@小明{sep}")
        self.assertEqual(body["mentions"]["userIds"], ["wxid_a", "wxid_b"])
        self.assertEqual(
            body["mentions"]["positions"],
            [
                {"start": 4, "end": 8, "index": 0},
                {"start": 9, "end": 13, "index": 1},
                {"start": 13, "end": 17, "index": 0},
            ],
        )
        own = await self.adapter.sender.compose_text(
            "123@chatroom", [("at", "wxid_bot"), ("plain", "hi")]
        )
        self.assertEqual(own, {"threadId": "123@chatroom", "text": "@wxid_bot hi"})
        self.assertIsNone(
            await self.adapter.sender.compose_text("123@chatroom", [("plain", " ")])
        )

    async def test_open_proactive_send_without_recent_mention(self):
        self.adapter.ensure_reply_allowed = AsyncMock()
        self.adapter.sender.send_text = AsyncMock()
        await self.adapter.send_by_session(self.session, MessageChain([Plain("公告")]))
        self.adapter.sender.send_text.assert_awaited_once()
        self.assertIsNone(self.adapter.sender.send_text.await_args.args[3])
        self.adapter.ensure_reply_allowed.assert_not_awaited()
        other = SimpleNamespace(
            session_id="other@chatroom", message_type=MessageType.GROUP_MESSAGE
        )
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(other, MessageChain([Plain("x")]))
        private = SimpleNamespace(
            session_id="123@chatroom", message_type=MessageType.FRIEND_MESSAGE
        )
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(private, MessageChain([Plain("x")]))
        self.assertTrue(self.adapter.meta().support_proactive_message)

    async def test_scheduled_reminder_mentions_creator(self):
        event = self.cron(
            {"session": "wechat-test:GroupMessage:123@chatroom", "sender_id": "wxid_a"}
        )
        self.adapter.sender.send_text = AsyncMock()
        self.adapter.sender.send_image = AsyncMock()
        await self.adapter.send_by_session(
            self.session, MessageChain([Plain("该喝水了"), Plain("！")])
        )
        call = self.adapter.sender.send_text.await_args
        self.assertEqual(call.args[3], {"userId": "wxid_a", "label": "小明"})
        self.assertTrue(event.get_extra(CRON_DELIVERED_EXTRA))

    def test_cron_result_text_drops_status_remarks(self):
        self.assertEqual(
            cron_result_text("陈怀宇，该喝水了 💧\n\n（任务完成，提醒已送达。）"),
            "陈怀宇，该喝水了 💧",
        )
        self.assertEqual(
            cron_result_text("记得带伞（下午有雨）"), "记得带伞（下午有雨）"
        )
        self.assertEqual(cron_result_text("(已发送)"), "")

    async def test_plugin_delivers_unsent_cron_answer_once(self):
        from astrbot.core.platform.astr_message_event import current_message_event

        manager = SimpleNamespace(
            default_conf={
                "platform": [
                    {"id": "wechat-test", "type": "native_wechat", "enable": True}
                ]
            }
        )
        context = SimpleNamespace(astrbot_config_mgr=manager, send_message=AsyncMock())
        plugin = NativeWeChatPlugin(context, {})
        payload = {
            "session": "wechat-test:GroupMessage:123@chatroom",
            "sender_id": "wxid_a",
        }
        event = FakeCronEvent(payload)
        resp = SimpleNamespace(
            role="assistant", completion_text="该喝水了（提醒已送达）"
        )
        await plugin.deliver_cron_result(event, resp)
        session, chain = context.send_message.await_args.args
        self.assertEqual(session, "wechat-test:GroupMessage:123@chatroom")
        self.assertEqual(chain.chain[0].text, "该喝水了")
        self.assertTrue(event.get_extra(CRON_DELIVERED_EXTRA))
        await plugin.deliver_cron_result(event, resp)  # already delivered
        self.assertEqual(context.send_message.await_count, 1)
        for other in (
            FakeCronEvent(payload, platform="native_wechat"),
            FakeCronEvent({"session": "qq:FriendMessage:1"}),
            FakeCronEvent({"session": "other:GroupMessage:1@chatroom"}),
        ):
            await plugin.deliver_cron_result(other, resp)
        self.assertEqual(context.send_message.await_count, 1)
        # End to end: the fallback reaches the adapter inside the cron context.
        fresh = FakeCronEvent(payload)
        token = current_message_event.set(fresh)
        self.addCleanup(current_message_event.reset, token)
        self.adapter.sender.send_text = AsyncMock()

        async def route(session_str, chain):
            await self.adapter.send_by_session(self.session, chain)
            return True

        context.send_message = AsyncMock(side_effect=route)
        await plugin.deliver_cron_result(fresh, resp)
        self.assertEqual(
            self.adapter.sender.send_text.await_args.args[3],
            {"userId": "wxid_a", "label": "小明"},
        )

    async def test_scheduled_reminder_respects_explicit_or_unknown_targets(self):
        self.cron(
            {"session": "wechat-test:GroupMessage:123@chatroom", "sender_id": "wxid_a"}
        )
        self.adapter.sender.send_text = AsyncMock()
        await self.adapter.send_by_session(
            self.session, MessageChain([At(qq="wxid_b"), Plain("开会")])
        )
        self.assertIsNone(self.adapter.sender.send_text.await_args.args[3])

    async def test_webui_or_other_session_jobs_do_not_mention(self):
        self.adapter.sender.send_text = AsyncMock()
        self.cron(
            {"session": "wechat-test:GroupMessage:123@chatroom", "sender_id": "astrbot"}
        )
        await self.adapter.send_by_session(self.session, MessageChain([Plain("日报")]))
        self.assertIsNone(self.adapter.sender.send_text.await_args.args[3])
        self.assertIsNone(cron.current_event("wechat-test:GroupMessage:other@chatroom"))

    async def test_closed_proactive_keeps_follow_up_window(self):
        self.adapter.proactive_messages = False
        self.assertFalse(self.adapter.meta().support_proactive_message)
        with self.assertRaises(ValueError):
            await self.adapter.send_by_session(self.session, MessageChain([Plain("x")]))


if __name__ == "__main__":
    unittest.main()
