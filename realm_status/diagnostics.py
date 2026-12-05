"""Collect game health and process resources on demand."""

import asyncio
import logging
import shutil
import subprocess

from .games import LOCAL_HOSTS
from .sources.local import MinecraftServer, TerrariaServer
from .sources.minecraft_metrics import tick_metrics
from .status import Game

logger = logging.getLogger(__name__)


def _process_resources(port: int, executable: str) -> str | None:
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        listeners = subprocess.run(
            [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True, text=True, timeout=2,
        )
        pids = set(listeners.stdout.split())
        if listeners.returncode or len(pids) != 1:
            return None
        pid = pids.pop()
        if not pid.isdecimal():
            return None
        stats = subprocess.run(
            ["/bin/ps", "-ww", "-p", pid, "-o", "%cpu=,rss=,etime=,command="],
            capture_output=True, text=True, timeout=2,
        )
        cpu, rss, uptime, command = stats.stdout.split(maxsplit=3)
        if stats.returncode or executable not in command.casefold():
            return None
        return f"CPU {float(cpu):.1f}% · RAM {int(rss) / 1024:.0f} МиБ · аптайм {uptime}"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _remote_metrics(alias: str) -> list[str]:
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
             "-o", "ConnectTimeout=3", "--", alias],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=9,
        )
        return result.stdout.splitlines() if result.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        return []


async def _minecraft_status(source: MinecraftServer) -> list[str]:
    try:
        status = await source.server.async_status(tries=1)
    except ConnectionRefusedError:
        return ["Сервер выключен"]
    except (OSError, ValueError):
        return ["Игровой сервер не ответил"]

    lines = [f"Работает · игроков {status.players.online} · отклик {status.latency:.0f} мс"]
    endpoint = source.server.address
    if source.metrics_ssh:
        metrics = await asyncio.to_thread(_remote_metrics, source.metrics_ssh)
        return lines + (metrics or ["Метрики VPS недоступны"])
    if endpoint.host not in LOCAL_HOSTS:
        return lines

    resources = asyncio.to_thread(_process_resources, endpoint.port, "java")
    if source.history is not None:
        usage, (tps, mspt) = await asyncio.gather(
            resources, asyncio.to_thread(tick_metrics, source.history.directory)
        )
    else:
        usage, (tps, mspt) = await resources, (None, None)
    ticks = []
    if tps is not None:
        ticks.append(f"TPS (1 мин) {tps}")
    if mspt is not None:
        ticks.append(f"MSPT (5 с) {mspt} мс")
    if ticks:
        lines.append(" · ".join(ticks))
    if usage:
        lines.append(usage)
    return lines


async def _game_report(game: Game) -> str:
    source = game.source
    try:
        if isinstance(source, MinecraftServer):
            lines = await _minecraft_status(source)
        elif isinstance(source, TerrariaServer):
            listening, status = await source.probe()
            if listening:
                summary = (
                    f"Работает · игроков {status.count}"
                    if status.count is not None else "Игровой порт отвечает"
                )
                lines = [summary]
                if source.host in LOCAL_HOSTS:
                    usage = await asyncio.to_thread(_process_resources, source.port, "tmodloader")
                    if usage:
                        lines.append(usage)
            else:
                lines = [status.note]
        else:
            status = await source.read()
            summary = status.note or (
                f"Источник отвечает · игроков {status.count}"
                if status.count is not None else "Статус недоступен"
            )
            lines = [summary]
    except Exception as error:
        logger.warning("Диагностика сервера недоступна (%s).", type(error).__name__)
        lines = ["Статус недоступен"]
    return "\n".join((game.title, *lines))


async def server_report(games: tuple[Game, ...]) -> str:
    if not games:
        return "Все игры отключены в конфигурации."
    reports = await asyncio.gather(*(_game_report(game) for game in games))
    return "\n\n".join(reports)
