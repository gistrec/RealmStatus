"""Resolve the target peer, edit its status message and handle admin commands."""

import asyncio
import logging
import re
import time
from collections.abc import Callable

from telethon import Button, TelegramClient, errors, events, functions, types, utils
from telethon.extensions import html
from telethon.tl.types import MessageEntityCustomEmoji

from .control import ServerControl, TunnelControl
from .diagnostics import server_report
from .emoji.pack import EmojiPack, EmojiPackError
from .games import GAME_ID
from .pagination import status_pages
from .settings import TelegramSettings
from .status import PLAYER_EMOJI, StatusBoard

logger = logging.getLogger(__name__)
COMMAND = re.compile(
    rf"/(help|status|status_repost|health|emoji_sync|tunnel_restart|{GAME_ID.pattern}_(?:start|stop))"
    r"(?:@([A-Za-z0-9_]+))?"
)
START = re.compile(r"/start(?:@([A-Za-z0-9_]+))?(?: [A-Za-z0-9_-]+)?", re.IGNORECASE)
PLAYER_HEAD_TAG = re.compile(rf'<tg-emoji emoji-id="\d+">{PLAYER_EMOJI}</tg-emoji> ')
CUSTOM_EMOJI_ERRORS = (
    errors.DocumentInvalidError,
    errors.EmojiInvalidError,
    errors.EntityBoundsInvalidError,
    errors.PremiumAccountRequiredError,
)



class TelegramBot:
    def __init__(
        self,
        client: TelegramClient,
        config: TelegramSettings,
        board: StatusBoard,
        controls: dict[str, ServerControl],
        tunnel: TunnelControl | None = None,
        emoji_pack: EmojiPack | None = None,
    ) -> None:
        self.client = client
        self.config = config
        self.board = board
        self.controls = controls
        self.tunnel = tunnel
        self.emoji_pack = emoji_pack
        self.custom_emoji_rejected = False
        self.emoji_snapshot = None
        self.refresh = asyncio.Event()
        self.target_peer = None
        self.username = ""
        self.pages: tuple[str, ...] = ()
        self.page = 0
        self.page_lock = asyncio.Lock()

    async def _target(self):
        if self.target_peer is None:
            reference = self.config.chat_username or self.config.chat_id
            peer = await self.client.get_input_entity(reference)
            if utils.get_peer_id(peer) != self.config.chat_id:
                raise ValueError("telegram.chat_username points to a different chat")
            self.target_peer = peer
        return self.target_peer

    async def _publish(self) -> None:
        status = None
        next_status_at = 0.0
        pending = False
        pack = self.emoji_pack
        while True:
            requested = self.refresh.is_set()
            self.refresh.clear()
            try:
                if requested or status is None or time.monotonic() >= next_status_at:
                    status = await self.board.collect()
                    next_status_at = time.monotonic() + self.config.interval
                    pending = True
                if pack:
                    await pack.sync(self.username, automatic=True)
                snapshot = (pack.icons, pack.heads) if pack else None
                emoji_changed = snapshot != self.emoji_snapshot
                if emoji_changed:
                    self.custom_emoji_rejected = False
                    self.emoji_snapshot = snapshot
                if pending or emoji_changed:
                    icons, heads = snapshot if snapshot and not self.custom_emoji_rejected else (None, None)
                    pages = status_pages(self.board.format(status, icons, heads))
                    async with self.page_lock:
                        self.pages = pages
                        self.page = min(self.page, len(pages) - 1)
                        await self._show_page(await self._target())
                    pending = False
            except errors.MessageNotModifiedError:
                pending = False
            except EmojiPackError as error:
                logger.warning("Статус ждёт синхронизации эмодзи: %s", error)
            except errors.FloodWaitError as error:
                await asyncio.sleep(error.seconds + 1)
            except (
                errors.MessageAuthorRequiredError,
                errors.MessageIdInvalidError,
                errors.MessageEditTimeExpiredError,
                errors.ChatAdminRequiredError,
                errors.ChatWriteForbiddenError,
            ) as error:
                logger.error(
                    "Cannot edit configured message %s in chat %s (%s)",
                    self.config.message_id, self.config.chat_id, type(error).__name__,
                )
            except ValueError:
                logger.warning(
                    "Cannot resolve chat %s. Check its username or mention the bot in that chat.",
                    self.config.chat_id,
                )
            except (OSError, errors.RPCError) as error:
                logger.warning("Telegram update failed (%s)", type(error).__name__)

            now = time.monotonic()
            delay = max(0, next_status_at - now) if status is not None else self.config.interval
            if pack:
                next_emoji_at = max(pack.next_sync_at, pack.retry_at)
                if next_emoji_at > now:
                    delay = min(delay, next_emoji_at - now)
            try:
                await asyncio.wait_for(self.refresh.wait(), timeout=delay)
            except TimeoutError:
                pass

    def _page_buttons(self, page: int):
        buttons = []
        if page > 0:
            buttons.append(Button.inline("‹ Назад", f"roster:{page - 1}"))
        if page + 1 < len(self.pages):
            buttons.append(Button.inline("Далее ›", f"roster:{page + 1}"))
        return buttons or None

    async def _show_page(self, peer) -> None:
        await self._edit_status(peer, self.pages[self.page], self._page_buttons(self.page))

    async def _send_status(self, peer):
        message = self.pages[0]
        buttons = self._page_buttons(0)
        text, entities = html.parse(message)
        try:
            return await self.client.send_message(
                peer, text, formatting_entities=entities, buttons=buttons, link_preview=False,
            )
        except CUSTOM_EMOJI_ERRORS:
            if not any(isinstance(entity, MessageEntityCustomEmoji) for entity in entities):
                raise
        text, entities = html.parse(PLAYER_HEAD_TAG.sub("", message))
        plain = [entity for entity in entities if not isinstance(entity, MessageEntityCustomEmoji)]
        return await self.client.send_message(
            peer, text, formatting_entities=plain, buttons=buttons, link_preview=False,
        )

    async def _repost_status(self) -> str | None:
        previous_id = self.config.message_id
        async with self.page_lock:
            if previous_id != self.config.message_id:
                return "Сообщение с онлайном уже заменено."
            if self.config.config_path is None:
                return "Для переотправки нужен локальный games.toml."
            if not self.pages:
                self.refresh.set()
                return "Статус ещё собирается. Повторите команду после первого обновления."

            new_message = None
            try:
                peer = await self._target()
                previous = await self.client.get_messages(peer, ids=previous_id)
                if previous and previous.chat_id != self.config.chat_id:
                    raise ValueError("Прежнее сообщение принадлежит другому чату.")
                new_message = await self._send_status(peer)
                await self.client.pin_message(peer, new_message.id, notify=False)
                self.config = self.config.replace_message_id(new_message.id)
            except (OSError, ValueError, errors.RPCError) as error:
                logger.warning("Не удалось заменить сообщение с онлайном: %s", type(error).__name__)
                if new_message is not None:
                    try:
                        await self.client.delete_messages(peer, [new_message.id], revoke=True)
                    except (OSError, errors.RPCError):
                        logger.warning("Не удалось убрать новое сообщение №%s.", new_message.id)
                        return f"ID статуса не изменился. Новое сообщение №{new_message.id} нужно удалить вручную."
                return "Не удалось отправить, закрепить или сохранить новый статус. Проверьте журнал бота."

            self.page = 0
            self.refresh.set()
            if previous:
                try:
                    await self.client.delete_messages(peer, [previous_id], revoke=True)
                except (OSError, errors.RPCError) as error:
                    logger.warning(
                        "Не удалось удалить прежнее сообщение №%s: %s.",
                        previous_id, type(error).__name__,
                    )
                    return f"Новый статус закреплён. Прежнее сообщение №{previous_id} нужно удалить вручную."
            return None

    async def on_roster_page(self, event: events.CallbackQuery.Event) -> None:
        if event.chat_id != self.config.chat_id or event.message_id != self.config.message_id:
            return
        page = int(event.pattern_match.group(1))
        await event.answer()
        async with self.page_lock:
            if event.message_id != self.config.message_id:
                return
            if page >= len(self.pages) or page == self.page:
                return
            previous_page = self.page
            self.page = page
            try:
                await self._show_page(await self._target())
            except errors.MessageNotModifiedError:
                pass
            except (OSError, ValueError, errors.RPCError) as error:
                self.page = previous_page
                logger.warning("Cannot open roster page (%s)", type(error).__name__)

    async def _edit_status(self, peer, message: str, buttons) -> None:
        text, entities = html.parse(message)
        custom = [entity for entity in entities if isinstance(entity, MessageEntityCustomEmoji)]
        try:
            edited = await self.client.edit_message(
                peer, self.config.message_id, text, formatting_entities=entities, buttons=buttons,
            )
        except CUSTOM_EMOJI_ERRORS:
            if not custom:
                raise
        else:
            if not custom or not isinstance(edited, types.Message):
                return
            returned = [
                entity for entity in edited.entities or () if isinstance(entity, MessageEntityCustomEmoji)
            ]
            if returned == custom:
                return
        self.custom_emoji_rejected = True
        logger.warning("Telegram не сохранил пользовательские эмодзи в сообщении с онлайном.")
        text, plain = html.parse(PLAYER_HEAD_TAG.sub("", message))
        plain = [entity for entity in plain if not isinstance(entity, MessageEntityCustomEmoji)]
        await self.client.edit_message(
            peer, self.config.message_id, text, formatting_entities=plain, buttons=buttons,
        )

    def _commands(self) -> list[types.BotCommand]:
        commands = [
            types.BotCommand("help", "Показать команды"),
            types.BotCommand("status", "Обновить сообщение с онлайном"),
            types.BotCommand("health", "Проверить серверы, TPS, CPU и память"),
        ]
        if self.config.config_path is not None:
            commands.append(types.BotCommand("status_repost", "Опубликовать и закрепить новый статус"))
        if self.emoji_pack is not None:
            commands.append(types.BotCommand("emoji_sync", "Обновить набор эмодзи и получить ссылку"))
        for game in self.controls:
            commands.extend((
                types.BotCommand(f"{game}_start", f"Запустить сервер {game}"),
                types.BotCommand(f"{game}_stop", f"Остановить сервер {game}"),
            ))
        if self.tunnel is not None:
            commands.extend((
                types.BotCommand("tunnel_start", "Запустить FRPC"),
                types.BotCommand("tunnel_stop", "Остановить FRPC"),
                types.BotCommand("tunnel_restart", "Перезапустить FRPC"),
            ))
        return commands

    def _help_text(self) -> str:
        return "\n".join(f"/{item.command} — {item.description}" for item in self._commands())

    async def _sync_command_menu(self) -> None:
        commands = self._commands()[:100]
        peers = self.config.control_chat_ids | self.config.allowed_user_ids
        for peer_id in sorted(peers):
            try:
                if peer_id == self.config.chat_id:
                    peer = await self._target()
                else:
                    peer = await self.client.get_input_entity(peer_id)
                if utils.get_peer_id(peer) != peer_id:
                    raise ValueError("Command menu resolved to a different peer")
                await self.client(functions.bots.SetBotCommandsRequest(
                    scope=types.BotCommandScopePeer(peer), lang_code="", commands=commands,
                ))
            except (OSError, ValueError, errors.RPCError) as error:
                logger.warning("Не удалось обновить меню команд для чата %s (%s).", peer_id, type(error).__name__)

    async def on_message(self, event: events.NewMessage.Event) -> None:
        if event.chat_id == self.config.chat_id and self.target_peer is None:
            peer = await event.get_input_chat()
            if peer is not None:
                self.target_peer = peer
                self.refresh.set()

        if event.fwd_from is not None or event.via_bot_id is not None:
            return
        command_text = event.raw_text.strip()
        if self.emoji_pack and event.is_private and event.sender_id == self.emoji_pack.settings.owner_id:
            start = START.fullmatch(command_text)
            if start and (start[1] is None or start[1].lower() == self.username):
                self.emoji_pack.sync_requested.set()
                self.refresh.set()
                return
        if not self.config.allows_command(event.chat_id, event.sender_id, is_private=event.is_private):
            return
        match = COMMAND.fullmatch(command_text)
        if match is None:
            return
        command, username = match.groups()
        if username is not None and username.lower() != self.username:
            return
        if command == "help":
            await event.reply(self._help_text(), parse_mode=None)
            return
        if command == "status":
            self.refresh.set()
            await event.reply("Запросил обновление сообщения с онлайном.", parse_mode=None)
            return
        if command == "health":
            await event.reply(await server_report(self.board.games), parse_mode=None)
            return
        if command == "status_repost":
            result = await self._repost_status()
            if result is not None or event.chat_id != self.config.chat_id:
                await event.reply(
                    result or "Новое сообщение с онлайном закреплено. Бот будет обновлять его.",
                    parse_mode=None,
                )
            return
        if command == "emoji_sync":
            result = "Публикация набора эмодзи отключена в конфигурации."
            if self.emoji_pack is not None:
                try:
                    result = await self.emoji_pack.sync(self.username)
                except (EmojiPackError, OSError, ValueError) as error:
                    logger.warning("Не удалось обновить набор эмодзи: %s", error)
                    result = "Не удалось обновить набор эмодзи. Проверьте журнал бота."
                self.refresh.set()
            await event.reply(result, parse_mode=None, link_preview=False)
            return

        game, action = command.rsplit("_", 1)
        control = self.tunnel if game == "tunnel" else self.controls.get(game)
        if control is None:
            message = (
                "Управление туннелем отключено в конфигурации."
                if game == "tunnel"
                else "Управление этой игрой отключено в конфигурации."
            )
            await event.reply(message, parse_mode=None)
            return
        result = await control.run(action)
        self.refresh.set()
        await event.reply(result, parse_mode=None)

    async def run(self, token: str, *, on_ready: Callable[[], None] | None = None) -> None:
        await self.client.start(bot_token=token)
        account = await self.client.get_me()
        token_id = int(token.split(":", 1)[0])
        if not account.bot or account.id != token_id:
            raise ValueError("Telethon-сессия принадлежит другому аккаунту.")
        self.username = account.username.lower()
        self.client.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(
            self.on_roster_page, events.CallbackQuery(pattern=rb"^roster:(\d+)$")
        )
        background = [
            asyncio.create_task(self._publish()),
            asyncio.create_task(self._sync_command_menu()),
        ]
        try:
            if on_ready is not None:
                on_ready()
            await self.client.run_until_disconnected()
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await self.client.disconnect()
