# SPDX-License-Identifier: GPL-3.0-or-later
"""Shows a notice when someone else's message has one of your keywords, or is from someone you listed."""

import os
import re
import subprocess
import threading
from collections import deque

import blocked_people
import oncord_guilds
from desktop import desktop_notify
from oncord_api import ONCORD_USER_ID, config, define_settings, known_user, messages_in, my_id, notify, save_config, who
from plugin_tools import Budget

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
            "description": "Highlights those messages, as if they mentioned you. Only on this PC",
            "default": False,
        },
        "desktop": {
            "type": "bool",
            "label": "System notification",
            "description": "Shows a notification of your system instead of one inside Discord",
            "default": False,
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


toasts = Budget(5, 30.0)  # a busy person must not flood the desktop
# A toast in the shape of Discord's own. Everything comes in as environment variables, so nothing can be injected
TOAST = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime]
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast activationType="protocol"><visual><binding template="ToastGeneric"/></visual></toast>')
$x.DocumentElement.SetAttribute('launch', $env:KN_LINK)
$binding = $x.GetElementsByTagName('binding').Item(0)
foreach ($line in $env:KN_HEAD, $env:KN_TITLE, $env:KN_TEXT) {
    if (-not $line) { continue }
    $t = $x.CreateElement('text')
    [void]$t.AppendChild($x.CreateTextNode($line))
    [void]$binding.AppendChild($t)
}
if ($env:KN_AVATAR) {
    try {
        $file = Join-Path $env:TEMP ('oncord-avatar-' + $env:KN_USER + '.png')
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri $env:KN_AVATAR -OutFile $file
        $image = $x.CreateElement('image')
        $image.SetAttribute('placement', 'appLogoOverride')
        $image.SetAttribute('hint-crop', 'circle')
        $image.SetAttribute('src', $file)
        [void]$binding.AppendChild($image)
    } catch {}
}
if ($env:KN_IMAGE) {
    try {
        $file = Join-Path $env:TEMP ('oncord-image-' + $env:KN_USER + $env:KN_IMAGE_TYPE)
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri $env:KN_IMAGE -OutFile $file
        $image = $x.CreateElement('image')
        $image.SetAttribute('src', $file)
        [void]$binding.AppendChild($image)
    } catch {}
}
$app = (Get-StartApps -Name 'Discord*' | Select-Object -First 1).AppID
if (-not $app) { $app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe' }
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($x))
"""


def look_up(data):
    """Asks Discord for the names not seen yet. It blocks, so never on the gateway thread."""
    if not data.get("guild_id"):
        return
    channel = oncord_guilds.channel(data.get("channel_id"), ask=True) or {}
    if channel.get("parent_id"):
        oncord_guilds.channel(channel["parent_id"], ask=True)
    oncord_guilds.guild_name(data.get("guild_id"), ask=True)


def show(data):
    look_up(data)
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST],
        env=dict(os.environ, **card(data)),
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


# What Windows can draw, and the extension of the copy. A webp is asked for as png
PICTURES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".png"}


def picture_of(files):
    """(address, extension) of a small copy of the first picture that isn't a spoiler, or ("", "")."""
    for f in files:
        kind, address = f.get("content_type"), str(f.get("proxy_url") or "")
        spoiler = str(f.get("filename")).startswith("SPOILER_") or int(f.get("flags") or 0) & 8
        if kind in PICTURES and not spoiler and address.startswith("https://media.discordapp.net/"):
            wide, high = f.get("width") or 0, f.get("height") or 0
            if wide > 728 or high > 360:
                scale = min(728 / wide, 360 / high) if wide and high else 0
                if scale:
                    address += f"&width={max(1, int(wide * scale))}&height={max(1, int(high * scale))}"
            if kind == "image/webp":
                address += "&format=png"
            return address, PICTURES[kind]
    return "", ""


def body(data):
    """The text, or what was sent instead of one."""
    files = [str(f.get("filename")) for f in data.get("attachments") or []]
    stickers = [str(s.get("name")) for s in data.get("sticker_items") or []]
    names = ", ".join("spoiler" if n.startswith("SPOILER_") else n for n in files + stickers)
    return "\n".join(part for part in (str(data.get("content") or ""), names) if part)[:200]


def card(data):
    """What the toast shows and opens."""
    author = data.get("author") or {}
    name = (data.get("member") or {}).get("nick") or who(author)
    cid, gid = str(data.get("channel_id")), data.get("guild_id")
    head, title = "", name
    channel = oncord_guilds.channel_name(cid)
    if gid and channel:
        head = f"{oncord_guilds.guild_name(str(gid)) or ''} #{channel}".strip()
        parent = (oncord_guilds.channels.get(cid) or {}).get("parent_id")
        category = parent and oncord_guilds.channel_name(parent)
        title = f"{name} (#{channel}, {category})" if category else f"{name} (#{channel})"
    user, avatar = str(author.get("id")), str(author.get("avatar"))
    picture = ""
    if user.isdigit() and re.fullmatch(r"(a_)?[0-9a-f]+", avatar):
        picture = f"https://cdn.discordapp.com/avatars/{user}/{avatar}.png?size=128"
    image, extension = picture_of(data.get("attachments") or [])
    return {
        "KN_IMAGE": image,
        "KN_IMAGE_TYPE": extension,
        "KN_HEAD": head,
        "KN_TITLE": title,
        "KN_TEXT": body(data),
        "KN_LINK": f"discord://-/channels/{gid or '@me'}/{cid}/{data.get('id')}",
        "KN_AVATAR": picture,
        "KN_USER": user if user.isdigit() else "0",
    }


def toast(notice, data):
    """On Windows, one in Discord's name that opens the message when clicked. Elsewhere, oncord's own."""
    if os.name != "nt":
        desktop_notify(notice)
        return
    threading.Thread(target=show, args=(dict(data),), daemon=True).start()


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
        changed = bool(SETTINGS.store.highlight) and mark(data)
        if changed:
            marked.append(data.get("id"))
        text = (data.get("content") or "").replace("\n", " ")
        if len(text) > 300:
            text = text[:300] + "…"
        said = " " + ", ".join(found) if found else ""
        notice = f"{who(author)} wrote{said}{place(data)}: {text}"
        if not SETTINGS.store.desktop:
            notify(notice)
        elif toasts.take():
            toast(notice, data)
        return changed
    return False
