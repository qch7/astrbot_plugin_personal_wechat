# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Recognize AstrBot scheduled-task events and clean up their results."""

import re

from astrbot.api import logger
from astrbot.api.event import MessageChain

from . import astrbot_compat as compat

CRON_DELIVERED_EXTRA = "native_wechat_cron_delivered"
CRON_ATTEMPT_EXTRA = "native_wechat_cron_attempted"


def wakeup_session(event):
    if (
        getattr(event, "event_kind", None) == "agent_wakeup"
        and getattr(event, "source", None) == "cron"
        and event.get_platform_name() == compat.PLATFORM_TYPE
    ):
        return event.unified_msg_origin
    return None


def current_event(session):
    """Match legacy cron events and 4.30 wakeups by their exact target."""
    try:
        from astrbot.core.platform.astr_message_event import current_message_event
    except ImportError:
        return None
    event = current_message_event.get()
    if event is None:
        return None
    if event.get_platform_name() == "cron":
        target = (event.get_extra("cron_payload") or {}).get("session")
    else:
        target = wakeup_session(event)
    return event if target == session else None


async def cron_creator(event):
    """Fetch a live task only. A one-shot job can be gone before its turn runs."""
    if not wakeup_session(event):
        return (event.get_extra("cron_payload") or {}).get("sender_id")
    job_id = getattr(event, "source_id", None)
    if not job_id:
        return None
    try:
        job = await event.context_obj.cron_manager.db.get_cron_job(job_id)
        payload = job.payload if job else None
        if (
            payload
            and payload.get("session") == event.unified_msg_origin
            and payload.get("origin", "tool") == "tool"
        ):
            return payload.get("sender_id")
    except Exception as exc:
        logger.warning("WeChat reminder creator unavailable (%s)", type(exc).__name__)
    return None


# Status remarks models append to scheduled results, e.g. "（任务完成，提醒已送达。）".
CRON_STATUS_NOTE = re.compile(
    r"[（(][^（）()]*(?:任务完成|已送达|已发送|已提醒|提醒已|已完成)[^（）()]*[）)]"
)


def cron_result_text(text):
    """The part of a scheduled task's final answer meant for the group."""
    text = CRON_STATUS_NOTE.sub("", text or "").strip()
    if re.fullmatch(r"task complete[.!。！]?", text, flags=re.I):
        return ""
    return text


async def deliver_result(context, event, resp, session):
    """Send a finished task's answer when the model did not send it itself."""
    if event.get_extra(CRON_DELIVERED_EXTRA) or event.get_extra(CRON_ATTEMPT_EXTRA):
        return
    parts = session.split(":", 2)
    if (
        len(parts) != 3
        or parts[1] not in ("GroupMessage", "FriendMessage")
        or not parts[2]
    ):
        return
    platform_id = parts[0]
    platforms = compat.enabled_platforms(context.astrbot_config_mgr.default_conf)
    if not any(p.get("id") == platform_id for p in platforms):
        return
    if resp is None or getattr(resp, "role", "assistant") != "assistant":
        return
    text = cron_result_text(getattr(resp, "completion_text", "") or "")
    if not text:
        return
    try:
        event.set_extra(CRON_ATTEMPT_EXTRA, True)
        if await context.send_message(session, MessageChain().message(text)):
            event.set_extra(CRON_DELIVERED_EXTRA, True)
    except Exception as exc:  # e.g. proactive messages disabled
        logger.error("Could not deliver scheduled WeChat message: %s", str(exc))
