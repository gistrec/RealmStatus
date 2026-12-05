"""Publish static custom emoji through the Telegram Bot API."""

import asyncio
import hashlib
import json
import logging
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from telethon import TelegramClient, errors, functions, types

from .images import EmojiImage, EmojiImages
from .settings import EmojiSettings

logger = logging.getLogger(__name__)
PACK_LIMIT = 200
INITIAL_PACK_LIMIT = 50


class EmojiPackError(RuntimeError):
    def __init__(self, message: str, *, retry_after: int = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TelegramEmojiAPI:
    def __init__(self, token: str, owner_id: int, name: str) -> None:
        self.token = token
        self.owner_id = owner_id
        self.name = name

    def call(
        self, method: str, data: dict[str, Any], images: dict[str, bytes] | None = None
    ) -> Any:
        files = {
            key: (f"{key}.png", content, "image/png") for key, content in (images or {}).items()
        }
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{self.token}/{method}",
                data=data,
                files=files,
                timeout=(5, 20),
                allow_redirects=False,
            )
            body = response.json()
        except (requests.RequestException, ValueError) as error:
            raise EmojiPackError(f"Telegram API недоступен ({type(error).__name__}).") from None
        if not body.get("ok"):
            reason = str(body.get("description", "неизвестная ошибка"))
            raise EmojiPackError(
                f"{method}: {reason.replace(self.token, '[token]')}",
                retry_after=body.get("parameters", {}).get("retry_after", 0),
            )
        return body["result"]

    def get(self) -> dict[str, Any] | None:
        try:
            return self.call("getStickerSet", {"name": self.name})
        except EmojiPackError as error:
            if "STICKERSET_INVALID" in str(error).upper():
                return None
            raise

    @staticmethod
    def _sticker(asset: "PackAsset", attachment: str) -> dict[str, Any]:
        return {
            "sticker": f"attach://{attachment}",
            "format": "static",
            "emoji_list": [asset.image.alt],
            "keywords": asset.keywords,
        }

    def create(self, title: str, assets: list["PackAsset"]) -> None:
        stickers = []
        images = {}
        for index, asset in enumerate(assets):
            attachment = f"emoji_{index}"
            stickers.append(self._sticker(asset, attachment))
            images[attachment] = asset.content
        data = {
            "name": self.name, "user_id": self.owner_id, "title": title,
            "sticker_type": "custom_emoji", "stickers": json.dumps(stickers),
        }
        self.call("createNewStickerSet", data, images)

    def upload(self, asset: "PackAsset", *, old_file: str | None = None) -> None:
        data = {
            "name": self.name, "user_id": self.owner_id,
            "sticker": json.dumps(self._sticker(asset, "image")),
        }
        method = "addStickerToSet"
        if old_file is not None:
            data["old_sticker"] = old_file
            method = "replaceStickerInSet"
        self.call(method, data, {"image": asset.content})

    def label(self, asset: "PackAsset", file_id: str) -> None:
        self.call(
            "setStickerKeywords",
            {"sticker": file_id, "keywords": json.dumps(asset.keywords)},
        )


@dataclass(frozen=True)
class PackAsset:
    image: EmojiImage
    content: bytes
    marker: str
    digest: str

    @classmethod
    def read(cls, image: EmojiImage) -> "PackAsset":
        content = image.path.read_bytes()
        key = hashlib.sha256(image.path.stem.encode()).hexdigest()[:20]
        digest = hashlib.sha256(image.alt.encode() + content).hexdigest()
        return cls(image, content, f"rs{key}{digest[:20]}", digest)

    @property
    def key(self) -> str:
        return self.marker[:22]

    @property
    def keywords(self) -> list[str]:
        return [self.marker, self.image.keyword[:20]]

    @property
    def legacy_key(self) -> tuple[str, str]:
        keyword = self.image.keyword[:48].casefold() if self.image.game else self.image.alt
        return self.image.alt, keyword


class RemotePack:
    def __init__(self, sticker_set) -> None:
        self.exists = sticker_set is not None
        self.size = len(sticker_set.documents) if sticker_set else 0
        self.marked: dict[str, tuple[str, int]] = {}
        self.legacy: dict[tuple[str, str], set[int]] = defaultdict(set)
        if sticker_set is None:
            return

        keywords = {entry.document_id: entry.keyword for entry in sticker_set.keywords}
        for document in sticker_set.documents:
            alt = next(
                (
                    attribute.alt for attribute in document.attributes
                    if isinstance(attribute, types.DocumentAttributeCustomEmoji)
                ),
                None,
            )
            if alt is None:
                continue
            words = [word.casefold() for word in keywords.get(document.id, [])]
            marker = next(
                (
                    word for word in words
                    if len(word) == 42 and word.startswith("rs")
                    and all(char in "0123456789abcdef" for char in word[2:])
                ),
                None,
            )
            if marker is not None:
                self.marked[marker[:22]] = (marker, document.id)
                continue
            self.legacy[alt, alt].add(document.id)
            for word in words:
                self.legacy[alt, word].add(document.id)

    def find(self, asset: PackAsset, unique_legacy_key: bool) -> tuple[str | None, int | None]:
        if asset.key in self.marked:
            return self.marked[asset.key]
        matches = self.legacy.get(asset.legacy_key, set())
        if unique_legacy_key and len(matches) == 1:
            return None, next(iter(matches))
        return None, None


class EmojiPack:
    def __init__(
        self, settings: EmojiSettings, work_dir: Path, token: str, client: TelegramClient,
        *, minecraft_names: Callable[[], tuple[str, ...]] = tuple,
    ) -> None:
        self.settings = settings
        self.work_dir = work_dir
        self.images = EmojiImages(settings, work_dir)
        self.minecraft_names = minecraft_names
        self._token = token
        self._client = client
        self.icons: dict[str, tuple[int, str]] = {}
        self.heads: dict[tuple[str, str], int] = {}
        self.lock = asyncio.Lock()
        self.sync_requested = asyncio.Event()
        self.next_sync_at = 0.0
        self.retry_at = 0.0
        self.synced_names: tuple[str, ...] = ()
        self.ready = False

    async def _remote(self, name: str) -> RemotePack:
        try:
            result = await self._client(functions.messages.GetStickerSetRequest(
                types.InputStickerSetShortName(name), hash=0
            ))
        except errors.StickersetInvalidError:
            return RemotePack(None)
        except errors.FloodWaitError as error:
            raise EmojiPackError("Telegram ограничил частоту обновлений набора.", retry_after=error.seconds) from error
        except errors.RPCError as error:
            raise EmojiPackError(f"Не удалось получить набор Telegram ({type(error).__name__}).") from error
        if not getattr(result.set, "emojis", False):
            raise EmojiPackError("Это имя занято набором другого типа.")
        return RemotePack(result)

    def _prepare(self, minecraft_names: tuple[str, ...] = ()) -> list[PackAsset]:
        return [PackAsset.read(image) for image in self.images.prepare(minecraft_names)]

    async def _publish(self, name: str, assets: list[PackAsset]) -> tuple[int, int, bool]:
        remote = await self._remote(name)
        legacy_keys = Counter(asset.legacy_key for asset in assets)
        api = TelegramEmojiAPI(self._token, self.settings.owner_id, name)
        created = 0
        if not remote.exists and assets:
            initial = assets[:INITIAL_PACK_LIMIT]
            try:
                await asyncio.to_thread(api.create, self.settings.title, initial)
            except EmojiPackError as error:
                if any(code in str(error).lower() for code in ("user not found", "peer_id_invalid")):
                    raise EmojiPackError(
                        "Владелец из emoji_pack.owner_id должен отправить /start боту в личке."
                    ) from error
                raise
            created = len(initial)
            remote = await self._remote(name)
            if not remote.exists:
                raise EmojiPackError("Новый набор пока не виден в Telegram. Повторю проверку.", retry_after=2)
        self._apply_remote(remote, assets, legacy_keys)
        legacy_state = self.work_dir / f"{name.lower()}.json"
        legacy_digests = (
            set(json.loads(legacy_state.read_bytes())) if legacy_state.is_file() else set()
        )
        files = None
        size = remote.size
        added = replaced = 0
        full = False
        relabeled = False
        for asset in assets[created:]:
            marker, old_id = remote.find(asset, legacy_keys[asset.legacy_key] == 1)
            if marker == asset.marker:
                continue
            old_file = None
            if old_id is not None:
                if files is None:
                    sticker_set = await asyncio.to_thread(api.get)
                    if sticker_set is None:
                        raise EmojiPackError("Набор исчез во время синхронизации.")
                    files = {
                        int(sticker["custom_emoji_id"]): sticker["file_id"]
                        for sticker in sticker_set["stickers"] if sticker.get("custom_emoji_id")
                    }
                old_file = files.get(old_id)
                if old_file is None:
                    raise EmojiPackError("Telegram вернул разные версии набора. Повторю проверку позже.")
                if marker is None and asset.digest in legacy_digests:
                    await asyncio.to_thread(api.label, asset, old_file)
                    relabeled = True
                    continue
            elif size >= PACK_LIMIT:
                full = True
                continue

            await asyncio.to_thread(api.upload, asset, old_file=old_file)
            if old_file is not None:
                replaced += 1
            else:
                added += 1
                size += 1

        if added or replaced or relabeled:
            remote = await self._remote(name)
            self._apply_remote(remote, assets, legacy_keys)
        return created + added, replaced, full

    def _apply_remote(self, remote: RemotePack, assets: list[PackAsset], legacy_keys: Counter) -> None:
        icons = {}
        heads = {}
        for asset in assets:
            _, document_id = remote.find(asset, legacy_keys[asset.legacy_key] == 1)
            if document_id is None:
                continue
            image = asset.image
            if image.game is None:
                icons[image.keyword] = (document_id, image.alt)
            else:
                heads[image.game, image.keyword.casefold()] = document_id
        self.icons, self.heads = icons, heads

    async def sync(self, username: str, *, automatic: bool = False) -> str | None:
        name = f"{self.settings.prefix}_by_{username}"
        if len(name) > 64 or "__" in name:
            raise EmojiPackError("Недопустимое имя набора. Проверьте emoji_pack.prefix и имя бота.")
        if not automatic and self.lock.locked():
            return "Набор эмодзи уже обновляется."
        async with self.lock:
            now = time.monotonic()
            if now < self.retry_at:
                raise EmojiPackError("Telegram временно ограничил обновления набора.")
            names = self.minecraft_names()
            if automatic and not self.sync_requested.is_set() and now < self.next_sync_at:
                if not self.ready:
                    raise EmojiPackError("Ожидаю повторной синхронизации набора эмодзи.")
                if names == self.synced_names:
                    return None
            self.sync_requested.clear()
            self.ready = False
            try:
                assets = await asyncio.to_thread(self._prepare, names)
                added, replaced, full = await self._publish(name, assets)
            except EmojiPackError as error:
                self.retry_at = time.monotonic() + error.retry_after
                raise
            finally:
                self.next_sync_at = time.monotonic() + self.settings.refresh_seconds
            self.synced_names = names
            self.ready = True
        limit = "\nВ наборе достигнут лимит Telegram." if full else ""
        return f"Набор эмодзи: https://t.me/addemoji/{name}\nДобавлено: {added}, обновлено: {replaced}{limit}"
