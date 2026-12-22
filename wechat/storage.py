# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 qch7
"""Files the plugin keeps, all under AstrBot's data/plugin_data directory."""

from pathlib import Path
from urllib.parse import quote

from astrbot.api import logger
from astrbot.api.star import StarTools

from .runtime import PLUGIN_NAME


def data_dir():
    return StarTools.get_data_dir(PLUGIN_NAME)


def state_path(platform_id):
    """The file holding one platform's event cursor and handled message IDs."""
    return data_dir() / f"{quote(str(platform_id), safe='')}-state.json"


def write_private(path, text):
    """Replace a file atomically, readable by its owner only."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.chmod(0o600)
    temporary.replace(path)


def adopt_legacy_state(path, legacy):
    """Take over the state file that versions before 0.11.1 kept elsewhere.

    Without its cursor and message IDs an upgrade could answer messages twice.
    The old file is only read, and ignored once the new one exists.
    """
    if legacy and not path.exists() and Path(legacy).is_file():
        write_private(path, Path(legacy).read_text())
        logger.info("Copied the WeChat state from %s to %s", legacy, path)
