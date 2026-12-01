import asyncio
import html
import logging

from pyrogram import filters
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.errors import FloodWait

LOGGER = logging.getLogger(__name__)

ACTIVE_TAG_TASKS = {}
TAG_BATCH_SIZE = 5
TAG_DELAY_SECONDS = 7
MAX_FLOOD_WAIT = 300


def _is_group(message):
    return message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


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
        LOGGER.exception("Could not verify admin %s in chat %s", user_id, chat_id)
        return False


async def _sleep_or_stop(stop_event, seconds):
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


def _mention(user):
    display_name = " ".join(
        part for part in (user.first_name, user.last_name) if part
    ).strip() or "Member"
    return f'<a href="tg://user?id={user.id}">{html.escape(display_name)}</a>'


async def _send_batch(bot, chat_id, members, custom_text):
    mentions = "\\n".join(_mention(user) for user in members)
    prefix = f"{html.escape(custom_text)}\\n\\n" if custom_text else ""
    return await bot.send_message(
        chat_id,
        prefix + mentions,
        parse_mode="html",
        disable_web_page_preview=True,
    )


async def _tag_members(bot, assistant, message, custom_text, stop_event):
    chat_id = message.chat.id
    tagged = 0
    skipped = 0
    batch = []

    try:
        # The logged-in assistant account reads the participant list. The bot
        # account sends the mentions, so the assistant does not need send rights.
        async for member in assistant.get_chat_members(chat_id, limit=0):
            if stop_event.is_set():
                break

            user = getattr(member, "user", None)
            if (
                not user
                or getattr(user, "is_bot", False)
                or getattr(user, "is_deleted", False)
            ):
                skipped += 1
                continue

            batch.append(user)

            if len(batch) >= TAG_BATCH_SIZE:
                if stop_event.is_set():
                    break

                try:
                    await _send_batch(bot, chat_id, batch, custom_text)
                except FloodWait as exc:
                    wait_seconds = int(getattr(exc, "value", 0) or 0)
                    if wait_seconds > MAX_FLOOD_WAIT:
                        await message.reply_text(
                            "Telegram rate limit is too long. Tagging was paused "
                            f"after {tagged} members; try again in {wait_seconds} seconds."
                        )
                        return
                    if await _sleep_or_stop(stop_event, wait_seconds):
                        break
                    await _send_batch(bot, chat_id, batch, custom_text)

                tagged += len(batch)
                batch.clear()

                if await _sleep_or_stop(stop_event, TAG_DELAY_SECONDS):
                    break

        if batch and not stop_event.is_set():
            try:
                await _send_batch(bot, chat_id, batch, custom_text)
            except FloodWait as exc:
                wait_seconds = int(getattr(exc, "value", 0) or 0)
                if wait_seconds > MAX_FLOOD_WAIT:
                    await message.reply_text(
                        "Telegram rate limit is too long. Tagging was paused "
                        f"after {tagged} members; try again in {wait_seconds} seconds."
                    )
                    return
                if not await _sleep_or_stop(stop_event, wait_seconds):
                    await _send_batch(bot, chat_id, batch, custom_text)
                else:
                    batch.clear()
                    return
            tagged += len(batch)

        if stop_event.is_set():
            status = "Tagging stopped."
        else:
            status = "Tagging completed."

        await message.reply_text(
            f"{status}\\nTagged: {tagged}\\nSkipped (bots/deleted): {skipped}"
        )

    except FloodWait as exc:
        LOGGER.warning("FloodWait while tagging chat %s: %s", chat_id, exc)
        await message.reply_text(
            f"Telegram rate limit reached. Tagging stopped. "
            f"Please retry after {getattr(exc, 'value', 'a short wait')} seconds."
        )
    except Exception as exc:
        LOGGER.exception("Tagging failed in chat %s", chat_id)
        error_name = type(exc).__name__
        await message.reply_text(
            "Could not read the group member list or send mentions.\\n"
            f"Error: {error_name}.\\n"
            "Make sure the assistant account is a member of this group and "
            "the bot is allowed to send messages."
        )


def register_tagall_handlers(app, assistant):
    async def start_tagging(client, message):
        chat_id = message.chat.id

        if not _is_group(message):
            return await message.reply_text("This command works in groups only.")

        if not message.from_user or not await _is_admin(
            client, chat_id, message.from_user.id
        ):
            return await message.reply_text("Only group admins can use this command.")

        existing = ACTIVE_TAG_TASKS.get(chat_id)
        if existing and not existing.done():
            return await message.reply_text(
                "A tagging process is already running in this group. "
                "Use /stoputag to stop it."
            )

        command = (message.command or [""])[0].lower()
        parts = (message.text or message.caption or "").split(maxsplit=1)
        custom_text = parts[1].strip() if len(parts) > 1 else ""

        if command in ("utag", "uall") and not custom_text:
            return await message.reply_text(
                "Add a message after the command.\\nExample: /utag Hello everyone!"
            )

        if assistant is None or not assistant.is_connected:
            return await message.reply_text(
                "The assistant user session is not connected. "
                "Please configure SESSION_STRING and restart the bot."
            )

        try:
            await assistant.get_chat_member(chat_id, "me")
        except Exception:
            return await message.reply_text(
                "The assistant account must join this group before it can read "
                "the member list."
            )

        status = await message.reply_text(
            f"Tagging started. Members will be mentioned in groups of "
            f"{TAG_BATCH_SIZE}, with a {TAG_DELAY_SECONDS}-second pause.\\n"
            "Use /stoputag to cancel."
        )
        stop_event = asyncio.Event()
        task = asyncio.create_task(
            _tag_members(client, assistant, status, custom_text, stop_event),
            name=f"tagall-{chat_id}",
        )
        ACTIVE_TAG_TASKS[chat_id] = (task, stop_event)

        def cleanup(done_task):
            current = ACTIVE_TAG_TASKS.get(chat_id)
            if current and current[0] is done_task:
                ACTIVE_TAG_TASKS.pop(chat_id, None)

        task.add_done_callback(cleanup)

    async def stop_tagging(client, message):
        chat_id = message.chat.id

        if not message.from_user or not await _is_admin(
            client, chat_id, message.from_user.id
        ):
            return await message.reply_text("Only group admins can stop tagging.")

        active = ACTIVE_TAG_TASKS.get(chat_id)
        if not active:
            return await message.reply_text("No tagging process is active.")

        _, stop_event = active
        stop_event.set()
        await message.reply_text("Stopping the tagging process...")

    app.on_message(
        filters.command(
            ["utag", "uall", "tagall", "all", "tagmember"],
            prefixes=["/", "."],
        )
        & filters.group
    )(start_tagging)

    app.on_message(
        filters.command(
            [
                "stoputag",
                "stopuall",
                "offutag",
                "offuall",
                "utagoff",
                "ualloff",
                "stopall",
                "cancel",
            ],
            prefixes=["/", "."],
        )
        & filters.group
    )(stop_tagging)
