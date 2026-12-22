import ast
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from support import use_data_root

from wechat import storage
from wechat.adapter import NativeWeChatAdapter

PROJECT = Path(__file__).parents[1]


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        use_data_root(self, self.root)
        self.data = self.root / "data/plugin_data/astrbot_plugin_personal_wechat"
        self.legacy = self.root / "private/wechat-test-state.json"
        self.legacy.parent.mkdir()

    def adapter(self, **config):
        return NativeWeChatAdapter(
            {
                "id": "wechat-test",
                "server_url": "http://127.0.0.1:6174",
                "account_id": "account-test",
                "token_file": str(self.root / "token"),
                **config,
            },
            {},
            asyncio.Queue(),
        )

    def write_legacy(self, cursor="41", account="account-test"):
        text = json.dumps({"account_id": account, "cursor": cursor, "seen": ["m1"]})
        self.legacy.write_text(text)
        return text

    def test_everything_kept_lives_in_the_plugin_data_directory(self):
        adapter = self.adapter()
        self.assertEqual(adapter.state_file, self.data / "wechat-test-state.json")
        self.assertEqual(
            adapter.health_file, self.data / "wechat-test-state.health.json"
        )
        self.assertEqual(adapter.media.media_dir, self.data / "media")
        adapter.checkpoint("1")
        self.assertTrue(adapter.state_file.is_file())

    def test_platform_ids_cannot_leave_the_directory(self):
        path = storage.state_path("../../outside")
        self.assertEqual(path.parent, self.data)

    def test_legacy_state_is_copied_once_and_left_in_place(self):
        text = self.write_legacy()
        adapter = self.adapter(state_file=str(self.legacy))
        self.assertEqual((adapter.cursor, adapter.seen), ("41", ["m1"]))
        self.assertEqual(self.legacy.read_text(), text)
        adapter.checkpoint("50")
        self.assertEqual(self.legacy.read_text(), text)
        restarted = self.adapter(state_file=str(self.legacy))
        self.assertEqual(restarted.cursor, "50")

    def test_missing_legacy_state_starts_fresh(self):
        for legacy in ("", str(self.legacy)):
            self.assertEqual(self.adapter(state_file=legacy).cursor, "0")

    def test_state_of_another_account_is_refused(self):
        self.write_legacy(account="someone-else")
        with self.assertRaisesRegex(ValueError, "another account"):
            self.adapter(state_file=str(self.legacy))


class MarketRuleTests(unittest.TestCase):
    def test_plugin_code_does_not_import_logging(self):
        for path in (PROJECT / "main.py", *(PROJECT / "wechat").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                self.assertNotIn("logging", names, path.name)


if __name__ == "__main__":
    unittest.main()
