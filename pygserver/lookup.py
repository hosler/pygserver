"""Player lookups with the reference's connection-type filter.

Server::getPlayer(id, type) and Server::getPlayer(account, type)
(GServer-v2 server/include/Server.h:637-666) only return a connection whose
type is in the mask; the reference's player list holds no connection that
has not logged in. GameServer.players here holds RC, NC and half-logged-in
connections too, so a bare lookup by name can return an RC where the
reference means the game client.
"""

from typing import Optional

from .protocol.constants import PLTYPE


def of_type(player, types: int):
    """`player` if it is a logged-in connection of one of `types`, else None.
    A test double without the attributes counts as a logged-in game client."""
    if player is None or getattr(player, 'logged_in', True) is False:
        return None
    if not getattr(player, 'connection_type', PLTYPE.CLIENT) & types:
        return None
    return player


def player_by_id(server, player_id: int, types: int):
    """Server::getPlayer(id, type)."""
    return of_type(server.get_player(player_id), types)


def clients_holding_account(server, name: str) -> list:
    """Every game-client connection that carries the account `name`: logged
    in, or past the point where the login copied the account onto it
    (`account_attached`, player_login.py). Such a connection's later save
    would write its copy back, so an RC edit of the account must reach it
    (the reference edits the player object found by getPlayer(acc,
    PLTYPE_ANYCLIENT), PlayerRCPackets.cpp:577, :636)."""
    players = getattr(server, 'players', None)
    if not isinstance(players, dict):
        found = of_type(server.get_player_by_name(name), PLTYPE.ANYCLIENT)
        return [found] if found is not None else []
    wanted = name.lower()
    out = []
    for player in players.values():
        if not getattr(player, 'connection_type', PLTYPE.CLIENT) & PLTYPE.ANYCLIENT:
            continue
        if (getattr(player, 'logged_in', True) is False
                and getattr(player, 'account_attached', False) is not True):
            continue
        if str(getattr(player, 'account_name', '')).lower() == wanted:
            out.append(player)
    return out


def player_by_name(server, name: str, types: int):
    """Server::getPlayer(account, type): the first logged-in connection of
    one of `types` whose account name matches, case-insensitively."""
    players = getattr(server, 'players', None)
    if not isinstance(players, dict):
        return of_type(server.get_player_by_name(name), types)
    wanted = name.lower()
    for player in players.values():
        if (of_type(player, types) is not None
                and str(getattr(player, 'account_name', '')).lower() == wanted):
            return player
    return None
