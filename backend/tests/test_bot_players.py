import pytest
from app.services.game_service import registry, BOT_GAME_CHAT_PREFIX
from app.game_engine.bot_players import bot_name_for
from app.game_engine.engine import EngineError


def test_bot_names_unique_across_full_lobby():
    names = [bot_name_for(i) for i in range(24)]
    assert len(set(names)) == 24


def test_bots_fill_lobby_and_are_flagged():
    chat = BOT_GAME_CHAT_PREFIX + "1"
    engine, _ = registry.get_or_create_for_chat(chat, 1, "Admin")
    for i in range(5):
        engine.add_bot_player(bot_name_for(i))
    bots = [p for p in engine.state.players.values() if p.is_bot]
    assert len(bots) == 5
    assert all(p.telegram_user_id < 0 for p in bots)
    assert not engine.state.players[engine.state.host_id].is_bot
    engine.start_game(engine.state.host_id)
    registry.remove(engine.state.game_id)


def test_bots_cannot_be_added_after_start():
    chat = BOT_GAME_CHAT_PREFIX + "2"
    engine, _ = registry.get_or_create_for_chat(chat, 2, "Admin")
    for i in range(5):
        engine.add_bot_player(bot_name_for(i))
    engine.start_game(engine.state.host_id)
    with pytest.raises(EngineError):
        engine.add_bot_player("Kech qolgan")
    registry.remove(engine.state.game_id)
