"""
The bot owner's global admin panel — deliberately separate from any single
match's host_id. Every route here is gated by require_bot_admin (checked
against settings.admin_telegram_ids), not by being "in" a particular game
at all, so the bot owner can see and manage every currently-running match
across every Telegram group, plus aggregate stats, without ever having
joined any of them as a player.

The state-mutating endpoints are thin wrappers around the same GameEngine
methods the per-match host's WebSocket messages already call
(app/websocket/handlers.py) — they pass host_id=None, which
_require_host_or_system treats as "already authorized upstream".
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.api.routes_auth import require_bot_admin
from app.config import settings as app_settings
from app.game_engine.bot_players import bot_name_for
from app.services.game_service import (
    registry, effective_global_settings, save_global_settings,
    BOT_GAME_CHAT_PREFIX,
)
from app.services.telegram_bot_api import send_admin_message, bot_deep_link
from app.game_engine.engine import EngineError
from app.websocket.manager import manager
from app.models.models import User, Game, KnownGroup

router = APIRouter(prefix="/admin", tags=["admin"])


class SettingsUpdateRequest(BaseModel):
    settings: dict


class ExtendTimerRequest(BaseModel):
    seconds: int = 30


class GlobalSettingsRequest(BaseModel):
    settings: dict


# The same whitelist idea as the engine's per-match ADMIN_SETTINGS_*: the
# global blob is written straight into GameSettings for every future match,
# so an unvalidated key or an out-of-range number here would poison every
# game created afterwards, not just one lobby.
GLOBAL_BOUNDS: dict[str, tuple[int, int]] = {
    "night_duration_s": (10, 300),
    "day_duration_s": (30, 600),
    "voting_duration_s": (15, 300),
    "lobby_duration_s": (60, 1800),
}
GLOBAL_CHOICES: dict[str, set[str]] = {
    "tie_rule": {"no_elimination", "revote", "random"},
    "mode": {"classic", "advanced", "custom"},
}
GLOBAL_BOOLS: set[str] = {
    "anonymous_voting", "allow_self_vote", "reveal_role_on_death",
    "allow_neutral_roles", "allow_special_roles",
}


def _clean_global_settings(updates: dict) -> dict:
    if not isinstance(updates, dict) or not updates:
        raise HTTPException(400, "No settings provided")
    cleaned: dict = {}
    for key, value in updates.items():
        if key in GLOBAL_BOUNDS:
            lo, hi = GLOBAL_BOUNDS[key]
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key}: butun son bo'lishi kerak")
            if not lo <= number <= hi:
                raise HTTPException(400, f"{key}: {lo}-{hi} oralig'ida bo'lishi kerak")
            cleaned[key] = number
        elif key in GLOBAL_CHOICES:
            if value not in GLOBAL_CHOICES[key]:
                raise HTTPException(400, f"{key}: noma'lum qiymat")
            cleaned[key] = value
        elif key in GLOBAL_BOOLS:
            cleaned[key] = bool(value)
        else:
            raise HTTPException(400, f"{key}: o'zgartirib bo'lmaydigan sozlama")
    return cleaned


@router.get("/global-settings")
async def get_global_settings(_: int = Depends(require_bot_admin)):
    """The defaults every *new* match is created with. Deliberately not tied
    to any game_id: the owner configures the game once here, instead of
    re-tuning each lobby by hand as the old panel required."""
    return {"settings": effective_global_settings()}


@router.post("/global-settings")
async def update_global_settings(body: GlobalSettingsRequest,
                                  _: int = Depends(require_bot_admin),
                                  session: AsyncSession = Depends(get_session)):
    merged = await save_global_settings(session, _clean_global_settings(body.settings))
    return {"ok": True, "settings": effective_global_settings(), "overrides": merged}


class BotGameRequest(BaseModel):
    bot_count: int = 5


@router.post("/bot-game")
async def create_bot_game(body: BotGameRequest, telegram_user_id: int = Depends(require_bot_admin)):
    """Spins up a practice match seated with AI players, so the owner can
    walk the whole night/day/vote loop alone instead of rounding up five
    other people. The owner is the host and the only human: bot_count is
    how many seats the AI fills *besides* them, so 5 bots is the smallest
    startable game (6 players)."""
    if not 5 <= body.bot_count <= 24:
        raise HTTPException(400, "Botlar soni 5 va 24 orasida bo'lishi kerak")

    # A synthetic chat_id, not a real Telegram group. /games/for-chat
    # recognises this prefix and skips the group-membership check for bot
    # admins only — see the comment there for why that's safe.
    chat_id = f"{BOT_GAME_CHAT_PREFIX}{telegram_user_id}"

    # One practice game per owner at a time: a second click replaces the
    # old one rather than piling up abandoned lobbies in memory.
    existing = registry.get_by_chat(chat_id)
    if existing:
        registry.remove(existing.state.game_id)

    engine, _ = registry.get_or_create_for_chat(chat_id, telegram_user_id, "Admin")
    for i in range(body.bot_count):
        engine.add_bot_player(bot_name_for(i))

    link = await bot_deep_link(chat_id)
    if link:
        await send_admin_message(
            telegram_user_id,
            "\U0001F916 <b>Botlar bilan o'yin tayyor</b>\n\n"
            f"Botlar soni: <b>{body.bot_count}</b>\n"
            f"Jami o'yinchilar: <b>{body.bot_count + 1}</b>\n\n"
            "Quyidagi havola orqali kiring va \"O'yinni boshlash\" tugmasini bosing.",
            button_text="\U0001F3AD O'yinga kirish",
            button_url=link,
        )

    return {
        "ok": True,
        "game_id": engine.state.game_id,
        "chat_id": chat_id,
        "bot_count": body.bot_count,
        "player_count": len(engine.state.players),
        "link": link,
        "link_sent": bool(link),
    }


@router.get("/games")
async def list_active_games(_: int = Depends(require_bot_admin)):
    """Every currently in-memory match, across every Telegram group —
    the bot owner's entry point when they don't already know which
    game_id they're looking for."""
    games = []
    for engine in registry.all_engines():
        s = engine.state
        games.append({
            "game_id": s.game_id,
            "chat_id": s.chat_id,
            "phase": s.phase.value,
            "player_count": len(s.players),
            "alive_count": len(s.alive_players()),
            "night_number": s.night_number,
            "day_number": s.day_number,
            "host_display_name": s.players[s.host_id].display_name if s.host_id in s.players else None,
        })
    return {"games": games}


@router.get("/games/{game_id}")
async def get_game_admin_detail(game_id: str, _: int = Depends(require_bot_admin)):
    """Everything about one match, including real roles for every
    player — the one place in the whole app allowed to show that,
    because this is the bot owner, not a player in the game."""
    try:
        engine = registry.get(game_id)
    except KeyError:
        raise HTTPException(404, "Game not found")
    s = engine.state
    return {
        "game_id": s.game_id,
        "chat_id": s.chat_id,
        "phase": s.phase.value,
        "night_number": s.night_number,
        "day_number": s.day_number,
        "phase_ends_in": engine.get_player_view(s.host_id)["phase_ends_in"],
        "host_id": s.host_id,
        "settings": {
            "night_duration_s": s.settings.night_duration_s,
            "day_duration_s": s.settings.day_duration_s,
            "voting_duration_s": s.settings.voting_duration_s,
            "tie_rule": s.settings.tie_rule,
            "anonymous_voting": s.settings.anonymous_voting,
            "allow_self_vote": s.settings.allow_self_vote,
            "reveal_role_on_death": s.settings.reveal_role_on_death,
        },
        "players": [
            {
                "player_id": p.player_id, "display_name": p.display_name,
                "alive": p.alive, "is_host": p.is_host, "connected": p.connected,
                "role": p.role.value if p.role else None,
            }
            for p in s.players.values()
        ],
    }


@router.post("/games/{game_id}/settings")
async def admin_update_game_settings(game_id: str, body: SettingsUpdateRequest,
                                      _: int = Depends(require_bot_admin)):
    engine = _get_engine_or_404(game_id)
    try:
        engine.update_settings(None, body.settings)
    except EngineError as e:
        raise HTTPException(400, str(e))
    await manager.broadcast_state(game_id, engine)
    return {"ok": True}


@router.post("/games/{game_id}/force-advance")
async def admin_force_advance(game_id: str, _: int = Depends(require_bot_admin)):
    engine = _get_engine_or_404(game_id)
    try:
        advanced = engine.force_advance_phase(None)
    except EngineError as e:
        raise HTTPException(400, str(e))
    await manager.broadcast_state(game_id, engine)
    return {"ok": True, "advanced": advanced}


@router.post("/games/{game_id}/extend-timer")
async def admin_extend_timer(game_id: str, body: ExtendTimerRequest, _: int = Depends(require_bot_admin)):
    engine = _get_engine_or_404(game_id)
    try:
        engine.extend_current_phase(None, body.seconds)
    except EngineError as e:
        raise HTTPException(400, str(e))
    await manager.broadcast_state(game_id, engine)
    return {"ok": True}


@router.post("/games/{game_id}/remove/{target_id}")
async def admin_remove_player_route(game_id: str, target_id: str, _: int = Depends(require_bot_admin)):
    engine = _get_engine_or_404(game_id)
    try:
        engine.admin_remove_player(None, target_id)
    except EngineError as e:
        raise HTTPException(400, str(e))
    await manager.broadcast_state(game_id, engine)
    return {"ok": True}


@router.post("/games/{game_id}/terminate")
async def admin_terminate_game(game_id: str, _: int = Depends(require_bot_admin)):
    """Drops a stuck/abandoned match entirely — the one action here with
    no per-match-host equivalent, since a host removing their own game
    isn't a thing a normal player action ever needs to do."""
    _get_engine_or_404(game_id)
    registry.remove(game_id)
    return {"ok": True}


@router.get("/stats")
async def admin_stats(_: int = Depends(require_bot_admin), session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)

    async def count(model, *where):
        stmt = select(func.count()).select_from(model)
        for clause in where:
            stmt = stmt.where(clause)
        return (await session.execute(stmt)).scalar_one()

    engines = registry.all_engines()
    return {
        "total_users": await count(User),
        "new_users_today": await count(User, User.created_at >= now - timedelta(days=1)),
        "new_users_week": await count(User, User.created_at >= now - timedelta(days=7)),
        "total_finished_games": await count(Game),
        "active_groups": await count(KnownGroup, KnownGroup.is_active.is_(True)),
        "active_games": len(engines),
        # Everyone sitting in a live match right now, across every group —
        # the number that actually tells the owner whether the bot is busy.
        "players_in_play": sum(len(e.state.players) for e in engines),
    }


@router.get("/top-players")
async def admin_top_players(_: int = Depends(require_bot_admin),
                             session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(User).where(User.games_played > 0).order_by(User.wins.desc()).limit(10)
    )
    return {"players": [
        {
            "display_name": u.username or u.first_name,
            "games_played": u.games_played,
            "wins": u.wins,
            "win_rate": round(100 * u.wins / u.games_played) if u.games_played else 0,
        }
        for u in result.scalars().all()
    ]}


def _get_engine_or_404(game_id: str):
    try:
        return registry.get(game_id)
    except KeyError:
        raise HTTPException(404, "Game not found")
