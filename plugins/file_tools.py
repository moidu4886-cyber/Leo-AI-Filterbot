# file_tools.py — Auto-rename + Custom Thumbnail  (mn-bots)
#
# FEATURES:
#   1. Auto-rename: strips junk from filenames
#      → output: "MovieName Language Year.ext"  (clean, readable)
#   2. Custom thumbnail: admin sets a photo; it replaces the file's thumb
#      → /setthumb  — reply to a photo to set the global thumbnail
#      → /delthumb  — remove custom thumbnail
#      → /viewthumb — see current thumbnail
#
# HOW RENAMING WORKS:
#   Input:  "Minnal.Murali.2021.Malayalam.1080p.HDRip.x264.ESubs-MNB[TGx].mkv"
#   Output: "Minnal Murali Malayalam 2021 1080p.mkv"
#
# The renamed file is sent as a new document (with custom thumb if set),
# THEN the original cached-media is NOT used — we download → rename → reupload.
# This is the only way Telegram allows custom filename + custom thumbnail.

import re
import os
import logging
import asyncio
import tempfile
import aiohttp
import aiofiles

from pyrogram import Client, filters
from pyrogram.types import Message

from info import ADMINS, AUTO_RENAME_FILES, CUSTOM_THUMBNAIL

logger = logging.getLogger(__name__)

# ── Persistent thumb store (in-memory + simple file backup) ──────────────────
_THUMB_FILE = "/tmp/shobana_custom_thumb.txt"
_current_thumb: str | None = CUSTOM_THUMBNAIL or None

def _load_thumb():
    global _current_thumb
    if _current_thumb:
        return
    try:
        if os.path.exists(_THUMB_FILE):
            with open(_THUMB_FILE) as f:
                val = f.read().strip()
                if val:
                    _current_thumb = val
    except Exception:
        pass

def _save_thumb(value: str | None):
    global _current_thumb
    _current_thumb = value
    try:
        with open(_THUMB_FILE, "w") as f:
            f.write(value or "")
    except Exception:
        pass

_load_thumb()


def get_custom_thumb() -> str | None:
    return _current_thumb


# ── Filename cleaner ──────────────────────────────────────────────────────────

# Quality tokens we want to KEEP in the output name
_QUALITY_RE = re.compile(
    r'\b(4k|2160p|1080p|720p|480p|360p|hdrip|bluray|blu-ray|webrip|web-dl|'
    r'webdl|hdtv|dvdrip|dvd|hd|fhd|uhd)\b',
    re.IGNORECASE,
)

# Language tokens we want to KEEP
_LANG_RE = re.compile(
    r'\b(hindi|english|tamil|telugu|malayalam|kannada|bengali|marathi|punjabi|'
    r'dual\s*audio|multi\s*audio|dubbed)\b',
    re.IGNORECASE,
)

# Year tokens
_YEAR_RE = re.compile(r'\b(19|20)\d{2}\b')

# Junk patterns to STRIP (links, tags, group names, encoding info, etc.)
_JUNK_RE = re.compile(
    r'(@\S+|https?://\S+|www\.\S+|'           # links / @tags
    r'\[.*?\]|\{.*?\}|'                         # [brackets] {braces}
    r'\b(x264|x265|hevc|avc|aac|dts|dd5\.1|'
    r'esubs?|subs?|subtitles?|extended|proper|'
    r'repack|remux|retail|hq|lq|mkv|mp4|avi|'
    r'mov|wmv|flv|ts|m2ts|extras?|sample|'
    r'yts|yify|rarbg|mkvcage|tgx|mntg|mnbots?|'
    r'shaanig|movies?|films?|series|season|'
    r'episode|s\d{2}e\d{2}|s\d{2}|e\d{2}|'
    r'part\s*\d+|vol\s*\d+|v\d+)\b)',
    re.IGNORECASE,
)

# Separators to normalise
_SEP_RE = re.compile(r'[\.\-_+]')


def clean_filename(raw_name: str) -> str:
    """
    Strip junk from a raw media filename and return a clean display name.
    Output format: "Movie Title Language Year Quality.ext"
    """
    base, ext = os.path.splitext(raw_name)
    ext = ext.lstrip(".").lower()

    languages = list(dict.fromkeys(
        m.group(0).strip().title() for m in _LANG_RE.finditer(base)
    ))
    # Prefer resolution tokens (480p/720p/1080p/4k) over source type (hdrip/bluray)
    raw_quals = [m.group(0).strip().upper() for m in _QUALITY_RE.finditer(base)]
    res_quals = [q for q in raw_quals if re.match(r'^\d{3,4}P$|^4K$|^UHD$|^FHD$', q)]
    qualities = res_quals if res_quals else raw_quals[:1]
    years = list(dict.fromkeys(m.group(0) for m in _YEAR_RE.finditer(base)))

    title = _JUNK_RE.sub(" ", base)
    title = _SEP_RE.sub(" ", title)
    title = _YEAR_RE.sub(" ", title)
    title = _LANG_RE.sub(" ", title)
    title = _QUALITY_RE.sub(" ", title)

    # Keep single digits that are part of movie numbering (e.g. "Chapter 2")
    title = " ".join(
        w.capitalize() for w in title.split()
        if w and (len(w) > 1 or w.isdigit())
    )
    if not title.strip():
        title = "Movie"

    parts = [title.strip()]
    if languages: parts.append(languages[0])
    if years:     parts.append(years[0])
    if qualities: parts.append(qualities[0])

    clean = " ".join(parts)
    allowed_exts = {"mkv", "mp4", "avi", "mov", "wmv", "flv", "ts", "m4v", "zip", "rar"}
    out_ext = ext if ext in allowed_exts else (ext or "mkv")
    return f"{clean}.{out_ext}"


# ── Download + reupload with custom thumb ────────────────────────────────────

async def _download_thumb(url_or_id: str, client: Client) -> str | None:
    """Download thumbnail and return local path, or None on failure."""
    tmp = tempfile.mktemp(suffix=".jpg")
    try:
        if url_or_id.startswith("http"):
            async with aiohttp.ClientSession() as s:
                async with s.get(url_or_id, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status == 200:
                        async with aiofiles.open(tmp, "wb") as f:
                            await f.write(await r.read())
                        return tmp
        else:
            # It's a file_id
            return await client.download_media(url_or_id, file_name=tmp)
    except Exception as e:
        logger.warning("Thumb download failed: %s", e)
    return None


async def send_file_renamed(
    client: Client,
    chat_id: int,
    file_id: str,
    raw_filename: str,
    caption: str = "",
    protect_content: bool = False,
) -> bool:
    """
    Download the file, rename it, optionally apply custom thumbnail, reupload.
    Returns True on success, False on failure (caller should fallback to send_cached_media).

    NOTE: This is only used for video/document files. For audio, we skip thumb.
    """
    if not AUTO_RENAME_FILES:
        return False

    clean_name = clean_filename(raw_filename)
    thumb_path = None
    dl_path = None

    try:
        # Download file
        dl_path = await client.download_media(file_id)
        if not dl_path or not os.path.exists(dl_path):
            return False

        # Rename the local file
        directory = os.path.dirname(dl_path)
        new_path = os.path.join(directory, clean_name)
        os.rename(dl_path, new_path)
        dl_path = new_path

        # Get custom thumbnail
        thumb = get_custom_thumb()
        if thumb:
            thumb_path = await _download_thumb(thumb, client)

        # Determine file type by extension
        _, ext = os.path.splitext(clean_name)
        ext = ext.lstrip(".").lower()
        video_exts = {"mkv", "mp4", "avi", "mov", "wmv", "flv", "ts", "m4v"}

        if ext in video_exts:
            await client.send_video(
                chat_id=chat_id,
                video=dl_path,
                caption=caption,
                thumb=thumb_path,
                file_name=clean_name,
                protect_content=protect_content,
                supports_streaming=True,
            )
        else:
            await client.send_document(
                chat_id=chat_id,
                document=dl_path,
                caption=caption,
                thumb=thumb_path,
                file_name=clean_name,
                protect_content=protect_content,
            )
        return True

    except Exception as e:
        logger.exception("send_file_renamed failed: %s", e)
        return False
    finally:
        for path in [dl_path, thumb_path]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


# ── Admin commands: /setthumb /delthumb /viewthumb ────────────────────────────

@Client.on_message(filters.command("setthumb") & filters.user(ADMINS))
async def cmd_setthumb(client: Client, message: Message):
    """Reply to a photo with /setthumb to set global custom thumbnail."""
    photo = None

    if message.reply_to_message:
        reply = message.reply_to_message
        if reply.photo:
            photo = reply.photo.file_id
        elif reply.document and reply.document.mime_type and "image" in reply.document.mime_type:
            photo = reply.document.file_id

    if not photo:
        return await message.reply_text(
            "❌ Please **reply to a photo** with `/setthumb` to set it as the custom thumbnail.\n\n"
            "This thumbnail will be applied to all files sent to users.",
            quote=True,
        )

    _save_thumb(photo)
    await message.reply_text(
        "✅ **Custom thumbnail set!**\n\n"
        "All files sent to users will now use this thumbnail.\n"
        "Use `/delthumb` to remove it.",
        quote=True,
    )


@Client.on_message(filters.command("delthumb") & filters.user(ADMINS))
async def cmd_delthumb(client: Client, message: Message):
    """Remove the custom thumbnail."""
    if not get_custom_thumb():
        return await message.reply_text("ℹ️ No custom thumbnail is currently set.", quote=True)
    _save_thumb(None)
    await message.reply_text("✅ Custom thumbnail removed. Files will use default thumbnails.", quote=True)


@Client.on_message(filters.command("viewthumb") & filters.user(ADMINS))
async def cmd_viewthumb(client: Client, message: Message):
    """Show the current custom thumbnail."""
    thumb = get_custom_thumb()
    if not thumb:
        return await message.reply_text("ℹ️ No custom thumbnail is set. Use /setthumb to add one.", quote=True)
    try:
        await client.send_photo(
            chat_id=message.chat.id,
            photo=thumb,
            caption="🖼 **Current custom thumbnail**\n\nUse `/delthumb` to remove it.",
        )
    except Exception as e:
        await message.reply_text(f"⚠️ Could not display thumbnail: {e}\n\nFile ID: `{thumb}`", quote=True)


@Client.on_message(filters.command("renametest") & filters.user(ADMINS))
async def cmd_renametest(client: Client, message: Message):
    """Test the filename cleaner: /renametest <filename>"""
    if len(message.command) < 2:
        return await message.reply_text("Usage: `/renametest <filename>`", quote=True)
    raw = " ".join(message.command[1:])
    cleaned = clean_filename(raw)
    await message.reply_text(
        f"**Input:**  `{raw}`\n**Output:** `{cleaned}`",
        quote=True,
    )
