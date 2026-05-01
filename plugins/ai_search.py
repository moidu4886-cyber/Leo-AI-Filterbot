# ai_search.py — Advanced AI SpellCheck  (mn-bots)
#
# EXACT BEHAVIOR:
#
#   User types anything → DB search → ZERO results →
#     AI asked: "what movie does user mean?" (spelling fix OR descriptive)
#     AI returns candidate names like: Theri, Kaththi, Jilla (for "vijay police movie")
#     Bot shows clickable buttons — one per candidate
#     User taps → DB searched for that name → files shown OR "not in database"
#
# ZERO hallucination: AI only suggests names, DB is always the source of files.
# Old IMDB spell-check is 100% replaced. advantage_spell_chok is dead code.

import asyncio
import logging
import re

from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from info import AI_SEARCH_ENABLED
from ai_client import ai_call
from database.ia_filterdb import get_search_results
from database.search_logs_db import log_search

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# ─────────────────────────────────────────────────────────────────────────────
# AI SYSTEM PROMPT  — Name Suggester Only
# AI must return candidate movie names. Nothing else.
# ─────────────────────────────────────────────────────────────────────────────
_SUGGEST_SYSTEM = """You are a movie-title resolver for a Telegram movie database bot.

The user typed a search query. Your ONLY job is to figure out which real movie or
TV show titles the user is most likely looking for.

HANDLE THESE CASES:
1. Spelling mistakes    — "avenjers" → Avengers, "kgf2" → KGF Chapter 2
2. Abbreviations        — "kgf2" → KGF Chapter 2, "rrrr" → RRR
3. Descriptive queries  — "vijay police movie" → Theri, Kaththi, Jilla
4. Actor + genre        — "tovino superhero movie" → Minnal Murali
5. Vague genre queries  — "mohanlal gangster film" → Drishyam, Lucifer, Big Brother
6. Random/gibberish     — return empty candidates list

RULES:
- Return up to 6 candidates, ranked by likelihood
- Include year when you know it
- Include the language
- If the query is complete gibberish with no possible movie interpretation, return empty list
- Output ONLY valid JSON. No markdown, no explanation, nothing else.

OUTPUT FORMAT:
{
  "candidates": [
    {"title": "Theri",         "year": "2016", "language": "Tamil"},
    {"title": "Kaththi",       "year": "2014", "language": "Tamil"},
    {"title": "Jilla",         "year": "2014", "language": "Tamil"}
  ]
}

For gibberish like "Sjsjdidij" or "asdfgh":
{"candidates": []}

EXAMPLES:
  "vijay police movie"      → Theri (2016), Kaththi (2014), Jilla (2014)
  "tovino superhero movie"  → Minnal Murali (2021)
  "kgf2"                    → KGF Chapter 2 (2022)
  "avenjers endgame"        → Avengers: Endgame (2019)
  "mohanlal gangster"       → Drishyam (2013), Lucifer (2019), Big Brother (2020)
  "suriya time travel"      → 24 (2016)
  "prithviraj spy movie"    → RAW: Romeo Akbar Walter, Agent Sai Srinivasa
  "fahadh faasil thriller"  → Trance, C U Soon, Joji, Malik"""

# ─────────────────────────────────────────────────────────────────────────────
# In-memory store:  store_key → list of candidate dicts
# store_key = "chatid_msgid"  (no colon so it works in callback_data split)
# ─────────────────────────────────────────────────────────────────────────────
AI_CANDIDATES: dict[str, list[dict]] = {}


# ─────────────────────────────────────────────────────────────────────────────
# Core: ask AI for candidate names
# ─────────────────────────────────────────────────────────────────────────────
async def ai_get_candidates(query: str) -> list[dict]:
    """
    Call AI with the user's query.
    Returns list of {title, year, language} dicts (max 6), or [].
    """
    result = await ai_call(_SUGGEST_SYSTEM, f'User query: "{query}"')
    if not isinstance(result, dict):
        logger.warning("AI returned non-dict for %r: %r", query, result)
        return []
    raw = result.get("candidates", [])
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        title = str(c.get("title", "")).strip()
        if title:
            out.append({
                "title":    title,
                "year":     str(c.get("year",     "") or "").strip(),
                "language": str(c.get("language", "") or "").strip(),
            })
    return out[:6]


# ─────────────────────────────────────────────────────────────────────────────
# Main function called from pm_filter.py when DB returns 0 results
# ─────────────────────────────────────────────────────────────────────────────
async def ai_smart_search(client, msg: Message, original_query: str) -> bool:
    """
    1. Show "AI Search — analysing…" message
    2. Ask AI for candidate movie names
    3. Show buttons (one per candidate)
    4. User taps → aisel_callback handles DB search
    5. Return True always if AI is enabled (we showed something)
    """
    if not AI_SEARCH_ENABLED:
        return False

    thinking = await msg.reply_text("🤖 **AI Search** — understanding your query…")

    try:
        candidates = await ai_get_candidates(original_query)

        # No candidates = gibberish query
        if not candidates:
            await thinking.edit_text(
                "🤖 **AI Search**\n\n"
                f"❓ Could not understand: `{original_query}`\n\n"
                "Try searching with the correct movie name.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✘ Close", callback_data="aiclose")
                ]])
            )
            await asyncio.sleep(60)
            try: await thinking.delete()
            except Exception: pass
            return True  # We handled it — don't run old spell check

        # Store with key = "chatid_msgid"
        store_key = f"{msg.chat.id}_{msg.id}"
        AI_CANDIDATES[store_key] = candidates

        # Build one button per candidate
        btn = []
        for i, c in enumerate(candidates):
            label = f"🎬 {c['title']}"
            if c.get("year"):     label += f"  ({c['year']})"
            if c.get("language"): label += f"  • {c['language']}"
            btn.append([InlineKeyboardButton(
                label,
                callback_data=f"aisel_{store_key}_{i}"
            )])
        btn.append([InlineKeyboardButton("✘ Close", callback_data="aiclose")])

        await thinking.edit_text(
            f"🤖 **AI Search**\n\n"
            f"You searched: `{original_query}`\n\n"
            "**Did you mean one of these?**\n"
            "Tap a title to search in the database 👇",
            reply_markup=InlineKeyboardMarkup(btn)
        )

        # Auto-delete after 3 min
        await asyncio.sleep(180)
        try: await thinking.delete()
        except Exception: pass
        AI_CANDIDATES.pop(store_key, None)
        return True

    except Exception as exc:
        logger.exception("ai_smart_search crashed: %s", exc)
        try: await thinking.delete()
        except Exception: pass
        return True  # Still return True — don't fall back to old spell check


# ─────────────────────────────────────────────────────────────────────────────
# Callback: user tapped a candidate button
# ─────────────────────────────────────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^aisel_"))
async def aisel_callback(bot, query):
    """
    User tapped an AI candidate button.
    Parse the store_key + index, search DB, show results or "not found".
    callback_data format: "aisel_{chatid}_{msgid}_{index}"
    """
    data = query.data  # e.g. "aisel_-1001234567890_12345_2"

    try:
        # Split from right so chatid (which has a minus) stays intact
        # format: aisel_CHATID_MSGID_IDX
        parts = data.split("_")
        # parts[0] = "aisel"
        # parts[1] = chatid (may start with -)
        # parts[2] = msgid
        # parts[3] = idx
        idx = int(parts[-1])
        msg_id = parts[-2]
        chat_id_str = "_".join(parts[1:-2])
        store_key = f"{chat_id_str}_{msg_id}"
    except (ValueError, IndexError) as e:
        logger.warning("aisel_callback parse error: %s | data=%s", e, data)
        await query.answer("Something went wrong. Please search again.", show_alert=True)
        return

    candidates = AI_CANDIDATES.get(store_key)
    if not candidates:
        await query.answer(
            "⏰ This search expired. Please type your query again.",
            show_alert=True
        )
        try: await query.message.delete()
        except Exception: pass
        return

    if idx >= len(candidates):
        await query.answer("Invalid selection.", show_alert=True)
        return

    candidate  = candidates[idx]
    movie_name = candidate["title"]

    await query.answer(f"🔍 Searching for: {movie_name}", show_alert=False)

    # Save the original message chat_id before deleting the AI message
    chat_id = query.message.chat.id
    user_id = query.from_user.id if query.from_user else 0

    # Delete the AI suggestion message
    try: await query.message.delete()
    except Exception: pass

    # ── Search DB ────────────────────────────────────────────────────────────
    files, offset, total = await get_search_results(
        movie_name.lower(), offset=0, filter=True
    )

    # Retry without year if no result (e.g. "KGF Chapter 2 (2022)" → "KGF Chapter 2")
    if not files:
        clean = re.sub(r"\s*\(?\d{4}\)?$", "", movie_name).strip()
        if clean and clean.lower() != movie_name.lower():
            files, offset, total = await get_search_results(
                clean.lower(), offset=0, filter=True
            )
            if files:
                movie_name = clean  # use cleaner name for display

    # ── Show results ─────────────────────────────────────────────────────────
    if files:
        await log_search(user_id, chat_id, movie_name, result_found=True)
        # Send to chat directly — spoll path in auto_filter
        from plugins.pm_filter import auto_filter
        # Create a fake message-like anchor using the callback's message
        # The spoll branch of auto_filter uses msg.message.chat.id and
        # msg.message.reply_to_message — we pass the callback query directly
        await auto_filter(bot, query, spoll=(movie_name, files, offset, total))
    else:
        await log_search(user_id, chat_id, movie_name, result_found=False)
        reqst_gle = movie_name.replace(" ", "+")
        not_found_msg = await bot.send_message(
            chat_id=chat_id,
            text=(
                f"❌ **{movie_name}**\n\n"
                "This movie/show is **not available** in our database yet.\n\n"
                "_Request the admin to add it, or try another title._"
            ),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🔍 Search on Google",
                    url=f"https://www.google.com/search?q={reqst_gle}+full+movie+telegram"
                )
            ]])
        )
        await asyncio.sleep(60)
        try: await not_found_msg.delete()
        except Exception: pass


# ─────────────────────────────────────────────────────────────────────────────
# Close button callback
# ─────────────────────────────────────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^aiclose$"))
async def aiclose_callback(bot, query):
    try: await query.message.delete()
    except Exception: pass
    await query.answer()


# ─────────────────────────────────────────────────────────────────────────────
# Legacy: old "aisearch#" buttons still floating in chats
# ─────────────────────────────────────────────────────────────────────────────
@Client.on_callback_query(filters.regex(r"^aisearch#"))
async def aisearch_legacy(bot, query):
    payload = query.data.split("#", 1)[1]
    if payload == "close":
        try: await query.message.delete()
        except Exception: pass
        await query.answer()
        return
    movie_name = payload.strip()
    await query.answer(f"🔍 {movie_name}", show_alert=False)
    files, offset, total = await get_search_results(movie_name.lower(), offset=0, filter=True)
    if not files:
        await query.answer(f"😔 '{movie_name}' not in database.", show_alert=True)
        return
    from plugins.pm_filter import auto_filter
    await auto_filter(bot, query, spoll=(movie_name, files, offset, total))


# ─────────────────────────────────────────────────────────────────────────────
# /aisearch command — explicit AI search
# ─────────────────────────────────────────────────────────────────────────────
@Client.on_message(filters.command("aisearch"))
async def aisearch_command(client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text(
            "**Usage:** `/aisearch <query>`\n\n"
            "**Examples:**\n"
            "• `/aisearch vijay police movie`\n"
            "• `/aisearch tovino superhero film`\n"
            "• `/aisearch kgf2 hindi`\n"
            "• `/aisearch avenjers endgame`\n\n"
            "_Tip: Just type the movie name normally in the group — "
            "AI runs automatically when no results are found._",
            quote=True,
        )

    query_text = " ".join(message.command[1:])
    user_id = message.from_user.id if message.from_user else 0

    # Try direct DB search first
    files, offset, total = await get_search_results(query_text.lower(), offset=0, filter=True)
    if files:
        await log_search(user_id, message.chat.id, query_text, result_found=True)
        from plugins.pm_filter import auto_filter
        await auto_filter(client, message, spoll=(query_text, files, offset, total))
    else:
        await log_search(user_id, message.chat.id, query_text, result_found=False)
        await ai_smart_search(client, message, query_text)
