# SPDX-License-Identifier: GPL-3.0-or-later
"""Shows a notice when someone else's message has one of your keywords, or is from someone you listed."""

import re
from collections import deque

import blocked_people
import oncord_guilds
from oncord_api import ONCORD_USER_ID, config, define_settings, known_user, messages_in, my_id, notify, save_config, who

NAME = "KeywordNotify"
DESCRIPTION = "Tells you when someone writes one of your keywords"
SETUP = "add your keywords in its settings"
CATEGORY = "Chat"
RESTART_NEEDED = False

SETTINGS = define_settings(
    NAME,
    {
        "words": {
            "type": "string",
            "label": "Keywords",
            "description": "The words to look for, separated by commas",
            "default": "",
        },
        "people": {
            "type": "string",
            "label": "People",
            "description": "User IDs or usernames whose every message notifies you, separated by commas",
            "default": "",
        },
        "highlight": {
            "type": "bool",
            "label": "Mark as a mention",
            "description": "Highlights those messages and lets Discord notify you, instead of oncord's notice. Only on this PC",
            "default": True,
        },
    },
)


def keywords():
    cfg = config(NAME)
    old = cfg.get("keywords")
    if isinstance(old, list):
        del cfg["keywords"]
        words = [k.strip() for k in old if isinstance(k, str)] + split(SETTINGS.store.words)
        cfg["words"] = ", ".join(dict.fromkeys(filter(None, words)))
        save_config(NAME, cfg)
    return split(SETTINGS.store.words)


def split(text):
    return [w.strip() for w in text.split(",") if w.strip()]


def place(msg):
    """Where it was written: " in #general, Some Server", or "" (a DM, or not seen yet)."""
    names = [oncord_guilds.channel_name(str(msg.get("channel_id"))), oncord_guilds.guild_name(str(msg.get("guild_id")))]
    return f" in #{names[0]}, {names[1]}" if msg.get("guild_id") and all(names) else ""


def hits(text, words):
    return [w for w in words if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.I)]


def listed(author):
    """By id or username, never by display name, which anyone can copy."""
    people = {p.lstrip("@").lower() for p in split(SETTINGS.store.people)}
    return bool(people & {str(author.get(key) or "").lower() for key in ("id", "username")})


marked = deque(maxlen=500)  # ids, so that edits and reloaded history keep the highlight


def mark(msg):
    """Adds you to the mentions of this PC's copy. True if it changed."""
    me = known_user(my_id())
    mentions = msg.get("mentions") or []
    if not me or any(str(u.get("id")) == str(my_id()) for u in mentions):
        return False
    msg["mentions"] = [*mentions, me]
    return True


def on_response(req, data):
    changed = [mark(m) for m in messages_in(data=data, path=req.oncord_path) if m.get("id") in marked]
    return any(changed)


EVENTS = ("MESSAGE_CREATE", "MESSAGE_UPDATE")


def on_dispatch(event, data):
    if event not in EVENTS or not isinstance(data, dict):
        return False
    if event == "MESSAGE_UPDATE":
        return data.get("id") in marked and "mentions" in data and mark(data)
    author = data.get("author") or {}
    if author.get("id") in (my_id(), ONCORD_USER_ID) or author.get("bot") or blocked_people.wrote(data):
        return False
    found = hits(data.get("content") or "", keywords())
    if found or listed(author):
        if SETTINGS.store.highlight and mark(data):
            marked.append(data.get("id"))
            return True
        text = (data.get("content") or "").replace("\n", " ")
        if len(text) > 300:
            text = text[:300] + "…"
        said = " " + ", ".join(found) if found else ""
        notify(f"{who(author)} wrote{said}{place(data)}: {text}")
    return False
