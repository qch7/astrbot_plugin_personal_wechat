# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 qch7
"""Live counters and recent log lines, written by the plugin, read by the panel."""

import collections
import time
from datetime import datetime

from astrbot.api import logger

PLUGIN_NAME = "astrbot_plugin_personal_wechat"
LOG_CAPACITY = 500


class PlatformRuntime:
    """Live counters one adapter instance reports for the panel."""

    def __init__(self):
        self.adapter = None
        self.started_at = None
        self.received_total = 0
        self.sent_total = 0
        self.day = None
        self.received_today = 0
        self.sent_today = 0
        self.last_received_at = None
        self.last_sent_at = None
        self.last_poll_at = None
        self.last_error = None
        self.last_error_at = None

    def _roll_day(self):
        today = datetime.now().date().isoformat()
        if self.day != today:
            self.day = today
            self.received_today = 0
            self.sent_today = 0

    def snapshot(self):
        self._roll_day()
        return {
            "running": self.adapter is not None,
            "startedAt": self.started_at,
            "receivedTotal": self.received_total,
            "sentTotal": self.sent_total,
            "receivedToday": self.received_today,
            "sentToday": self.sent_today,
            "lastReceivedAt": self.last_received_at,
            "lastSentAt": self.last_sent_at,
            "lastPollAt": self.last_poll_at,
            "lastError": self.last_error,
            "lastErrorAt": self.last_error_at,
        }


RUNTIME = {}


def runtime(platform_id):
    return RUNTIME.setdefault(str(platform_id or ""), PlatformRuntime())


def register_adapter(platform_id, adapter):
    entry = runtime(platform_id)
    entry.adapter = adapter
    entry.started_at = time.time()


def unregister_adapter(platform_id, adapter):
    entry = runtime(platform_id)
    if entry.adapter is adapter:
        entry.adapter = None


def note_poll(platform_id):
    runtime(platform_id).last_poll_at = time.time()


def note_received(platform_id):
    entry = runtime(platform_id)
    entry._roll_day()
    entry.received_total += 1
    entry.received_today += 1
    entry.last_received_at = time.time()


def note_sent(platform_id):
    entry = runtime(platform_id)
    entry._roll_day()
    entry.sent_total += 1
    entry.sent_today += 1
    entry.last_sent_at = time.time()


def note_error(platform_id, text):
    entry = runtime(platform_id)
    entry.last_error = str(text)[:300]
    entry.last_error_at = time.time()


class LogBuffer:
    """In-memory ring of this plugin's recent log records.

    Attached to AstrBot's plugin logger, which only needs `level` and `handle()`.
    """

    level = 20  # INFO

    def __init__(self, capacity=LOG_CAPACITY):
        self.records = collections.deque(maxlen=capacity)
        self.seq = 0
        self.detach_from_logger = None

    def handle(self, record):
        # AstrBot falls back to its shared logger while it cannot tell which
        # plugin is logging; keep only this plugin's lines.
        if not record.name.endswith(PLUGIN_NAME) and PLUGIN_NAME not in (
            record.pathname or ""
        ):
            return
        try:
            text = record.getMessage()
        except Exception:  # malformed format args must not break logging
            text = str(record.msg)
        self.seq += 1
        self.records.append(
            {
                "seq": self.seq,
                "time": record.created,
                "level": record.levelname,
                "message": text[:2000],
            }
        )

    def since(self, after):
        return [item for item in self.records if item["seq"] > after]

    def attach(self):
        self.detach()
        logger.addHandler(self)
        # Bound to the logger resolved now, so detach() reaches the same one.
        self.detach_from_logger = logger.removeHandler

    def detach(self):
        if self.detach_from_logger:
            self.detach_from_logger(self)
            self.detach_from_logger = None
