import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from pyrogram import filters
from pyrogram.enums import ChatMemberStatus

from database.mongodb import (
    get_chat_settings,
    update_chat_settings,
    get_autotag_chat_ids,
    claim_autotag_slot,
)

LOGGER = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
SCHEDULE = {
    6: "🌅 Good morning! Have a great day, everyone.",
    13: "☀️ Good afternoon! Take a short break and stay hydrated.",
    18: "🌆 Good evening! Hope everyone is doing well.",
    22: "🌙 Good night! Have a peaceful night, everyone.",
}


async def _is_admin(client, chat_id, user_id):
    if not user_id:
        return False
    try:
        member = await client.get_chat_member(chat_id, user_id)
        return member.status in (
            ChatMemberStatus.OWNER,
            ChatMemberStatus.ADMINISTRATOR,
        )
    except Exception:
        LOGGER.exception("Autotag admin check failed in chat %s", chat_id)
        return False


def register_autotag_handlers(app):
    @app.on_message(filters.command("autotag", prefixes=["/", "."]) & filters.group)
    async def autotag_command(client, message):
        if not message.from_user or not await _is_admin(
            client, message.chat.id, message.from_user.id
        ):
            return await message.reply_text(
                "Only group admins can change Autotag settings."
            )

        args = (message.text or "").split(maxsplit=1)
        action = args[1].strip().lower() if len(args) > 1 else "status"
        chat_id = message.chat.id

        if action in ("on", "enable", "enabled"):
            await update_chat_settings(chat_id, "autotag.enabled", True)
            await update_chat_settings(chat_id, "autotag.enabled_by", message.from_user.id)
            return await message.reply_text(
                "✅ Scheduled group reminders are enabled.\n"
                "Times: 6:00 AM, 1:00 PM, 6:00 PM and 10:00 PM IST.\n"
                "These are normal messages; no members are mentioned."
            )

        if action in ("off", "disable", "disabled"):
            await update_chat_settings(chat_id, "autotag.enabled", False)
            return await message.reply_text(
                "Scheduled reminders are now disabled for this group."
            )

        if action == "status":
            settings = await get_chat_settings(chat_id)
            enabled = bool((settings.get("autotag") or {}).get("enabled", False))
            return await message.reply_text(
                f"Scheduled reminders: {'ON' if enabled else 'OFF'}\n"
                "Schedule (IST): 6:00 AM, 1:00 PM, 6:00 PM, 10:00 PM\n"
                "Use /autotag on or /autotag off. No members are mentioned."
            )

        await message.reply_text("Usage: /autotag on | off | status")


async def autotag_scheduler_loop(bot):
    while True:
        now = datetime.now(IST)
        if now.minute == 0 and now.second < 35 and now.hour in SCHEDULE:
            slot = f"{now.date().isoformat()}-{now.hour:02d}"
            try:
                for chat_id in await get_autotag_chat_ids():
                    try:
                        if await claim_autotag_slot(chat_id, slot):
                            await bot.send_message(chat_id, SCHEDULE[now.hour])
                    except Exception:
                        LOGGER.exception("Scheduled reminder failed for chat %s", chat_id)
            except Exception:
                LOGGER.exception("Autotag scheduler cycle failed")
            await asyncio.sleep(40)
        else:
            await asyncio.sleep(15)
