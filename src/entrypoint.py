#  RSS to Telegram Bot
#  Copyright (C) 2020-2024  Rongrong <i@rong.moe>
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as
#  published by the Free Software Foundation, either version 3 of the
#  License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

from typing import Optional

# the event loop and basic configurations are initialized in env, so import it first
# some logger configurations are set in log, so import it second to make them effective in child processes
from . import aio_helper, env, log

# the process pool need to be initialized once the event loop is ready to reduce memory consumption
aio_helper.init()

# register main-process-only log handlers
log.init()

import asyncio
import hashlib
import os
import signal
from functools import partial
from random import sample

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from telethon import TelegramClient, events
from telethon.errors import ApiIdPublishedFloodError, RPCError
from telethon.tl import types
from telethon.tl.functions.bots import (
    ResetBotCommandsRequest,
    SetBotBroadcastDefaultAdminRightsRequest,
    SetBotCommandsRequest,
    SetBotGroupDefaultAdminRightsRequest,
    SetBotInfoRequest,
)

from . import command, db, health, log
from .helpers.bg import bg
from .helpers.queue import queued
from .i18n import ALL_LANGUAGES, get_commands_list, i18n
from .monitor import Monitor
from .parsing import tgraph

logger = log.getLogger("RSStT")

# seconds for in-flight notifications on shutdown: with the closing below, it fits in the 10s that `docker stop` and
# Compose wait by default before SIGKILL (the rest is cancelled, the outbox sends it after the restart)
DRAIN_TIMEOUT = 5
EXIT_TIMEOUT = 25  # force quit after that, below the chart's terminationGracePeriodSeconds (30)
BOT_PROFILE_HASH_KEY = "_bot_profile_hash"  # Option key: digest of the last fully applied bot profile requests
PEER_COMMANDS_RESET_KEY = "_peer_commands_reset"  # Option key: the old per-chat command lists are gone

loop = env.loop
bot: Optional[TelegramClient] = None
pre_tasks = []
exiting = False
instance_lock = None  # keeps <config>/.lock open (and locked) for the life of the process

monitor = Monitor()
scheduler = AsyncIOScheduler(event_loop=loop)


def init():
    global bot

    if not env.API_ID or not env.API_HASH:
        logger.info(
            "API_ID and/or API_HASH not set, use sample APIs instead. API_ID_PUBLISHED_FLOOD_ERROR may occur."
        )
        api_keys = {
            api_id: env.SAMPLE_APIS[api_id]
            for api_id in sample(tuple(env.SAMPLE_APIS.keys()), len(env.SAMPLE_APIS))
        }
    else:
        api_keys = {env.API_ID: env.API_HASH}

    if env.PORT:
        # health probes and metrics (also the redirect for Railway, Heroku, etc.),
        # started before the login so that /healthz answers during a slow start
        from . import redirect_server

        loop.run_until_complete(redirect_server.run(port=env.PORT))

    # pre tasks
    pre_tasks.extend(
        (
            loop.create_task(db.init()),
            loop.create_task(tgraph.init()),
            loop.create_task(bg.init(loop=loop)),
            loop.create_task(queued.init(loop=loop)),
        )
    )

    if env.TOKEN.lower() == "test":
        # no login, just for test
        logger.info("Test mode, no login.")
        loop.run_until_complete(asyncio.gather(*pre_tasks))
        exit(0)

    sleep_for = 0
    while api_keys:
        sleep_for += 10
        api_id, api_hash = api_keys.popitem()
        try:
            bot = TelegramClient(
                os.path.join(env.config_folder_path, "bot"),
                api_id,
                api_hash,
                proxy=env.TELEGRAM_PROXY_DICT,
                request_retries=2,
                flood_sleep_threshold=60,
                raise_last_call_error=True,
                loop=loop,
            ).start(bot_token=env.TOKEN)
            break
        except ApiIdPublishedFloodError:
            if not api_keys:
                logger.warning("API_ID_PUBLISHED_FLOOD_ERROR occurred.")
                break
            logger.warning(
                f"API_ID_PUBLISHED_FLOOD_ERROR occurred. Sleep for {sleep_for}s and retry."
            )
            loop.run_until_complete(asyncio.sleep(sleep_for))  # keep serving the probes
        except Exception as e:
            logger.critical("Unknown error occurred during login:", exc_info=e)
            break

    if bot is None:
        logger.critical("LOGIN FAILED!")
        exit(1)

    env.bot = bot
    env.bot_peer = loop.run_until_complete(bot.get_me(input_peer=False))
    env.bot_input_peer = loop.run_until_complete(bot.get_me(input_peer=True))
    env.bot_id = env.bot_peer.id


async def pre():
    # wait for pre tasks
    await asyncio.gather(*pre_tasks)
    register_handlers(bot)


def register_handlers(bot: TelegramClient) -> None:
    # THE ORDER MATTERS. Telethon calls every handler whose filter matches, in the order of registration, until one
    # raises StopPropagation (the gatekeeper does after every command, refused or not). So:
    # 1. the system events of the menu come first and never stop the propagation (AddedToGroupAction still runs);
    # 2. an answer to a pending menu prompt beats everything that could take the same text (a link, the preview),
    #    a reply to an outdated prompt gets "expired" instead of subscribing the DM;
    # 3. the deep links /start g… and /start t… come before the plain /start, which would match them too;
    # 4. a single link or domain in a DM opens the preview before PrivateMessage(https?://) subscribes at once;
    # 5. msg_unknown takes any private message nothing else took: the last NewMessage handler.
    bare_target_matcher = r"(?P<target>@\w{4,}|(-100|\+)\d+)"
    target_matcher = rf"(\s+{bare_target_matcher})?"
    # the lookahead applies to every alternative: /remove_all is not /remove
    _command_matcher = r"(?P<command>(?:{})(?=[\s@]|$))(@\w+)?"
    construct_command_matcher = _command_matcher.format
    construct_remote_command_matcher = partial(
        (_command_matcher + "{target}").format, target=target_matcher
    )
    urls_matcher = r"(\s+(?P<url>\S+))*"
    # system events of the menu (no gatekeeper)
    bot.add_event_handler(
        command.menu_chats.on_bot_membership,  # added, kicked, promoted or demoted
        events.Raw(
            types.UpdateChannelParticipant, func=lambda u: u.user_id == env.bot_id
        ),
    )
    bot.add_event_handler(
        command.menu_chats.on_topic_action, command.utils.TopicAction()
    )
    # menu input (ForceReply prompts) and the RequestPeer keyboard
    bot.add_event_handler(command.ui.on_pending_input, command.ui.PendingReply())
    bot.add_event_handler(command.ui.on_stale_reply, command.ui.StalePrompt())
    bot.add_event_handler(
        command.menu_chats.on_requested_peer, command.utils.RequestedPeerAction()
    )
    bot.add_event_handler(
        command.ui.on_reply_cancel, command.utils.PrivateMessage(pattern=r"^✖️")
    )
    # menu commands
    bot.add_event_handler(
        command.menu_home.cmd_menu,
        events.NewMessage(pattern=r"^/start(?:@\w+)?\s+g(?P<target>\d{1,16})$"),
    )
    bot.add_event_handler(
        command.menu_chats.cmd_topic_link,
        events.NewMessage(
            pattern=r"^/start(?:@\w+)?\s+t(?P<target>\d{1,16})_(?P<tid>\d{1,10})$"
        ),
    )
    bot.add_event_handler(
        command.menu_home.cmd_menu,
        events.NewMessage(pattern=construct_remote_command_matcher("/menu")),
    )
    # command handler
    bot.add_event_handler(
        command.sub.cmd_sub,
        events.NewMessage(
            pattern=construct_remote_command_matcher("/add|/sub") + urls_matcher
        ),
    )
    bot.add_event_handler(
        command.menu_home.msg_preview,
        command.utils.PrivateMessage(pattern=command.menu_home.PREVIEW_RE),
    )
    bot.add_event_handler(
        command.sub.cmd_sub, command.utils.PrivateMessage(pattern=r"https?://")
    )
    bot.add_event_handler(
        command.sub.cmd_sub, command.utils.ReplyMessage(pattern=r"https?://")
    )
    bot.add_event_handler(
        command.sub.cmd_unsub,
        events.NewMessage(
            pattern=construct_remote_command_matcher("/remove|/unsub") + urls_matcher
        ),
    )
    bot.add_event_handler(
        command.sub.cmd_or_callback_unsub_all,
        events.NewMessage(
            pattern=construct_remote_command_matcher("/remove_all|/unsub_all")
        ),
    )
    bot.add_event_handler(
        command.sub.cmd_list_or_callback_get_list_page,
        events.NewMessage(pattern=construct_remote_command_matcher("/list")),
    )
    bot.add_event_handler(
        command.opml.cmd_import,
        events.NewMessage(pattern=construct_remote_command_matcher("/import")),
    )
    bot.add_event_handler(
        command.opml.cmd_export,
        events.NewMessage(pattern=construct_remote_command_matcher("/export")),
    )
    bot.add_event_handler(
        command.customization.cmd_set_or_callback_get_set_page,
        events.NewMessage(pattern=construct_remote_command_matcher("/set")),
    )
    bot.add_event_handler(
        command.customization.cmd_set_default,
        events.NewMessage(pattern=construct_remote_command_matcher("/set_default")),
    )
    bot.add_event_handler(
        command.opml.opml_import,
        command.utils.NewFileMessage(
            pattern=rf".*?{bare_target_matcher}?", filename_pattern=r"^.*\.opml$"
        ),
    )
    bot.add_event_handler(
        command.misc.cmd_start,
        events.NewMessage(pattern=construct_command_matcher("/start")),
    )
    bot.add_event_handler(
        command.misc.cmd_or_callback_help,
        events.NewMessage(pattern=construct_command_matcher("/help")),
    )
    bot.add_event_handler(
        partial(command.customization.cmd_activate_or_deactivate_subs, activate=True),
        events.NewMessage(pattern=construct_remote_command_matcher("/activate_subs")),
    )
    bot.add_event_handler(
        partial(command.customization.cmd_activate_or_deactivate_subs, activate=False),
        events.NewMessage(pattern=construct_remote_command_matcher("/deactivate_subs")),
    )
    bot.add_event_handler(
        command.misc.cmd_lang,
        events.NewMessage(pattern=construct_remote_command_matcher("/lang")),
    )
    bot.add_event_handler(
        command.misc.cmd_version,
        events.NewMessage(pattern=construct_command_matcher("/version")),
    )
    bot.add_event_handler(
        command.administration.cmd_test,
        events.NewMessage(pattern=construct_remote_command_matcher("/test")),
    )
    bot.add_event_handler(
        command.administration.cmd_user_info_or_callback_set_user,
        events.NewMessage(pattern=construct_command_matcher("/user_info")),
    )
    bot.add_event_handler(
        command.administration.cmd_set_option,
        events.NewMessage(pattern=construct_command_matcher("/set_option")),
    )

    # trigger bt inline query
    inline_query_matcher = rf"(@{env.bot_peer.username}\s+)?"
    bot.add_event_handler(
        command.administration.cmd_set_sub_limit,
        events.NewMessage(
            pattern=inline_query_matcher + construct_command_matcher("/set_sub_limit")
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_title,
        events.NewMessage(
            pattern=inline_query_matcher
            + construct_remote_command_matcher("/set_title")
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_interval,
        events.NewMessage(
            pattern=inline_query_matcher
            + construct_remote_command_matcher("/set_interval")
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_hashtags,
        events.NewMessage(
            pattern=inline_query_matcher
            + construct_remote_command_matcher("/set_hashtags")
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_topic,
        events.NewMessage(
            pattern=inline_query_matcher
            + construct_remote_command_matcher("/set_topic")
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_default_topic,
        events.NewMessage(
            pattern=inline_query_matcher
            + construct_remote_command_matcher("/set_default_topic")
        ),
    )

    callback_target_matcher = r"(%(?P<target>\+?\d+))?"
    # callback query handler
    bot.add_event_handler(
        command.ui.callback_menu, events.CallbackQuery(pattern=command.ui.MENU_RE)
    )
    bot.add_event_handler(
        command.ui.callback_admin, events.CallbackQuery(pattern=command.ui.ADMIN_RE)
    )
    bot.add_event_handler(
        command.misc.callback_del_buttons,  # delete buttons
        events.CallbackQuery(pattern="^del_buttons$"),
    )
    bot.add_event_handler(
        command.misc.callback_null,  # null callback query
        events.CallbackQuery(pattern="^null$"),
    )
    bot.add_event_handler(
        command.misc.callback_cancel, events.CallbackQuery(pattern="^cancel$")
    )
    bot.add_event_handler(
        command.misc.callback_get_group_migration_help,
        events.CallbackQuery(pattern=r"^get_group_migration_help=[\w_\-]+$"),
    )
    bot.add_event_handler(
        command.sub.cmd_list_or_callback_get_list_page,
        events.CallbackQuery(pattern=rf"^get_list_page\|\d+{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.sub.callback_unsub,
        events.CallbackQuery(pattern=rf"^unsub=\d+(\|\d+)?{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.sub.callback_get_unsub_page,
        events.CallbackQuery(
            pattern=rf"^get_unsub_page\|\d+{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        command.sub.cmd_or_callback_unsub_all,
        events.CallbackQuery(pattern=rf"unsub_all{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.misc.callback_set_lang,
        events.CallbackQuery(pattern=rf"^set_lang=[\w_\-]+{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.misc.cmd_or_callback_help, events.CallbackQuery(pattern="^help$")
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_activate_or_deactivate_all_subs,
            activate=True,
        ),
        events.CallbackQuery(pattern=rf"^activate_all_subs{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_activate_or_deactivate_all_subs,
            activate=False,
        ),
        events.CallbackQuery(
            pattern=rf"^deactivate_all_subs{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_activate_or_deactivate_sub, activate=True
        ),
        events.CallbackQuery(
            pattern=rf"^activate_sub=\d+(\|\d+)?{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_activate_or_deactivate_sub, activate=False
        ),
        events.CallbackQuery(
            pattern=rf"^deactivate_sub=\d+(\|\d+)?{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_get_activate_or_deactivate_page,
            activate=True,
        ),
        events.CallbackQuery(
            pattern=rf"^get_activate_page\|\d+{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        partial(
            command.customization.callback_get_activate_or_deactivate_page,
            activate=False,
        ),
        events.CallbackQuery(
            pattern=rf"^get_deactivate_page\|\d+{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        command.customization.cmd_set_or_callback_get_set_page,
        events.CallbackQuery(pattern=rf"^get_set_page\|\d+{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        partial(command.customization.callback_set, set_user_default=False),
        events.CallbackQuery(
            pattern=rf"^set(=\d+(,\w+(,\w+)?)?)?(\|\d+)?{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        partial(command.customization.callback_set, set_user_default=True),
        events.CallbackQuery(
            pattern=rf"^set_default(=\w+(,\w+)?)?{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        command.customization.callback_reset,
        events.CallbackQuery(pattern=rf"^reset=\d+(\|\d+)?{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.customization.callback_reset_all,
        events.CallbackQuery(pattern=rf"^reset_all{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.customization.callback_reset_all_confirm,
        events.CallbackQuery(pattern=rf"^reset_all_confirm{callback_target_matcher}$"),
    )
    bot.add_event_handler(
        command.customization.callback_del_subs_title,
        events.CallbackQuery(
            pattern=r"^del_subs_title=(\d+-\d+\|)*(\d+-\d+)"
            rf"{callback_target_matcher}$"
        ),
    )
    bot.add_event_handler(
        command.administration.cmd_user_info_or_callback_set_user,
        events.CallbackQuery(pattern=r"^set_user=-?\d+,(-1|0|1)$"),
    )
    bot.add_event_handler(
        command.administration.callback_reset_sub_limit,
        events.CallbackQuery(pattern=r"^reset_sub_limit=-?\d+$"),
    )
    # inline query handler
    bot.add_event_handler(command.misc.inline_command_constructor, events.InlineQuery())
    # being added to a group handler
    bot.add_event_handler(command.misc.cmd_start, command.utils.AddedToGroupAction())
    bot.add_event_handler(command.misc.cmd_start, command.utils.GroupMigratedAction())
    # last: any other private message
    bot.add_event_handler(command.menu_home.msg_unknown, command.utils.PrivateMessage())


async def warn_unmanageable_subs():
    if env.MULTIUSER:
        return
    try:
        # MULTIUSER defaulted to 1 before: the guests of a formerly public bot keep getting posts but are refused
        # every command now, /unsub included
        count = (
            await db.Sub.filter(state=1, user__state=0)
            .exclude(user_id__in=env.MANAGER)
            .count()
        )
    except Exception as e:
        logger.warning("Failed to count the subs of guests: ", exc_info=e)
        return
    if count:
        logger.warning(
            f"{count} active subs belong to guests, who are not allowed to manage them since MULTIUSER is off: "
            "set MULTIUSER=1 or turn the guests into users, or the posts keep coming to them"
        )


async def lazy():
    await warn_unmanageable_subs()

    manager_lang_d: dict[int, str] = dict(
        await db.User.filter(id__in=env.MANAGER).values_list("id", "lang")
    )
    # localize the commands only to the languages in use, the rest fall back to the unlocalized ones
    db_langs = [
        lang
        for lang in await db.User.filter(lang__not="null")
        .distinct()
        .values_list("lang", flat=True)
        if lang in ALL_LANGUAGES
    ]
    pairs = [("", None)] + sorted(
        {
            (i18n[lang]["iso_639_code"], lang)
            for lang in db_langs
            if len(i18n[lang]["iso_639_code"]) == 2
        }
    )

    reqs = []
    for lang_code, lang in pairs:
        private_commands = get_commands_list(lang=lang, scope="private")
        reqs += [
            # Default is the fallback of the other scopes
            SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(),
                lang_code=lang_code,
                commands=private_commands,
            ),
            SetBotCommandsRequest(
                scope=types.BotCommandScopeUsers(),
                lang_code=lang_code,
                commands=private_commands,
            ),
            SetBotCommandsRequest(
                scope=types.BotCommandScopeChatAdmins(),
                lang_code=lang_code,
                commands=get_commands_list(lang=lang, scope="admins"),
            ),
            SetBotCommandsRequest(
                scope=types.BotCommandScopeChats(),
                lang_code=lang_code,
                commands=get_commands_list(lang=lang, scope="chats"),
            ),
        ]
    reqs += [
        SetBotCommandsRequest(
            scope=types.BotCommandScopePeer(types.InputPeerUser(manager, 0)),
            lang_code="",
            commands=get_commands_list(lang=lang, manager=True, scope="private"),
        )
        for manager, lang in manager_lang_d.items()
    ]
    # the profile shown before /start: overrides what was set via BotFather
    reqs += [
        SetBotInfoRequest(
            lang_code=lang_code,
            about=i18n[lang]["menu_bot_about"],
            description=i18n[lang]["menu_bot_description"],
        )
        for lang_code, lang in (("", "en"), ("ru", "ru"))
    ]
    # the rights the "add to channel/group" pickers of Telegram suggest
    reqs += [
        SetBotBroadcastDefaultAdminRightsRequest(
            types.ChatAdminRights(
                post_messages=True, edit_messages=True, delete_messages=True
            )
        ),
        SetBotGroupDefaultAdminRightsRequest(
            types.ChatAdminRights(manage_topics=True, delete_messages=True)
        ),
    ]

    # the rate-limited requests take 1.5s each: send them only when the profile has changed since the last full run.
    # TL serialization is deterministic, so the bytes of the requests are a stable digest of the whole profile.
    digest = hashlib.sha256(b"".join(bytes(req) for req in reqs)).hexdigest()
    if await db.Option.filter(key=BOT_PROFILE_HASH_KEY, value=digest).exists():
        logger.debug("Bot profile is up to date, skipping")
    else:
        failed = False
        for req in reqs:
            try:
                await asyncio.gather(asyncio.sleep(1.5), env.bot(req))  # sleep to avoid flood
            except RPCError as e:
                failed = True
                logger.warning("Bot profile request failed: ", exc_info=e)
        if not failed:  # otherwise retry on the next start
            await db.Option.update_or_create(defaults={"value": digest}, key=BOT_PROFILE_HASH_KEY)

    if not await db.Option.filter(key=PEER_COMMANDS_RESET_KEY).exists():
        await reset_peer_commands()


async def reset_peer_commands():
    """
    Once: drop the command lists that /lang of old versions pinned to each chat. A chat scope outranks the scopes
    set above, so those chats would never see /menu nor any later change of the commands.
    """
    chat_ids = await db.User.filter(lang__not="null").exclude(id__in=env.MANAGER).values_list("id", flat=True)
    for chat_id in chat_ids:
        try:
            # like the scopes of the managers above, a user needs no access hash; a chat may lack a cached one
            peer = types.InputPeerUser(chat_id, 0) if chat_id > 0 else await env.bot.get_input_entity(chat_id)
            await asyncio.gather(  # sleep to avoid flood
                asyncio.sleep(1.5),
                env.bot(ResetBotCommandsRequest(scope=types.BotCommandScopePeer(peer), lang_code="")),
            )
        except (RPCError, ValueError) as e:  # the chat is gone or never had its own list: nothing to drop
            logger.debug(f"Failed to reset the commands of {chat_id}: {e!r}")
    await db.Option.update_or_create(defaults={"value": "1"}, key=PEER_COMMANDS_RESET_KEY)


async def post():
    # The order matters: no new jobs, in-flight notifications finish while Telegram is still connected,
    # the rest is cancelled (their cleanup may still write to the DB), then the connections close.
    logger.info("Exiting gracefully...")
    health.set_ready(False)
    if scheduler.running:
        scheduler.shutdown(wait=False)
    monitor.stop()  # the feeds of the last tick are still being submitted
    if bot and bot.is_connected():
        try:
            if not await bg.drain(timeout=DRAIN_TIMEOUT):
                logger.warning(f"Background tasks still running after {DRAIN_TIMEOUT}s, cancelling them")
        except Exception as e:
            logger.error("Error when waiting for background tasks: ", exc_info=e)
    res = list(
        await asyncio.gather(tgraph.close(), bg.close(), queued.close(), return_exceptions=True)
    )
    if bot and bot.is_connected():
        res.extend(await asyncio.gather(bot.disconnect(), return_exceptions=True))
    res.extend(
        await asyncio.gather(asyncio.shield(loop.create_task(db.close())), return_exceptions=True)
    )
    for e in (e for e in res if isinstance(e, BaseException)):
        logger.error("Error when exiting gracefully: ", exc_info=e)
    aio_helper.shutdown()


def force_quit(*_):
    logger.critical("Force quitting...", stack_info=True)
    os.kill(os.getpid(), signal.SIGKILL)


def sig_handler(signum, *_):
    # Runs as an event loop callback (loop.add_signal_handler), so SystemExit leaves run_until_complete()
    # between two callbacks instead of in the middle of a random frame.
    global exiting
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = str(signum)
    if exiting:
        logger.warning(f"Received signal {name} while exiting, ignored")
        return
    exiting = True
    health.set_ready(False)
    logger.info(f"Received signal {name}, exiting...")
    raise SystemExit(0)


def main():
    global instance_lock, exiting

    # bot.disconnected usually means the bot is logged out due to a network error or Telegram DC degradation,
    # so we should exit with a non-zero code to indicate an error.
    # This aims to avoid confusion when running the bot in a container or as a service.
    exit_code = 100

    instance_lock = env.lock_config_folder()  # exits if another instance uses the config folder

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):  # graceful exit handlers
            try:
                loop.add_signal_handler(sig, sig_handler, sig)
            except NotImplementedError:  # Windows
                signal.signal(sig, sig_handler)

        init()

        loop.run_until_complete(pre())

        # db.init() has synced env.MULTIUSER with the option: the env value is only the default
        multiuser_note = (
            " (set in the admin menu)"
            if db.EffectiveOptions.multiuser
            != db.EffectiveOptions.default_options["multiuser"]
            else ""
        )
        logger.info(
            f"RSS-to-Telegram-Bot ({', '.join(env.VERSION.split())}) started!\n"
            f"SELF: {env.bot_peer.first_name} @{env.bot_peer.username} ({env.bot_peer.id})\n"  # bot has no last name
            f"MANAGER: {', '.join(map(str, env.MANAGER))}\n"
            f"ERROR_LOGGING_CHAT: {env.ERROR_LOGGING_CHAT}\n"
            f"T_PROXY (for Telegram): {env.mask_secrets(env.TELEGRAM_PROXY or 'not set')}\n"
            f"R_PROXY (for RSS): {env.mask_secrets(env.R_PROXY or 'not set')}\n"
            f"DATABASE: {env.DATABASE_URL.split('://', 1)[0]}\n"
            f"TELEGRAPH: {f'Enable ({tgraph.apis.count} accounts)' if tgraph.apis else 'Disable'}\n"
            f"UVLOOP: {'Enable' if env.uvloop_enabled else 'Disable'}\n"
            f"MULTIUSER: {'Enable' if db.EffectiveOptions.multiuser else 'Disable'}{multiuser_note}\n"
            f"CPU: {aio_helper.PROCESS_COUNT} (usable) / "
            f"{aio_helper.AVAIL_CPU_COUNT} (available) / "
            f"{aio_helper.CPU_COUNT} (total)"
        )
        if env.MANAGER_PRIVILEGED:
            logger.warning(
                "Bot manager privileged mode is enabled! "
                "Use with caution and should be disabled in production!"
            )

        loop.create_task(lazy())

        scheduler.add_job(
            func=monitor.run_periodic_task,  # calls health.mark_tick() for /healthz
            trigger=CronTrigger(minute="*", second=env.CRON_SECOND, timezone="UTC"),
            max_instances=10,
            misfire_grace_time=10,
        )
        scheduler.start()
        health.mark_tick()  # the first tick is up to a minute away, start the staleness clock now
        health.set_ready(True)

        loop.run_until_complete(bot.disconnected)
    except (KeyboardInterrupt, SystemExit) as e:
        exit_code = e.code if isinstance(e, SystemExit) and e.code is not None else 0
        if exit_code:
            logger.error(f"Received {type(e).__name__}, exiting...", exc_info=e)
    except Exception as e:
        logger.critical("Uncaught error:", exc_info=e)
        exit_code = 99
    finally:
        exiting = True
        try:
            if getattr(signal, "SIGALRM", None):
                signal.alarm(EXIT_TIMEOUT + 3)
                signal.signal(signal.SIGALRM, force_quit)  # double insurance
            loop.call_later(EXIT_TIMEOUT, force_quit)
        except Exception as e:
            logger.warning(
                "Error when setting exit timeout (this is a bug, please report it):",
                exc_info=e,
            )
        for _ in range(3):
            try:
                loop.run_until_complete(asyncio.shield(post()))
            except RuntimeError as e:
                logger.error(
                    "Event loop stopped when exiting gracefully (probably caused by a race condition):",
                    exc_info=e,
                )
            except Exception as e:
                logger.critical(
                    "Error when exiting gracefully (this is a bug, please report it):",
                    exc_info=e,
                )
                force_quit()
            else:
                break
        else:
            force_quit()
        logger.log(
            log.INFO if exit_code == 0 else log.ERROR, f"Exited with code {exit_code}"
        )
        exit(exit_code)


if __name__ == "__main__":
    main()
