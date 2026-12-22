"""Optional smoke test. WX_TEST_BINARY points at an independently installed wx."""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp
from support import use_data_root

from wechat import bridge_client
from wechat.adapter import NativeWeChatAdapter

BINARY = os.getenv("WX_TEST_BINARY")
ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(BINARY, "Set WX_TEST_BINARY to test a local agent-wechat binary")
class DaemonTests(unittest.IsolatedAsyncioTestCase):
    async def test_isolated_offline_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(
                [
                    sys.executable,
                    ROOT / "scripts/setup_bridge.py",
                    "--runtime-dir",
                    root,
                ],
                check=True,
                capture_output=True,
            )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            for file in root.glob("*.toml"):
                file.write_text(
                    file.read_text(encoding="utf8").replace(":6174", f":{port}"),
                    encoding="utf8",
                )
            cmd = [
                BINARY,
                "--server-config",
                str(root / "server.toml"),
            ]
            if (root / "client.toml").exists():
                cmd.extend(["--config", str(root / "client.toml")])
            env = {
                k: v for k, v in os.environ.items() if not k.startswith("AGENT_WECHAT_")
            }
            proc = subprocess.Popen(
                [*cmd, "serve"],
                cwd=root,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                token = root / "private/api-token"
                url = f"http://127.0.0.1:{port}"
                async with aiohttp.ClientSession(trust_env=False) as health:
                    for _ in range(100):
                        self.assertIsNone(proc.poll(), "wx serve exited during startup")
                        if token.exists():
                            try:
                                async with health.get(url + "/health") as response:
                                    if response.status == 200:
                                        break
                            except aiohttp.ClientError:
                                pass
                        await asyncio.sleep(0.1)
                    else:
                        self.fail("Isolated daemon did not become ready")
                result = await asyncio.to_thread(
                    subprocess.run,
                    [
                        BINARY,
                        "--server",
                        url,
                        "--token-file",
                        str(token),
                        "--json",
                        "accounts",
                        "create",
                        "offline",
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, "Could not create offline slot")
                use_data_root(self, root)
                adapter = NativeWeChatAdapter(
                    {
                        "id": "demo",
                        "account_id": "offline",
                        "server_url": bridge_client.LOCAL_BRIDGE,
                        "token_file": str(token),
                        "allowed_groups": [],
                    },
                    {},
                    asyncio.Queue(),
                )
                headers = {"Authorization": "Bearer " + token.read_text().strip()}
                with patch.object(bridge_client, "LOCAL_BRIDGE", url):
                    async with aiohttp.ClientSession(
                        headers=headers, trust_env=False
                    ) as client:
                        adapter.account.http = client
                        await adapter.account.check_version()
                        status = await adapter.account.request("GET", "/v1/status")
                        self.assertEqual(
                            adapter.account.modern,
                            int(status["version"]["version"].split(".")[0]) >= 4,
                        )
                        account = await adapter.account.request("GET", "")
                        self.assertEqual(account["id"], "offline")
                        self.assertFalse(account["authenticated"])
                        self.assertIsInstance(
                            (await adapter.event_page())["items"], list
                        )
                        with self.assertRaises(bridge_client.BridgeHTTPError) as error:
                            await adapter.account.request(
                                "GET", "/messages/not-a-real-message"
                            )
                        self.assertTrue(error.exception.code)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)
