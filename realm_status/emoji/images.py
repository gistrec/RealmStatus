"""Collect original icons and player heads, then render Telegram-ready PNGs."""

import base64
import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit
from uuid import UUID

import requests
from PIL import Image

from ..status import PLAYER_EMOJI
from .settings import EmojiSettings

logger = logging.getLogger(__name__)
STATIC_ICONS = {
    "minecraft.icns": ("minecraft", "🎮", False),
    "terraria.icns": ("terraria", "🌳", False),
    "stardew.png": ("stardew", "🌾", False),
    "minecraft-heart-full.png": ("minecraft-heart-full", "❤️", True),
    "minecraft-heart-empty.png": ("minecraft-heart-empty", "🤍", True),
    "minecraft-clock.png": ("minecraft-clock", "🕒", True),
}
SKIN_PATH = re.compile(r"/texture/([a-f0-9]{32,64})")
AVATAR_PATH = re.compile(r"/player-avatars/([a-zA-Z0-9_-]+\.png)")
MAX_TEXTURE_BYTES = 1_000_000
JAVA_NAME = re.compile(r"[a-zA-Z0-9_]{1,16}")


@dataclass(frozen=True)
class EmojiImage:
    path: Path
    alt: str
    keyword: str
    game: str | None = None


class EmojiImages:
    def __init__(self, settings: EmojiSettings, work_dir: Path) -> None:
        self.settings = settings
        self.work_dir = work_dir
        self.minecraft_ids: dict[str, str] = {}
        self.minecraft_retry: dict[str, float] = {}

    def prepare(self, minecraft_names: tuple[str, ...] = ()) -> list[EmojiImage]:
        images = []
        for filename, (key, alt, pixel_art) in STATIC_ICONS.items():
            path = self.settings.source_dir / filename
            with Image.open(path) as icon:
                images.append(self._save(icon, key, alt, key, pixel_art=pixel_art))
        images.extend(self._minecraft_heads(minecraft_names))
        images.extend(self._terraria_heads())
        return images

    def _save(
        self, image: Image.Image, key: str, alt: str, keyword: str,
        *, game: str | None = None, pixel_art: bool = False,
    ) -> EmojiImage:
        image = image.convert("RGBA")
        bounds = image.getbbox()
        if not bounds:
            raise ValueError("Изображение полностью прозрачное.")
        image = image.crop(bounds)
        if (pixel_art or game is not None) and max(image.size) <= 96:
            factor = 96 // max(image.size)
            image = image.resize(
                (image.width * factor, image.height * factor), Image.Resampling.NEAREST
            )
        else:
            image.thumbnail((96, 96), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (100, 100))
        canvas.paste(image, ((100 - image.width) // 2, (100 - image.height) // 2))
        output = self.work_dir / "png" / f"{key}.png"
        output.parent.mkdir(parents=True, exist_ok=True)
        buffer = BytesIO()
        canvas.save(buffer, format="PNG", optimize=True)
        content = buffer.getvalue()
        if not output.exists() or output.read_bytes() != content:
            with NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
                temporary.write(content)
            Path(temporary.name).replace(output)
        return EmojiImage(output, alt, keyword, game)

    def _texture(self, value: str) -> bytes:
        decoded = json.loads(base64.b64decode(value, validate=True))
        target = urlsplit(decoded["textures"]["SKIN"]["url"])
        match = SKIN_PATH.fullmatch(target.path)
        if target.hostname != "textures.minecraft.net" or not match:
            raise ValueError("Неизвестный адрес текстуры Minecraft.")
        cache = self.work_dir / "skins" / f"{match[1]}.png"
        if cache.is_file():
            return cache.read_bytes()
        raw = self._download_skin(f"https://textures.minecraft.net/texture/{match[1]}")
        self._write_skin(cache, raw)
        return raw

    @staticmethod
    def _download_skin(url: str) -> bytes:
        with requests.get(
            url,
            timeout=(4, 8),
            stream=True,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            raw = response.raw.read(MAX_TEXTURE_BYTES + 1)
        if len(raw) > MAX_TEXTURE_BYTES:
            raise ValueError("Текстура Minecraft превышает ожидаемый размер.")
        with Image.open(BytesIO(raw)) as texture:
            texture.verify()
        return raw

    @staticmethod
    def _write_skin(cache: Path, raw: bytes) -> None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=cache.parent, delete=False) as temporary:
            temporary.write(raw)
        Path(temporary.name).replace(cache)

    @staticmethod
    def _head(raw: bytes) -> Image.Image:
        with Image.open(BytesIO(raw)) as texture:
            if texture.width < 64 or texture.width % 64:
                raise ValueError("Неподдерживаемый размер текстуры Minecraft.")
            scale = texture.width // 64
            if texture.height not in (32 * scale, 64 * scale):
                raise ValueError("Неподдерживаемый размер текстуры Minecraft.")
            skin = texture.convert("RGBA")
            head = skin.crop(tuple(point * scale for point in (8, 8, 16, 16)))
            hat = skin.crop(tuple(point * scale for point in (40, 8, 48, 16)))
            # Legacy 64×32 skins can store an unused opaque hat region.
            if texture.height == 64 * scale or hat.getchannel("A").getextrema()[0] < 255:
                head.alpha_composite(hat)
            return head

    def _minecraft_heads(self, known_names: tuple[str, ...]) -> list[EmojiImage]:
        images = {}
        local_ids = {}
        for file in sorted(self.settings.minecraft_skins.glob("*.playerskin")):
            try:
                player = json.loads(file.read_bytes())
                player_id = UUID(player["uniqueId"]).hex
                name = str(player.get("lastKnownName") or player_id)
                key = self._head_key(name, player_id)
                local_ids[name.casefold()] = key
                head = self._head(self._texture(player["value"]))
                images[name.casefold()] = self._save(head, key, PLAYER_EMOJI, name, game="minecraft")
            except (OSError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                logger.warning("Пропущен скин Minecraft %s (%s).", file.stem, type(error).__name__)
        known = {name.casefold(): name for name in known_names}
        missing = [(key, name) for key, name in known.items() if key not in images]
        if missing:
            with ThreadPoolExecutor(max_workers=4) as workers:
                jobs = [workers.submit(self._fallback_head, name, local_ids.get(key)) for key, name in missing]
                for (key, _), job in zip(missing, jobs):
                    image = job.result()
                    if image is not None:
                        images[key] = image
        return list(images.values())

    def _head_key(self, name: str, player_id: str | None = None) -> str:
        digest = hashlib.sha256(name.casefold().encode()).hexdigest()[:24]
        fallback = f"minecraft-remote-{digest}"
        if player_id is None or (self.work_dir / "png" / f"{fallback}.png").is_file():
            return fallback
        return f"minecraft-{player_id}"

    def _fallback_head(self, name: str, key: str | None) -> EmojiImage | None:
        key = key or self._head_key(name)
        cache = self.work_dir / "skins" / f"{key}.png"
        nickname = name.casefold()
        now = time.monotonic()
        if self.minecraft_retry.get(nickname, 0) <= now:
            try:
                raw = self._remote_skin(name)
                if raw is not None:
                    head = self._head(raw)
                    image = self._save(head, key, PLAYER_EMOJI, name, game="minecraft")
                    if not cache.is_file() or cache.read_bytes() != raw:
                        self._write_skin(cache, raw)
                    return image
                self.minecraft_retry[nickname] = now + 600
            except (OSError, ValueError, KeyError, TypeError, requests.RequestException) as error:
                self.minecraft_retry[nickname] = now + 60
                logger.debug("Внешний скин Minecraft %s недоступен (%s).", name, type(error).__name__)
        path = self.work_dir / "png" / f"{key}.png"
        if path.is_file():
            return EmojiImage(path, PLAYER_EMOJI, name, "minecraft")
        if cache.is_file():
            try:
                return self._save(self._head(cache.read_bytes()), key, PLAYER_EMOJI, name, game="minecraft")
            except (OSError, ValueError):
                pass
        return None

    @staticmethod
    def _profile(url: str) -> dict:
        with requests.get(url, timeout=(3, 5), allow_redirects=False) as response:
            if response.status_code in (204, 404):
                return {}
            response.raise_for_status()
            return response.json()

    def _remote_skin(self, name: str) -> bytes | None:
        bedrock = name.startswith(self.settings.minecraft_bedrock_prefix)
        key = name.casefold()
        player_id = self.minecraft_ids.get(key)
        if bedrock:
            gamertag = name.removeprefix(self.settings.minecraft_bedrock_prefix)
            if not gamertag or len(gamertag) > 16:
                return None
            if player_id is None:
                tags = tuple(dict.fromkeys((gamertag, gamertag.replace("_", " "))))
                for tag in tags:
                    xuid = self._profile(f"https://api.geysermc.org/v2/xbox/xuid/{quote(tag, safe='')}").get("xuid")
                    if xuid is not None and str(xuid).isascii() and str(xuid).isdigit():
                        player_id = self.minecraft_ids[key] = str(xuid)
                        break
            if player_id is None:
                return None
            value = self._profile(f"https://api.geysermc.org/v2/skin/{player_id}").get("value")
            return self._texture(value) if value else None
        if not JAVA_NAME.fullmatch(name):
            return None
        if player_id is None:
            profile = self._profile(f"https://api.minecraftservices.com/minecraft/profile/lookup/name/{name}")
            if not profile.get("id"):
                return None
            player_id = self.minecraft_ids[key] = UUID(profile["id"]).hex
        return self._download_skin(f"https://minotar.net/skin/{player_id}")

    def _terraria_heads(self) -> list[EmojiImage]:
        history = self.settings.terraria_data / "player-history.json"
        if not history.is_file():
            return []
        try:
            players = json.loads(history.read_bytes())["players"]
            if not isinstance(players, dict):
                raise ValueError("Некорректная история Terraria.")
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("История Terraria недоступна (%s).", type(error).__name__)
            return []
        images = []
        for player in players.values():
            if not isinstance(player, dict):
                continue
            match = AVATAR_PATH.fullmatch(urlsplit(str(player.get("avatar_url") or "")).path)
            if not match:
                continue
            filename = match[1]
            try:
                with Image.open(self.settings.terraria_data / "player-avatars" / filename) as head:
                    images.append(self._save(
                        head, f"terraria-{Path(filename).stem}", PLAYER_EMOJI,
                        str(player.get("name") or "Terraria"), game="terraria",
                    ))
            except (OSError, ValueError) as error:
                logger.warning("Пропущен аватар Terraria %s (%s).", filename, type(error).__name__)
        return images
