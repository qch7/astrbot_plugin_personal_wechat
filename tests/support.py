"""Shared fakes and sample data for the tests."""

import os
from unittest.mock import Mock, patch

PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8cfc000000301010018dd8db40000000049454e44ae426082"
)


def use_data_root(test, root):
    """Keep one test's plugin data in its own temporary AstrBot root."""
    environment = patch.dict(os.environ, {"ASTRBOT_ROOT": str(root)})
    environment.start()
    test.addCleanup(environment.stop)


class FakeCronEvent:
    """Stand-in for AstrBot's CronMessageEvent (platform name "cron")."""

    def __init__(self, payload, platform="cron"):
        self.extras = {"cron_payload": payload}
        self.platform = platform

    def get_platform_name(self):
        return self.platform

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value


class Profile(dict):
    def __init__(self, data, path=None):
        super().__init__(data)
        self.config_path = str(path) if path else "unused"
        self.save_config = Mock()
