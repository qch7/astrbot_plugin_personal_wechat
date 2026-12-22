# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 shuizhaodemumu
# Modified 2026 by qch7
"""Pure helpers for message text, outgoing segments and file names."""

import re

from astrbot.api.message_components import At, File, Image, Plain


def clean_markdown(text, strip=True):
    """Remove Markdown markup that WeChat would show literally."""
    text = re.sub(r"^```[^\n]*\n?", "", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"__(.+?)__", r"\1", text, flags=re.S)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    return text.strip() if strip else text


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def image_mime(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None, None


def safe_filename(value):
    name = re.split(r"[\\/]", value or "attachment")[-1]
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(" .")
    name = name.encode("utf-8")[:180].decode("utf-8", errors="ignore")
    return name or "attachment"


def outgoing_segments(chain, images=True):
    """Split a message chain into ordered text, image and file parts.

    Text parts are token lists of ("plain", str) and ("at", user_id), so At
    components (e.g. from send_message_to_user's mention_user) become real
    WeChat mentions.
    """
    segments, tokens = [], []

    def flush():
        if any(k == "at" or v.strip() for k, v in tokens):
            segments.append(("text", list(tokens)))
        tokens.clear()

    for part in chain:
        if isinstance(part, Plain):
            tokens.append(("plain", part.text))
        elif isinstance(part, At) and part.qq not in (None, "", "all"):
            tokens.append(("at", str(part.qq)))
        elif images and isinstance(part, Image):
            flush()
            segments.append(("image", part))
        elif isinstance(part, File):
            flush()
            segments.append(("file", part))
    flush()
    return segments
