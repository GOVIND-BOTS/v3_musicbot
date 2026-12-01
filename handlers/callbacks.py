
import asyncio
import logging
import time
import re
import random
from contextlib import suppress
from html import escape

from pyrogram import filters
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.types import InputMediaPhoto

from music import music_queue
from buttons import queue_buttons, stream_buttons
from database.mongodb import get_chat_settings
from player_ui import format_duration, stylize, now_playing_caption
from thumbnails import get_thumb, save_requester_avatar
from owner_manager import get_owner_url
from youtube import get_stream_url

LOGGER = logging.getLogger(__name__)

_PROGRESS_TASKS = {}
_PROGRESS_STATE = {}
_MORE_OPEN = set()


def _get_elapsed(chat_id):
    state = _PROGRESS_STATE.get(chat_id)

    if not state:
        return 0

    elapsed = state["elapsed"]

    if not state["paused"]:
        elapsed += time.monotonic() - state["started_at"]

    duration = state["duration"]

    if duration > 0:
        elapsed = min(elapsed, duration)

    return max(0, int(elapsed))


def start_progress_updater(client, chat_id, track, stream):
    stop_progress_updater(chat_id)

    try:
        duration = float(track.get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0

    _PROGRESS_STATE[chat_id] = {
        "track": track,
        "duration": max(0, duration),
        "elapsed": 0,
        "started_at": time.monotonic(),
        "paused": False,
    }

    _PROGRESS_TASKS[chat_id] = asyncio.create_task(
        _progress_loop(client, chat_id, stream)
    )


def stop_progress_updater(chat_id):
    task = _PROGRESS_TASKS.pop(chat_id, None)

    if task and not task.done():
        task.cancel()

    _PROGRESS_STATE.pop(chat_id, None)


def pause_progress_updater(chat_id):
    state = _PROGRESS_STATE.get(chat_id)

    if not state or state["paused"]:
        return

    state["elapsed"] = _get_elapsed(chat_id)
    state["paused"] = True


def resume_progress_updater(chat_id):
    state = _PROGRESS_STATE.get(chat_id)

    if not state or not state["paused"]:
        return

    state["started_at"] = time.monotonic()
    state["paused"] = False


def replay_progress_updater(chat_id):
    state = _PROGRESS_STATE.get(chat_id)

    if not state:
        return

    state["elapsed"] = 0
    state["started_at"] = time.monotonic()
    state["paused"] = False


async def refresh_player_keyboard(client, chat_id, stream):
    message = stream.player_messages.get(chat_id)
    state = _PROGRESS_STATE.get(chat_id)

    if not message or not state:
        return

    try:
        loop_mode = await music_queue.get_loop(chat_id)
        shuffle_enabled = await music_queue.is_shuffle(chat_id)

        keyboard = stream_buttons(
            chat_id,
            elapsed=_get_elapsed(chat_id),
            duration=state["duration"],
            loop_mode=loop_mode,
            shuffle=shuffle_enabled,
            owner_url=state.get("track", {}).get("_owner_url"),
            more_open=chat_id in _MORE_OPEN,
            is_live=state.get("track", {}).get("is_live", False),
        )

        await message.edit_reply_markup(reply_markup=keyboard)

    except Exception as error:
        LOGGER.debug(
            "Player keyboard refresh failed in %s: %s",
            chat_id,
            error,
        )


async def _progress_loop(client, chat_id, stream):
    try:
        while chat_id in _PROGRESS_STATE:
            await asyncio.sleep(8)

            if chat_id not in _PROGRESS_STATE:
                break

            await refresh_player_keyboard(
                client,
                chat_id,
                stream,
            )

    except asyncio.CancelledError:
        pass

    except Exception:
        LOGGER.exception(
            "Progress updater failed in chat %s",
            chat_id,
        )


async def update_player_message(client, player_message, track, chat_id, stream):
    if not track:
        return None

    track["_owner_url"] = await get_owner_url()

    caption = now_playing_caption(track)
    thumbnail = track.get("thumbnail")

    try:
        duration = float(track.get("duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0

    loop_mode = await music_queue.get_loop(chat_id)
    shuffle_enabled = await music_queue.is_shuffle(chat_id)

    keyboard = stream_buttons(
        chat_id,
        elapsed=0,
        duration=duration,
        loop_mode=loop_mode,
        shuffle=shuffle_enabled,
        owner_url=track.get("_owner_url"),
        is_live=track.get("is_live", False),
    )

    if player_message:
        try:
            if getattr(player_message, "photo", None):
                if thumbnail:
                    await player_message.edit_media(
                        media=InputMediaPhoto(
                            media=thumbnail,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                        ),
                        reply_markup=keyboard,
                    )
                else:
                    await player_message.edit_caption(
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=keyboard,
                    )
            else:
                await player_message.edit_text(
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )

            stream.player_messages[chat_id] = player_message

            start_progress_updater(
                client,
                chat_id,
                track,
                stream,
            )

            return player_message

        except Exception:
            LOGGER.warning(
                "Could not edit old player message in chat %s. "
                "Sending a new one.",
                chat_id,
                exc_info=True,
            )

    try:
        if thumbnail:
            new_message = await client.send_photo(
                chat_id,
                photo=thumbnail,
                caption=caption,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
        else:
            new_message = await client.send_message(
                chat_id,
                text=caption,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        stream.player_messages[chat_id] = new_message

        start_progress_updater(
            client,
            chat_id,
            track,
            stream,
        )

        return new_message

    except Exception:
        LOGGER.exception(
            "Could not send updated player message in chat %s",
            chat_id,
        )
        return None


async def is_admin(client, chat_id, user_id):
    try:
        member = await client.get_chat_member(chat_id, user_id)

        return member.status in (
            ChatMemberStatus.OWNER,
            ChatMemberStatus.ADMINISTRATOR,
        )
    except Exception:
        return False


async def is_authorized(client, chat_id, user_id):
    if await is_admin(client, chat_id, user_id):
        return True

    try:
        settings = await get_chat_settings(chat_id) or {}
        authorized_users = settings.get("authorized_users", [])

        return int(user_id) in {
            int(uid) for uid in authorized_users
        }

    except Exception:
        LOGGER.exception(
            "Authorization check failed in %s",
            chat_id,
        )
        return False


async def build_queue_text(chat_id):
    current = await music_queue.get_current(chat_id)
    tracks = await music_queue.get_queue(chat_id)

    lines = [
        f"<b>🎶 {stylize('Adisha Music Queue')}</b>",
        "",
    ]

    if current:
        title = escape(str(current.get("title", "Unknown")))
        duration = current.get("duration_text") or format_duration(
            current.get("duration", 0)
        )

        lines.extend([
            f"▶️ <b>{stylize('Now Playing')}</b>",
            f"• {title} — {escape(str(duration))}",
            "",
        ])
    else:
        lines.extend([
            f"<i>{stylize('Nothing is playing right now.')}</i>",
            "",
        ])

    lines.append(f"<b>{stylize('Upcoming Tracks')}</b>")

    if tracks:
        for index, track in enumerate(tracks[:15], start=1):
            title = escape(str(track.get("title", "Unknown")))
            duration = track.get("duration_text") or format_duration(
                track.get("duration", 0)
            )

            lines.append(
                f"{index}. {title} — {escape(str(duration))}"
            )

        if len(tracks) > 15:
            lines.append(
                f"\n{stylize('And')} {len(tracks) - 15} "
                f"{stylize('more tracks...')}"
            )
    else:
        lines.append(f"<i>{stylize('No upcoming tracks.')}</i>")

    return "\n".join(lines)


def register_callback_handlers(app, stream):


    @app.on_callback_query(filters.regex(r"^live_now\|"))
    async def live_now_callback(client, query):
        message = query.message
        user = query.from_user
        if not message or not user:
            await query.answer("Invalid player message.", show_alert=True)
            return
        try:
            target_chat = int((query.data or "").split("|", 1)[1])
        except (IndexError, ValueError):
            await query.answer("Invalid live request.", show_alert=True)
            return
        if target_chat != message.chat.id:
            await query.answer("This player belongs to another chat.", show_alert=True)
            return
        if not await is_authorized(client, target_chat, user.id):
            await query.answer("Only admins and authorized users can switch to Live Now.", show_alert=True)
            return
        current = await music_queue.get_current(target_chat)
        if not current or not current.get("is_live"):
            await query.answer("The current track is not a live stream.", show_alert=True)
            return
        source = current.get("webpage_url") or current.get("original_url")
        if not source:
            await query.answer("Live stream source is unavailable.", show_alert=True)
            return
        await query.answer("Connecting to live stream…")
        try:
            fresh = await get_stream_url(source, "video")
            live_track = dict(current)
            live_track.update(fresh if isinstance(fresh, dict) else {"url": fresh})
            live_track["media_type"] = "video"
            live_track["is_live"] = True
            await stream.play_live_now(target_chat, live_track)
            start_progress_updater(client, target_chat, live_track, stream)
        except Exception as error:
            LOGGER.exception("Live Now playback failed in %s", target_chat)
            with suppress(Exception):
                await client.send_message(
                    target_chat,
                    f"Could not start live stream: <code>{escape(str(error)[:150])}</code>",
                    parse_mode=ParseMode.HTML,
                )

    @app.on_callback_query(filters.regex(r"^thumb_change\|"))
    async def thumbnail_change_callback(client, query):
        message = query.message
        user = query.from_user
        if not message or not user:
            await query.answer("Invalid player message.", show_alert=True)
            return

        try:
            target_chat = int((query.data or "").split("|", 1)[1])
        except (IndexError, ValueError):
            await query.answer("Invalid thumbnail request.", show_alert=True)
            return
        if target_chat != message.chat.id:
            await query.answer("This player belongs to another chat.", show_alert=True)
            return

        state = _PROGRESS_STATE.get(target_chat)
        track = state.get("track") if state else None
        if not track:
            await query.answer("No active track found. Start a song first.", show_alert=True)
            return

        requester_id = track.get("requested_by")
        if isinstance(requester_id, dict):
            requester_id = requester_id.get("id")
        if user.id != requester_id and not await is_authorized(client, target_chat, user.id):
            await query.answer("Only the requester or a group admin can change this thumbnail.", show_alert=True)
            return

        videoid = track.get("videoid")
        if not videoid:
            match = re.search(
                r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{6,20})",
                str(track.get("webpage_url") or track.get("original_url") or track.get("url") or ""),
            )
            videoid = match.group(1) if match else None
        if not videoid:
            await query.answer("Track artwork is unavailable for this track.", show_alert=True)
            return

        await query.answer("Creating thumbnail…")
        avatar_data = track.get("_requester_avatar_path")
        if not avatar_data and requester_id:
            try:
                profile = await client.get_users(int(requester_id))
                profile_photo = getattr(profile, "photo", None)
                file_id = getattr(profile_photo, "big_file_id", None)
                if file_id:
                    downloaded = await client.download_media(file_id, in_memory=True)
                    if downloaded:
                        if hasattr(downloaded, "getvalue"):
                            avatar_raw = downloaded.getvalue()
                        elif hasattr(downloaded, "read"):
                            downloaded.seek(0)
                            avatar_raw = downloaded.read()
                        elif isinstance(downloaded, (bytes, bytearray)):
                            avatar_raw = bytes(downloaded)
                        else:
                            avatar_raw = None
                        avatar_data = save_requester_avatar(avatar_raw, requester_id)
                        if avatar_data:
                            track["_requester_avatar_path"] = avatar_data
            except Exception:
                LOGGER.warning(
                    "Could not fetch requester DP from Telegram for %s",
                    requester_id,
                    exc_info=True,
                )


        try:
            thumbnail = await get_thumb(
                videoid=videoid,
                title=track.get("title", "Unknown Track"),
                duration=track.get("duration_text") or track.get("duration", "Unknown"),
                channel=track.get("channel", "YouTube"),
                bot_name="GOVIND MUSIC",
                requested_by=track.get("requested_by_name", "Group member"),
                requester_avatar=avatar_data,
            )
            if not thumbnail:
                raise RuntimeError("Thumbnail renderer returned an empty result")

            caption = now_playing_caption(track)
            keyboard = message.reply_markup
            updated_message = None

            if getattr(message, "photo", None):
                try:
                    await message.edit_media(
                        InputMediaPhoto(
                            media=thumbnail,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                        ),
                        reply_markup=keyboard,
                    )
                    updated_message = message
                except Exception:
                    LOGGER.warning(
                        "Player photo edit failed; trying a replacement message in %s",
                        target_chat,
                        exc_info=True,
                    )

            if updated_message is None:
                updated_message = await client.send_photo(
                    target_chat,
                    photo=thumbnail,
                    caption=caption,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.HTML,
                )
                with suppress(Exception):
                    await message.delete()

            track["thumbnail"] = thumbnail
            stream.player_messages[target_chat] = updated_message
            await refresh_player_keyboard(client, target_chat, stream)
        except Exception as error:
            LOGGER.exception("Thumbnail change failed in chat %s", target_chat)
            with suppress(Exception):
                await client.send_message(
                    target_chat,
                    f"Could not change thumbnail: <code>{escape(str(error)[:250])}</code>",
                    parse_mode=ParseMode.HTML,
                )

    @app.on_callback_query(filters.regex(r"^ctrl_"))
    async def player_callbacks(client, query):
        data = query.data or ""
        message = query.message
        user = query.from_user

        if not message or not user:
            await query.answer(
                stylize("Invalid player message."),
                show_alert=True,
            )
            return

        chat_id = message.chat.id

        try:
            parts = data.split("|")
            action = parts[0]

            if action == "ctrl_close":
                if not await is_authorized(client, chat_id, user.id):
                    await query.answer(
                        stylize("You are not allowed to close this player."),
                        show_alert=True,
                    )
                    return

                await query.answer(stylize("Player closed."))

                try:
                    await message.delete()
                except Exception:
                    pass

                current_message = stream.player_messages.get(chat_id)

                if current_message and current_message.id == message.id:
                    stream.player_messages.pop(chat_id, None)
                    stop_progress_updater(chat_id)

                return

            if len(parts) < 2:
                await query.answer(
                    stylize("Invalid player command."),
                    show_alert=True,
                )
                return

            try:
                target_chat = int(parts[1])
            except (ValueError, TypeError):
                await query.answer(
                    stylize("Invalid chat ID."),
                    show_alert=True,
                )
                return

            if target_chat != chat_id:
                await query.answer(
                    stylize("This player belongs to another chat."),
                    show_alert=True,
                )
                return

            if not await is_authorized(client, chat_id, user.id):
                await query.answer(
                    stylize(
                        "Only admins and authorized users can control music."
                    ),
                    show_alert=True,
                )
                return

            if action == "ctrl_more":
                if len(parts) < 3 or parts[2] not in ("0", "1"):
                    await query.answer(
                        stylize("Invalid menu action."),
                        show_alert=True,
                    )
                    return

                if parts[2] == "1":
                    _MORE_OPEN.add(chat_id)
                else:
                    _MORE_OPEN.discard(chat_id)

                await refresh_player_keyboard(client, chat_id, stream)
                await query.answer(
                    stylize("More controls opened." if parts[2] == "1" else "Extra controls hidden.")
                )
                return

            if action == "ctrl_progress":
                await query.answer(
                    stylize("Playback progress updates automatically.")
                )
                return

            if action == "ctrl_queue":
                queue_text = await build_queue_text(chat_id)
                loop_mode = await music_queue.get_loop(chat_id)
                shuffle_enabled = await music_queue.is_shuffle(chat_id)

                await query.answer()

                await message.reply_text(
                    queue_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=queue_buttons(
                        chat_id,
                        loop_mode=loop_mode,
                        shuffle=shuffle_enabled,
                    ),
                )
                return

            if action == "ctrl_pause":
                result = await stream.pause(chat_id)

                if result:
                    pause_progress_updater(chat_id)
                    await refresh_player_keyboard(client, chat_id, stream)

                await query.answer(
                    stylize(
                        "Playback paused."
                        if result else "Nothing is playing."
                    ),
                    show_alert=not result,
                )
                return

            if action == "ctrl_resume":
                result = await stream.resume(chat_id)

                if result:
                    resume_progress_updater(chat_id)
                    await refresh_player_keyboard(client, chat_id, stream)

                await query.answer(
                    stylize(
                        "Playback resumed."
                        if result else "Nothing is playing."
                    ),
                    show_alert=not result,
                )
                return

            if action == "ctrl_skip":
                track = await stream.skip(chat_id)

                if isinstance(track, dict):
                    player_message = stream.player_messages.get(chat_id)

                    await update_player_message(
                        client,
                        player_message,
                        track,
                        chat_id,
                        stream,
                    )
                else:
                    stop_progress_updater(chat_id)

                await query.answer(
                    stylize(
                        "Skipped to next track."
                        if track else "Queue is empty."
                    ),
                    show_alert=not bool(track),
                )
                return

            if action == "ctrl_stop":
                await stream.stop(chat_id)
                stop_progress_updater(chat_id)
                stream.player_messages.pop(chat_id, None)

                await query.answer(stylize("Playback stopped."))

                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass

                return

            if action == "ctrl_replay":
                track = await stream.replay(chat_id)

                if track:
                    replay_progress_updater(chat_id)
                    await refresh_player_keyboard(client, chat_id, stream)

                await query.answer(
                    stylize(
                        "Track restarted."
                        if track else "Nothing is playing."
                    ),
                    show_alert=not bool(track),
                )
                return

            if action == "ctrl_loop":
                mode = await music_queue.cycle_loop(chat_id)

                await refresh_player_keyboard(client, chat_id, stream)

                await query.answer(
                    f"{stylize('Loop')}: {str(mode).upper()}"
                )
                return

            if action == "ctrl_shuffle":
                enabled = await music_queue.shuffle(chat_id)

                await refresh_player_keyboard(client, chat_id, stream)

                await query.answer(
                    f"{stylize('Shuffle')}: "
                    f"{stylize('ON' if enabled else 'OFF')}"
                )
                return

            await query.answer(
                stylize("Unknown player command."),
                show_alert=True,
            )

        except Exception:
            LOGGER.exception(
                "Player callback failed in chat %s",
                chat_id,
            )

            await query.answer(
                stylize("Something went wrong. Please try again."),
                show_alert=True,
            )
