import asyncio
import hashlib
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import At, File, Image, Plain, Record
from support import PNG_1X1, use_data_root

from wechat import storage
from wechat.adapter import NativeWeChatAdapter
from wechat.bridge_client import FILE_MAX_BYTES


class IncomingMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        use_data_root(self, self.temp.name)
        self.config = {
            "id": "wechat-test",
            "type": "native_wechat",
            "enable": True,
            "server_url": "http://127.0.0.1:6174",
            "account_id": "account-test",
            "allowed_groups": ["123@chatroom"],
            "token_file": str(Path(self.temp.name) / "token"),
            "chat_provider_id": "test-model",
            "context_messages": True,
        }
        self.adapter = NativeWeChatAdapter(self.config, {}, asyncio.Queue())
        self.adapter.account.own_id = "wxid_bot"
        self.adapter.media.file_dir = Path(self.temp.name) / "files"
        base = {
            "accountId": "account-test",
            "threadId": "123@chatroom",
            "senderId": "wxid_person",
            "direction": "incoming",
            "body": None,
            "mentions": {"state": "known", "self": False, "userIds": []},
            "createdAt": datetime.now(UTC).isoformat(),
        }
        self.image = base | {"id": "img1", "type": 3, "serverId": "999"}
        self.voice = base | {"id": "voice1", "type": 34}
        self.sticker = base | {"id": "st1", "type": 47}
        self.file = base | {
            "id": "file1",
            "type": 49,
            "appMessageType": 6,
            "serverId": "888",
        }
        self.ask = base | {
            "id": "ask1",
            "type": 1,
            "body": "@martyr 这是什么",
            "mentions": {"state": "known", "self": True, "userIds": ["wxid_bot"]},
        }
        self.quote = base | {
            "id": "q1",
            "type": 49,
            "appMessageType": 57,
            "body": "@martyr 这张图里是什么",
            "mentions": {"state": "known", "self": True, "userIds": ["wxid_bot"]},
            "quote": {
                "type": 3,
                "serverId": "999",
                "senderId": "wxid_other",
                "embeddedText": None,
            },
        }

    def test_media_is_admitted_only_as_context(self):
        for native, kind, text in (
            (self.image, "image", "[图片]"),
            (self.voice, "voice", "[语音] "),
            (self.sticker, "sticker", "[动画表情]"),
        ):
            with self.subTest(kind=kind):
                message = self.adapter.convert(native, "live", require_mention=False)
                self.assertEqual(message.wechat_kind, kind)
                self.assertEqual(message.message_str, text)
                self.assertFalse(any(isinstance(c, At) for c in message.message))
                self.assertIsNone(self.adapter.convert(native, "live"))
        video = self.image | {"type": 43}
        self.assertIsNone(self.adapter.convert(video, "live", require_mention=False))
        self.adapter.media.receive_media = False
        self.assertIsNone(self.adapter.convert(self.image, "live", False))

    def test_quote_reply_is_text_that_can_mention(self):
        message = self.adapter.convert(self.quote, "live")
        self.assertEqual(message.wechat_kind, "text")
        self.assertIsInstance(message.message[0], At)
        plain = self.quote | {
            "body": "哈哈",
            "mentions": {"state": "known", "self": False},
        }
        self.assertIsNone(self.adapter.convert(plain, "live"))
        self.assertIsNotNone(self.adapter.convert(plain, "live", False))
        other_app = self.quote | {"appMessageType": 5}
        self.assertIsNone(self.adapter.convert(other_app, "live", False))

    async def test_quote_note_names_quoted_author_and_content(self):
        names = {"wxid_person": "小明", "wxid_other": "小红"}
        self.adapter.names.member_name = AsyncMock(side_effect=lambda g, u: names[u])
        message = self.adapter.convert(self.quote, "live")
        await self.adapter.names.describe_people(message, self.quote)
        self.assertTrue(
            message.message_str.endswith("（引用了 小红(wxid_other) 的消息：[图片]）")
        )
        text_quote = self.quote | {
            "quote": {"type": 1, "senderId": "wxid_bot", "embeddedText": "原话"}
        }
        message = self.adapter.convert(text_quote, "live")
        await self.adapter.names.describe_people(message, text_quote)
        self.assertIn("（引用了 你（机器人） 的消息：原话）", message.message_str)

    async def test_download_waits_for_preferred_variant(self):
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {
                    "items": [
                        {
                            "id": "a1",
                            "kind": "image",
                            "variant": "standard",
                            "state": "pending",
                        },
                        {
                            "id": "a2",
                            "kind": "image",
                            "variant": "thumbnail",
                            "state": "available",
                        },
                    ]
                },
                {
                    "items": [
                        {
                            "id": "a1",
                            "kind": "image",
                            "variant": "standard",
                            "state": "available",
                        }
                    ]
                },
            ]
        )
        self.adapter.account.request_bytes = AsyncMock(return_value=PNG_1X1)
        with patch("wechat.media.asyncio.sleep", AsyncMock()):
            path = await self.adapter.media.download_media("img1", "image")
        self.assertEqual(path.read_bytes(), PNG_1X1)
        self.assertEqual(path.suffix, ".png")
        self.assertEqual(path.parent, storage.data_dir() / "media")
        self.assertIn(
            "/media/a1/content", self.adapter.account.request_bytes.await_args.args[0]
        )

    async def test_request_bytes_reads_every_chunk(self):
        chunks = [b"a" * 70000, b"b" * 70000, b"c" * 5]

        class Content:
            async def iter_chunked(self, size):
                for chunk in chunks:
                    yield chunk

        class Response:
            status = 200
            content = Content()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        self.adapter.account.http = SimpleNamespace(
            get=lambda url, **kwargs: Response()
        )
        data = await self.adapter.account.request_bytes("/media/a/content", 1 << 20)
        self.assertEqual(data, b"".join(chunks))
        with self.assertRaises(ValueError):
            await self.adapter.account.request_bytes("/media/a/content", 100000)

    async def test_incomplete_or_corrupt_media_is_rejected(self):
        asset = {"id": "a1", "byteLength": len(PNG_1X1) + 10}
        self.adapter.account.request_bytes = AsyncMock(return_value=PNG_1X1)
        self.assertIsNone(await self.adapter.media.save_asset(asset, "image"))
        asset = {"id": "a1", "byteLength": len(PNG_1X1), "sha256": "0" * 64}
        self.assertIsNone(await self.adapter.media.save_asset(asset, "image"))
        asset["sha256"] = hashlib.sha256(PNG_1X1).hexdigest()
        path = await self.adapter.media.save_asset(asset, "image")
        self.assertEqual(path.read_bytes(), PNG_1X1)

    async def test_download_falls_back_to_thumbnail_after_wait(self):
        page = {
            "items": [
                {
                    "id": "a1",
                    "kind": "image",
                    "variant": "standard",
                    "state": "pending",
                },
                {
                    "id": "a2",
                    "kind": "image",
                    "variant": "thumbnail",
                    "state": "available",
                },
            ]
        }
        self.adapter.account.request = AsyncMock(return_value=page)
        self.adapter.account.request_bytes = AsyncMock(return_value=PNG_1X1)
        path = await self.adapter.media.download_media("img1", "image", wait=0)
        self.assertIsNotNone(path)
        self.assertIn(
            "/media/a2/content", self.adapter.account.request_bytes.await_args.args[0]
        )

    async def test_download_gives_up_cleanly(self):
        self.adapter.account.request = AsyncMock(
            return_value={
                "items": [
                    {
                        "id": "a",
                        "kind": "image",
                        "variant": "standard",
                        "state": "failed",
                    }
                ]
            }
        )
        self.assertIsNone(await self.adapter.media.download_media("img1", "image"))
        self.adapter.account.request = AsyncMock(
            side_effect=RuntimeError("WeChat bridge HTTP 409")
        )
        self.assertIsNone(await self.adapter.media.download_media("st1", "image"))
        self.adapter.account.request = AsyncMock(
            return_value={
                "items": [
                    {
                        "id": "v",
                        "kind": "voice",
                        "variant": "normal",
                        "state": "available",
                    }
                ]
            }
        )
        self.adapter.account.request_bytes = AsyncMock(return_value=b"not wav")
        self.assertIsNone(await self.adapter.media.download_media("voice1", "voice"))

    async def test_attach_media_builds_image_record_or_placeholder(self):
        png = Path(self.temp.name) / "x.png"
        png.write_bytes(PNG_1X1)
        self.adapter.media.download_media = AsyncMock(return_value=png)
        image = self.adapter.convert(self.image, "live", False)
        await self.adapter.media.attach_media(image)
        self.assertEqual(len(image.message), 1)
        self.assertIsInstance(image.message[0], Image)
        voice = self.adapter.convert(self.voice, "live", False)
        await self.adapter.media.attach_media(voice)
        self.assertIsInstance(voice.message[0], Plain)
        self.assertIsInstance(voice.message[1], Record)
        self.adapter.media.download_media = AsyncMock(return_value=None)
        failed = self.adapter.convert(self.image, "live", False)
        await self.adapter.media.attach_media(failed)
        self.assertEqual(failed.message[0].text, "[图片]（未能获取）")

    def test_recent_image_is_attached_once_within_window(self):
        self.adapter.media.remember_attachment(self.image)
        ask = self.adapter.convert(self.ask, "live")
        self.assertEqual(
            self.adapter.media.referenced_attachment(ask), ("image", "img1")
        )
        self.assertIsNone(self.adapter.media.referenced_attachment(ask))
        self.adapter.media.remember_attachment(self.image)
        other = self.adapter.convert(self.ask | {"senderId": "wxid_x"}, "live")
        self.assertIsNone(self.adapter.media.referenced_attachment(other))
        key = ("123@chatroom", "wxid_person")
        self.adapter.media.recent_attachments[key] = (
            time.monotonic() - 500,
            "image",
            "img1",
        )
        self.assertIsNone(self.adapter.media.referenced_attachment(ask))
        context = self.adapter.convert(
            self.ask | {"mentions": {"state": "known", "self": False}}, "live", False
        )
        self.adapter.media.remember_attachment(self.image)
        self.assertIsNone(self.adapter.media.referenced_attachment(context))

    def test_quoted_image_is_found_by_server_id(self):
        self.adapter.media.remember_attachment(self.image | {"senderId": "wxid_other"})
        quote = self.adapter.convert(self.quote, "live")
        self.assertEqual(
            self.adapter.media.referenced_attachment(quote), ("image", "img1")
        )
        unknown = self.adapter.convert(
            self.quote | {"quote": self.quote["quote"] | {"serverId": "1"}}, "live"
        )
        self.assertIsNone(self.adapter.media.referenced_attachment(unknown))

    async def test_finish_and_commit_appends_image_and_always_dispatches(self):
        png = Path(self.temp.name) / "x.png"
        png.write_bytes(PNG_1X1)
        self.adapter.media.download_media = AsyncMock(return_value=png)
        ask = self.adapter.convert(self.ask, "live")
        await self.adapter.finish_and_commit(ask, ("image", "img1"))
        event = self.adapter._event_queue.get_nowait()
        self.assertIsInstance(event.message_obj.message[0], At)
        self.assertIsInstance(event.message_obj.message[-1], Image)
        self.assertIn("123@chatroom", self.adapter.recent_mentions)
        self.adapter.media.download_media = AsyncMock(side_effect=OSError("disk"))
        ask = self.adapter.convert(self.ask | {"id": "ask2"}, "live")
        await self.adapter.finish_and_commit(ask, ("image", "img1"))
        self.assertEqual(self.adapter._event_queue.qsize(), 1)

    def quoted_file_message(self):
        return self.adapter.convert(
            self.quote
            | {
                "quote": {
                    "type": 49,
                    "appMessageType": 6,
                    "serverId": "888",
                    "senderId": "wxid_person",
                }
            },
            "live",
        )

    async def test_quoted_file_is_found_in_paged_history_after_restart(self):
        message = self.quoted_file_message()
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"items": [], "nextCursor": "a/b+="},
                {"items": [self.file]},
            ]
        )
        self.assertEqual(
            await self.adapter.media.resolve_quoted_file(message), ("file", "file1")
        )
        self.assertIn(
            "cursor=a%2Fb%2B%3D", self.adapter.account.request.await_args.args[1]
        )
        self.assertEqual(
            self.adapter.media.referenced_attachment(message), ("file", "file1")
        )

    async def test_quote_rejects_recalled_mismatched_and_other_chat_files(self):
        message = self.quoted_file_message()
        for change in (
            {"recall": {"state": "recalled"}},
            {"senderId": "other"},
            {"direction": "outgoing"},
            {"appMessageType": 74},
        ):
            self.adapter.account.request = AsyncMock(
                return_value={"items": [self.file | change]}
            )
            self.assertIsNone(await self.adapter.media.resolve_quoted_file(message))
        for change in ({"threadId": "other@chatroom"}, {"accountId": "other"}):
            self.adapter.account.request = AsyncMock(
                return_value={"items": [self.file | change]}
            )
            with self.assertRaises(RuntimeError):
                await self.adapter.media.resolve_quoted_file(message)

    async def test_missing_quoted_file_never_uses_an_unrelated_recent_attachment(self):
        self.adapter.media.remember_attachment(self.image)
        message = self.quoted_file_message()
        self.assertIsNone(self.adapter.media.referenced_attachment(message))
        self.adapter.account.request = AsyncMock(return_value={"items": []})
        await self.adapter.finish_and_commit(message)
        event = self.adapter._event_queue.get_nowait()
        self.assertIn("引用文件未能获取", event.message_str)
        self.assertFalse(any(isinstance(c, File) for c in event.message_obj.message))

    async def test_old_quoted_file_is_attached_through_normal_dispatch(self):
        message = self.quoted_file_message()
        self.adapter.account.request = AsyncMock(return_value={"items": [self.file]})
        path = Path(self.temp.name) / "report.pdf"
        path.write_bytes(b"%PDF-test")
        self.adapter.media.download_media = AsyncMock(return_value=path)
        await self.adapter.finish_and_commit(message)
        event = self.adapter._event_queue.get_nowait()
        self.assertIsInstance(event.message_obj.message[-1], File)
        self.adapter.media.download_media.assert_awaited_once_with(
            "file1", "file", wait=60
        )

    def test_file_admission_preserves_group_and_friend_rules(self):
        self.assertIsNone(self.adapter.convert(self.file, "live"))
        context = self.adapter.convert(self.file, "live", False)
        self.assertEqual(context.wechat_kind, "file")
        self.assertFalse(self.adapter.policy.is_directed(context))
        private = self.file | {"threadId": "wxid_person"}
        self.adapter.policy.thread_kinds["wxid_person"] = (
            "direct",
            time.monotonic() + 3600,
        )
        message = self.adapter.convert(private, "live")
        self.assertEqual(message.wechat_kind, "file")
        self.assertTrue(self.adapter.policy.is_directed(message))
        self.assertIsNone(self.adapter.convert(private, "history"))
        self.assertIsNone(
            self.adapter.convert(private | {"appMessageType": 74}, "live")
        )
        self.adapter.media.receive_media = False
        self.assertIsNone(self.adapter.convert(private, "live"))

    async def test_file_download_starts_one_job_and_preserves_bytes_and_name(self):
        asset = {
            "id": "f1",
            "accountId": "account-test",
            "messageId": "file1",
            "kind": "file",
            "variant": "original",
            "state": "pending",
            "filename": "报告.pdf",
            "advertisedByteLength": 5,
        }
        self.adapter.account.request = AsyncMock(
            side_effect=[
                {"items": [asset]},
                {"id": "job1", "state": "queued"},
                {"items": [asset | {"jobId": "job1"}]},
                {
                    "items": [
                        asset
                        | {
                            "state": "available",
                            "byteLength": 5,
                            "sha256": hashlib.sha256(b"%PDF-").hexdigest(),
                        }
                    ]
                },
            ]
        )
        self.adapter.account.request_bytes = AsyncMock(return_value=b"%PDF-")
        with patch("wechat.media.asyncio.sleep", new_callable=AsyncMock):
            path = await self.adapter.media.download_media("file1", "file")
        self.assertEqual(path.read_bytes(), b"%PDF-")
        self.assertTrue(path.name.endswith("报告.pdf"))
        self.assertEqual(path.parent, self.adapter.media.file_dir)
        self.adapter.account.request_bytes.assert_awaited_once_with(
            "/media/f1/content", FILE_MAX_BYTES
        )
        posts = [
            c
            for c in self.adapter.account.request.await_args_list
            if c.args[0] == "POST"
        ]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].args[1], "/messages/file1/media-transfers")
        self.assertEqual(posts[0].kwargs["json"]["assetId"], "f1")

    async def test_failed_expired_and_oversized_files_do_not_start_downloads(self):
        asset = {"id": "f", "kind": "file", "variant": "original"}
        for change in (
            {"state": "failed"},
            {"state": "expired"},
            {"state": "pending", "advertisedByteLength": FILE_MAX_BYTES + 1},
            {"state": "available", "byteLength": FILE_MAX_BYTES + 1},
        ):
            with self.subTest(change=change):
                self.adapter.account.request = AsyncMock(
                    return_value={"items": [asset | change]}
                )
                self.adapter.account.request_bytes = AsyncMock()
                self.assertIsNone(
                    await self.adapter.media.download_media("file1", "file")
                )
                self.adapter.account.request.assert_awaited_once()
                self.adapter.account.request_bytes.assert_not_awaited()

    async def test_file_identity_mismatch_is_rejected(self):
        for change in ({"accountId": "other"}, {"messageId": "other"}):
            self.adapter.account.request = AsyncMock(
                return_value={
                    "items": [
                        {
                            "id": "f",
                            "kind": "file",
                            "variant": "original",
                            "state": "available",
                            **change,
                        }
                    ]
                }
            )
            self.adapter.account.request_bytes = AsyncMock()
            with self.assertRaises(RuntimeError):
                await self.adapter.media.download_media("file1", "file")
            self.adapter.account.request_bytes.assert_not_awaited()

    async def test_file_filename_is_safe_and_truncated_files_are_rejected(self):
        self.adapter.account.request_bytes = AsyncMock(return_value=b"document")
        asset = {"id": "f", "filename": "..\\../../报告.pdf", "byteLength": 8}
        path = await self.adapter.media.save_asset(asset, "file")
        self.assertEqual(path.parent.resolve(), self.adapter.media.file_dir.resolve())
        self.assertTrue(path.name.endswith("报告.pdf"))
        self.assertEqual(path.read_bytes(), b"document")
        self.assertIsNone(
            await self.adapter.media.save_asset(asset | {"byteLength": 9}, "file")
        )
        self.assertIsNone(
            await self.adapter.media.save_asset(asset | {"sha256": "bad"}, "file")
        )

    async def test_private_file_dispatches_file_component_or_failure_status(self):
        private = self.file | {"threadId": "wxid_person"}
        self.adapter.policy.thread_kinds["wxid_person"] = (
            "direct",
            time.monotonic() + 3600,
        )
        path = Path(self.temp.name) / ("file-" + "a" * 24 + "-报告.pdf")
        path.write_bytes(b"document")
        self.adapter.media.download_media = AsyncMock(return_value=path)
        message = self.adapter.convert(private, "live")
        await self.adapter.finish_and_commit(message)
        event = self.adapter._event_queue.get_nowait()
        component = event.message_obj.message[1]
        self.assertIsInstance(component, File)
        self.assertEqual(component.name, "报告.pdf")
        self.assertTrue(path.samefile(await component.get_file()))
        self.assertEqual(event.message_str, "[文件：报告.pdf]")
        self.adapter.media.download_media = AsyncMock(return_value=None)
        message = self.adapter.convert(private, "live")
        await self.adapter.finish_and_commit(message)
        event = self.adapter._event_queue.get_nowait()
        self.assertEqual(event.message_str, "[文件]（未能获取）")
        self.assertFalse(any(isinstance(c, File) for c in event.message_obj.message))
        self.adapter.media.download_media = AsyncMock(side_effect=OSError("disk"))
        await self.adapter.finish_and_commit(self.adapter.convert(private, "live"))
        self.assertEqual(
            self.adapter._event_queue.get_nowait().message_str, "[文件]（未能获取）"
        )

    def file_events(self, native):
        """Serve `native` for message reads; return its two bridge 4.x events."""
        self.adapter.policy.thread_kinds["wxid_person"] = (
            "direct",
            time.monotonic() + 3600,
        )
        self.current = native
        self.adapter.account.request = AsyncMock(
            side_effect=lambda *args, **kwargs: self.current
        )
        self.adapter.names.describe_people = AsyncMock()
        path = Path(self.temp.name) / "report.pdf"
        path.write_bytes(b"document")
        self.adapter.media.download_media = AsyncMock(return_value=path)
        data = {
            "threadId": "wxid_person",
            "messageId": "file1",
            "origin": "live",
            "direction": "incoming",
        }
        now = datetime.now(UTC).isoformat()
        return (
            {"cursor": "1", "createdAt": now, "kind": "message.committed"}
            | {"data": data},
            {"cursor": "2", "createdAt": now, "kind": "message.updated"}
            | {"data": data | {"change": "file_upload_completed"}},
        )

    async def test_file_still_uploading_is_admitted_when_the_upload_completes(self):
        private = self.file | {"threadId": "wxid_person"}
        committed, updated = self.file_events(private | {"appMessageType": 74})
        await self.adapter.handle_event(committed)
        self.assertFalse(self.adapter.tasks)
        self.current = private
        await self.adapter.handle_event(updated)
        await asyncio.gather(*self.adapter.tasks)
        event = self.adapter._event_queue.get_nowait()
        self.assertIsInstance(event.message_obj.message[-1], File)
        self.assertTrue(self.adapter._event_queue.empty())

    async def test_file_read_after_its_upload_is_admitted_only_once(self):
        private = self.file | {"threadId": "wxid_person"}
        for event in self.file_events(private):
            await self.adapter.handle_event(event)
        await asyncio.gather(*self.adapter.tasks)
        self.assertEqual(self.adapter._event_queue.qsize(), 1)

    async def test_slow_upload_is_fresh_from_completion_and_can_be_answered(self):
        started = datetime.now(UTC) - timedelta(hours=1)
        self.adapter.started = started
        private = self.file | {
            "threadId": "wxid_person",
            "createdAt": (started + timedelta(minutes=30)).isoformat(),
        }
        _, updated = self.file_events(private)
        self.assertIsNone(self.adapter.convert(private, "live"))
        other = updated | {
            "cursor": "1",
            "data": updated["data"] | {"change": "something_else"},
        }
        await self.adapter.handle_event(other)
        self.adapter.account.request.assert_not_awaited()
        await self.adapter.handle_event(updated)
        await asyncio.gather(*self.adapter.tasks)
        event = self.adapter._event_queue.get_nowait()
        await self.adapter.ensure_reply_allowed(event.message_obj)

    def test_private_file_accompanies_next_question_within_window(self):
        self.adapter.policy.thread_kinds["wxid_person"] = (
            "direct",
            time.monotonic() + 3600,
        )
        self.adapter.media.remember_attachment(self.file | {"threadId": "wxid_person"})
        ask = self.adapter.convert(self.ask | {"threadId": "wxid_person"}, "live")
        self.assertEqual(
            self.adapter.media.referenced_attachment(ask), ("file", "file1")
        )
        self.assertIsNone(self.adapter.media.referenced_attachment(ask))

    async def test_group_file_is_attached_to_next_at_once_and_quotes_stay_in_chat(self):
        self.adapter.media.remember_attachment(self.file)
        ask = self.adapter.convert(self.ask, "live")
        ref = self.adapter.media.referenced_attachment(ask)
        self.assertEqual(ref, ("file", "file1"))
        self.assertIsNone(self.adapter.media.referenced_attachment(ask))
        path = Path(self.temp.name) / "report.pdf"
        path.write_bytes(b"document")
        self.adapter.media.download_media = AsyncMock(return_value=path)
        await self.adapter.finish_and_commit(ask, ref)
        self.assertIsInstance(
            self.adapter._event_queue.get_nowait().message_obj.message[-1], File
        )
        quote = self.adapter.convert(
            self.quote | {"quote": {"type": 49, "serverId": "888"}}, "live"
        )
        self.assertEqual(
            self.adapter.media.referenced_attachment(quote), ("file", "file1")
        )
        quote.raw_message["threadId"] = "other@chatroom"
        self.assertIsNone(self.adapter.media.referenced_attachment(quote))
        self.adapter.media.remember_attachment(self.file)
        self.adapter.media.file_attach_window = 0
        self.assertIsNone(self.adapter.media.referenced_attachment(ask))


if __name__ == "__main__":
    unittest.main()
