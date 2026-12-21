"""P2P地震情報 WebSocket: 551 quake info, 556 EEW, 552 tsunami.

One connection for the whole of Home Assistant (QuakeHub, ref-counted in hass.data): every config entry subscribes its
own QuakeClient, which holds the entry's place and trackers. P2P allows two connections per IP address, and a shared
one leaves any number of entries their earthquake data. Pushes come over wss://api.p2pquake.net/v2/ws; on every
(re)connect the recent history and the tsunami list are fetched once and replayed through every entry's trackers, so
nothing missed while disconnected is lost and nothing old is announced (EEW older than 120 s and quakes older than
10 min are recorded, not alerted). An entry that subscribes while the connection is up fetches both for itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import aiohttp
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import HEADERS, JmaApi
from .const import (
    DOMAIN,
    EEW_FUTURE_TOLERANCE_S,
    QUAKE_BACKFILL_MAX_AGE_S,
    SHINDO,
    TSUNAMI_BACKFILL_LIMIT,
    URL_P2P_HISTORY,
    URL_P2P_TSUNAMI,
    URL_P2P_WS,
)
from .errors import JmaError
from .parse_quake import EewTracker, Quake, QuakePlace, QuakeTracker, parse_551
from .parse_tsunami import TsunamiPicture, TsunamiTracker

_LOGGER = logging.getLogger(__name__)
# 552 is NOT here: /v2/history?codes=552 answers [] (live 2026-10-03); see URL_P2P_TSUNAMI.
# While the history or tsunami list has not answered, ask again this often inside an open connection.
HISTORY_RETRY_S = 60
TSUNAMI_RETRY_S = 60
LASTING_S = 60  # a connection must stay open this long to end an outage and to reset the back-off
LOG_INTERVAL_S = 300  # one WARNING per kind of bad frame in this time; the rest go to DEBUG, counted
HISTORY_PARAMS = [("codes", "551"), ("codes", "556"), ("limit", "20")]
HUB_KEY = "quake_hub"  # hass.data[DOMAIN][HUB_KEY]: the one QuakeHub while an entry subscribes


def quake_event_data(quake: Quake) -> dict[str, Any]:
    data = quake.as_dict()
    data["pref_shindo"] = SHINDO.get(quake.pref_max_scale or 0)
    data["area_shindo"] = SHINDO.get(quake.area_max_scale or 0)
    data["local_shindo"] = SHINDO.get(quake.local_scale or 0)
    data["max_shindo"] = SHINDO.get(quake.max_scale or 0)
    return data


class _WarnLimited:
    """A WARNING for a kind of bad input at most once in LOG_INTERVAL_S; the rest go to DEBUG and are counted
    in the next WARNING, so a flood of bad frames is one line, not one line per frame."""

    def _init_warn_limited(self) -> None:
        # Injectable for tests; looked up at call time, so a patch of the module's time.monotonic works.
        self._monotonic: Callable[[], float] = lambda: time.monotonic()
        self._log_state: dict[str, tuple[float, int]] = {}  # kind -> (when last warned, how many held back since)

    def _warn_limited(self, kind: str, msg: str, *args: Any, exc_info: bool = False) -> None:
        now = self._monotonic()
        last, held = self._log_state.get(kind, (None, 0))
        if last is not None and now - last < LOG_INTERVAL_S:
            self._log_state[kind] = (last, held + 1)
            _LOGGER.debug(msg, *args, exc_info=exc_info)
            return
        self._log_state[kind] = (now, 0)
        if held:
            msg += f" (and {held:,} more of this kind since the last warning)"
        _LOGGER.warning(msg, *args, exc_info=exc_info)


class QuakeClient(_WarnLimited):
    """One entry's part of the shared connection: its place, its trackers, the last quake and the tsunami picture.
    `connected`, `down_since` and `last_message` are the hub's, copied here by it (see QuakeHub)."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: JmaApi,
        fire: Callable[[str, dict[str, Any]], None],
        on_quake: Callable[[], None],
        place: QuakePlace,
        memory: dict[str, Any] | None = None,
        save: Callable[[], None] | None = None,
        tsunami_area: str | Sequence[str] | None = None,
    ) -> None:
        self._hass = hass
        self._api = api  # the catch-up of an entry that subscribes while the connection is up (catch_up)
        self._fire = fire
        self._on_quake = on_quake
        self.place = place
        # tsunami: `memory` is the "tsunami" section of AlertMemory.
        self._tsunami_memory: dict[str, Any] = memory if memory is not None else {}
        self._save: Callable[[], None] = save or (lambda: None)
        self._tsunami_area = tsunami_area
        self.tsunami = TsunamiTracker(tsunami_area, self._tsunami_memory)
        # what the sensors were last told about: the bulletin id (an attribute) and the picture (the state)
        self._tsunami_shown: tuple[str | None, TsunamiPicture | None] = (None, None)
        self._quakes = QuakeTracker(place)
        self._eew = EewTracker(place.pref, place.area)
        self.connected = False
        self.down_since: datetime | None = dt_util.utcnow()
        self.last_message: datetime | None = None
        self.last_quake: Quake | None = None
        # A late subscriber catches up only on the connection it joined. The hub owns every reconnect.
        self._catch_up_ended = False
        self._history_replayed = False
        # Injectable for tests; looked up at call time, so a patch of the module's asyncio.sleep works.
        self._retry_sleep: Callable[[float], Any] = lambda seconds: asyncio.sleep(seconds)  # the catch-up's retry
        self._init_warn_limited()

    @callback
    def connection_changed(self, connected: bool, down_since: datetime | None) -> None:
        """The hub's connection state; the sensors look again."""
        self.connected = connected
        if not connected:
            self._catch_up_ended = True
        self.down_since = down_since
        self._on_quake()

    def handle(self, msg: Any, now: datetime, backfill: bool = False) -> None:
        """Route one P2P message (pushed or replayed)."""
        if not isinstance(msg, dict):
            return
        code = msg.get("code")
        if code == 551:
            # Defensive: the 551 schema has no `test` key today (556 does).
            if msg.get("test") is True:
                return
            parsed = parse_551(msg, self.place)
            if backfill and (parsed is None or parsed.time is None):
                return  # cannot age this replay, and it must not consume the id of a later valid report
            if parsed and parsed.time and (parsed.time - now).total_seconds() > EEW_FUTURE_TOLERANCE_S:
                # The same guard as for an EEW: a quake "from the future" would become last_quake and make every
                # real quake after it look older. Not remembered, so it counts when the clock is right again.
                self._warn_limited(
                    "future 551", "P2P 551 %s ignored: origin %s is more than %d min ahead of the clock (%s); "
                    "the clock of this host looks wrong", parsed.id, parsed.time.isoformat(),
                    EEW_FUTURE_TOLERANCE_S // 60, now.isoformat())
                return
            quake = self._quakes.feed(msg, parsed)
            # The sensor shows the MERGED picture: a later bulletin of the same quake with fewer points (a
            # Destination with none) does not wipe the prefecture, area or local figures an earlier one gave.
            merged = self._quakes.merged
            if merged and merged.time and (
                self.last_quake is None or self.last_quake.time is None
                or merged.time >= self.last_quake.time
            ):
                self.last_quake = merged
                self._on_quake()
            # The event follows the entry's scope: its area (23 wards of Tokyo) or, without one, its prefecture.
            if quake and quake.scope_max_scale is not None and not (
                backfill and quake.time
                and (now - quake.time).total_seconds() > QUAKE_BACKFILL_MAX_AGE_S
            ):
                self._fire("earthquake", {**quake_event_data(quake), "change": self._quakes.last_change})
        elif code == 556:
            for event in self._eew.feed(msg, now, backfill=backfill):
                event_type = event.pop("type")
                if "predicted_scale" in event:  # the cancelled payload has none: it keeps exactly the tracker's keys
                    event["predicted_shindo"] = SHINDO.get(event["predicted_scale"] or 0)
                self._fire(event_type, event)
        elif code == 552:
            self._tsunami_events(self.tsunami.feed(msg, now, backfill=backfill), now)

    def tsunami_tick(self, now: datetime) -> None:
        """Called every few minutes: let the 48 h expiry act without waiting for a message. The sensors are
        written only when the tick fired an event or changed what they show (a bulletin that expired, or a held
        future-dated one taken up)."""
        try:
            events = self.tsunami.tick(now)
            if events or self._tsunami_view(now) != self._tsunami_shown:
                self._tsunami_events(events, now)
            else:
                self._save_tsunami_memory()
        except Exception:  # noqa: BLE001 - the timer must never raise
            _LOGGER.warning("tsunami tick failed", exc_info=True)

    def _tsunami_events(self, events: list[dict[str, Any]], now: datetime) -> None:
        """Fire what the tracker decided, persist its memory, refresh the sensors."""
        for event in events:
            event_type = event.pop("type")
            self._fire(event_type, event)
        self._save_tsunami_memory()
        self._tsunami_shown = self._tsunami_view(now)
        self._on_quake()

    def _tsunami_view(self, now: datetime) -> tuple[str | None, TsunamiPicture | None]:
        current = self.tsunami.current
        return (current.id if current else None, self.tsunami.picture(now))

    def _save_tsunami_memory(self) -> None:
        if self.tsunami.dirty:
            self.tsunami.dirty = False
            self._save()

    def _safe_handle(self, msg: Any, now: datetime, backfill: bool) -> None:
        """One malformed message must never end the socket task."""
        try:
            self.handle(msg, now, backfill=backfill)
        except Exception as err:  # noqa: BLE001 - third-party payloads, any shape
            self._warn_limited(
                f"bad frame {type(err).__name__}", "P2P message skipped (unexpected shape, %s): %.200r",
                type(err).__name__, msg, exc_info=True)

    def replay_history(self, items: Any, now: datetime) -> None:
        """The quake / EEW history (oldest last, as P2P lists it), through this entry's trackers."""
        self._history_replayed = True
        for msg in reversed(items if isinstance(items, list) else []):
            self._safe_handle(msg, now, backfill=True)

    def replay_tsunami(self, bulletins: list[Any], now: datetime) -> None:
        """The tsunami list, through this entry's tracker. One entry's odd answer never stops the others'."""
        try:
            self._tsunami_events(self.tsunami.replay(bulletins, now), now)
        except Exception:  # noqa: BLE001 - third-party payloads, any shape
            _LOGGER.warning("P2P tsunami replay skipped (unexpected shape)", exc_info=True)

    def _needs_history(self) -> bool:
        """A disconnect or a hub replay can end the catch-up during either await."""
        return not self._catch_up_ended and not self._history_replayed

    async def _backfill_quakes(self) -> None:
        """Catch up this entry unless the hub takes over first."""
        while self._needs_history():
            items = await _fetch_history(self._api, self._warn_limited)
            if not self._needs_history():
                return
            if items is not None:
                self.replay_history(items, dt_util.now())
                return
            if not self.connected:
                return
            await self._retry_sleep(HISTORY_RETRY_S)

    async def _replay_tsunami_list(self) -> bool:
        """Fetch the tsunami list for this entry alone and replay it. Only a LIST answer counts (an empty one too);
        returns True for one."""
        bulletins = await _fetch_tsunami_list(self._api)
        if bulletins is None:
            return False
        if not self._catch_up_ended and not self.tsunami.replayed:
            self.replay_tsunami(bulletins, dt_util.now())
        return True

    async def catch_up(self) -> None:
        """Subscribed while the connection was up: what the hub replayed when it connected is fetched for this entry.
        Retry each feed independently until it answers or the hub takes over."""
        await asyncio.gather(self._backfill_quakes(), self._catch_up_tsunami())

    async def _catch_up_tsunami(self) -> None:
        while not self._catch_up_ended and not self.tsunami.replayed:
            if await self._replay_tsunami_list():
                return
            await self._retry_sleep(TSUNAMI_RETRY_S)


async def _fetch_history(api: JmaApi, warn: Callable[..., None]) -> list[Any] | None:
    """The quake / EEW history, or None when it cannot be had now or is not a list."""
    try:
        items = await api.get_json(URL_P2P_HISTORY, HISTORY_PARAMS)
    except JmaError as err:
        _LOGGER.debug("P2P history unavailable: %s", err)
        return None
    except Exception:  # noqa: BLE001 - a replay must never take the socket down
        warn("history", "P2P history replay failed", exc_info=True)
        return None
    if not isinstance(items, list) or (items and not any(
        isinstance(item, dict) and item.get("code") in (551, 556) for item in items
    )):
        _LOGGER.debug("P2P history: expected an empty list or quake / EEW messages")
        return None
    return items


async def _fetch_tsunami_list(api: JmaApi) -> list[Any] | None:
    """The tsunami list, or None when it cannot be had now or is not a list."""
    try:
        bulletins = await api.get_json(URL_P2P_TSUNAMI, [("limit", str(TSUNAMI_BACKFILL_LIMIT))])
    except JmaError as err:
        _LOGGER.debug("P2P tsunami list unavailable: %s", err)
        return None
    if not isinstance(bulletins, list):
        _LOGGER.debug("P2P tsunami list: not a list, ignored")
        return None
    return bulletins


class QuakeHub(_WarnLimited):
    """The one P2P connection: the socket, the outage log, the back-off, and the history and tsunami list of each
    connection, fetched once and handed to every subscribed entry."""

    def __init__(self, hass: HomeAssistant, api: JmaApi) -> None:
        self._hass = hass
        self._api = api
        self.clients: list[QuakeClient] = []
        self.connected = False
        self.down_since: datetime | None = dt_util.utcnow()
        self.last_message: datetime | None = None
        # Injectable for tests; looked up at call time, so a patch of the module's asyncio.sleep works.
        self._retry_sleep: Callable[[float], Any] = lambda seconds: asyncio.sleep(seconds)  # retries and the back-off
        self._init_warn_limited()
        self._outage_warned = False  # the outage running now has had its one WARNING; the INFO ends it
        self._lasting: Callable[[], None] | None = None  # cancels the timer that ends the outage (LASTING_S)
        self._backfill_task: asyncio.Task[None] | None = None
        self.task: asyncio.Task[None] | None = None  # run(), while an entry subscribes (async_subscribe)

    @callback
    def subscribe(self, client: QuakeClient) -> CALLBACK_TYPE:
        """Add an entry; it takes the connection state as it is now. Returns the unsubscribe."""
        self.clients.append(client)
        client.connected, client.down_since, client.last_message = self.connected, self.down_since, self.last_message

        @callback
        def unsubscribe() -> None:
            if client in self.clients:
                self.clients.remove(client)

        return unsubscribe

    def _state_changed(self) -> None:
        for client in list(self.clients):
            client.connection_changed(self.connected, self.down_since)

    def _log_outage(self, opened: bool, reason: str, *, exc_info: bool = False) -> None:
        """The log of one outage (HA's log-when-unavailable): a WARNING for its first failure, DEBUG for every attempt
        after it, an INFO from the connection that ends it. `opened`: the connection was up before it failed."""
        if self._outage_warned:
            _LOGGER.debug("P2P socket: %s", reason, exc_info=exc_info)
            return
        self._outage_warned = True
        if opened:
            _LOGGER.warning("P2P earthquake connection lost: %s; reconnecting", reason, exc_info=exc_info)
        else:  # nothing was up yet (start-up) or the outage began with a refused connection
            _LOGGER.warning("P2P earthquake connection cannot be opened: %s; retrying", reason, exc_info=exc_info)

    @callback
    def _mark_back(self, _now: datetime) -> None:
        """The connection has lasted LASTING_S: the outage is over. One INFO if the outage was logged, and the sensors
        look again at once. A connection that dropped sooner never gets here, it is part of the same outage."""
        self._lasting = None
        self.down_since = None
        if self._outage_warned:
            self._outage_warned = False
            _LOGGER.info("P2P earthquake connection is back")
        self._state_changed()

    def _received(self) -> None:
        """A frame arrived (JSON or not): the time of the last message, on the hub and every entry."""
        self.last_message = dt_util.utcnow()
        for client in self.clients:
            client.last_message = self.last_message

    def _handle(self, msg: Any, now: datetime) -> None:
        """A pushed frame, to every entry (each isolates its own failures: QuakeClient._safe_handle)."""
        for client in list(self.clients):
            client._safe_handle(msg, now, backfill=False)

    async def _backfill_quakes(self) -> bool:
        """Replay the quake / EEW history to every entry. It runs beside the socket loop (a task of the connection):
        live frames are handled meanwhile, and nothing in here may end that task's connection."""
        # A snapshot predating a subscription cannot satisfy that entry's catch-up. It might
        # omit a live frame sent before the entry joined, even when the response arrives later.
        subscribers = set(self.clients)
        items = await _fetch_history(self._api, self._warn_limited)
        if items is None:
            return False
        now = dt_util.now()
        for client in list(self.clients):
            if client in subscribers:
                client.replay_history(items, now)
        return True

    def _is_connected(self) -> bool:
        return self.connected

    async def _history_retry(self) -> None:
        """Ask for the quake / EEW history beside the socket loop; while it has not answered on THIS
        connection, ask again every minute."""
        try:
            answered = await self._backfill_quakes()
            while not answered and self._is_connected():
                await self._retry_sleep(HISTORY_RETRY_S)
                if not self._is_connected():
                    return
                answered = await self._backfill_quakes()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a retry must never take the socket down
            _LOGGER.warning("P2P history retry stopped", exc_info=True)

    async def _replay_tsunami_list(self) -> bool:
        """Ask for the tsunami list once and replay it to every entry. Only a LIST answer counts (an empty one too);
        returns True for one."""
        subscribers = set(self.clients)
        bulletins = await _fetch_tsunami_list(self._api)
        if bulletins is None:
            return False
        now = dt_util.now()
        for client in list(self.clients):
            if client in subscribers:
                client.replay_tsunami(bulletins, now)
        return True  # it was a list; asking again would return the same shape

    async def _tsunami_retry(self) -> None:
        """Ask for the tsunami list beside the socket loop; while it has not answered on THIS
        connection, ask again every minute."""
        try:
            answered = await self._replay_tsunami_list()  # the first ask runs BESIDE the socket loop
            while not answered:
                await self._retry_sleep(TSUNAMI_RETRY_S)
                answered = await self._replay_tsunami_list()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a retry must never take the socket down
            _LOGGER.warning("P2P tsunami retry stopped", exc_info=True)

    def _start_backfill(self) -> None:
        """The history of this connection, as a task the hub owns; one still out from the last connection ends."""
        self._stop_backfill()
        self._backfill_task = asyncio.ensure_future(self._history_retry())

    def _stop_backfill(self) -> None:
        if self._backfill_task is not None:
            self._backfill_task.cancel()
            self._backfill_task = None

    async def run(self) -> None:
        """Connect forever (see _run_connections); when this task is cancelled the history task ends with it."""
        try:
            await self._run_connections()
        finally:
            self._stop_backfill()

    async def _run_connections(self) -> None:
        """Backoff 1 -> 60 s, reset only by a connection that lasted LASTING_S, so
        a server that accepts and closes at once cannot make the client hammer it. Such a server makes ONE outage,
        not one per connection: only a connection that lasted LASTING_S ends it (`_mark_back`: `down_since`
        cleared, the INFO), and one that dropped sooner leaves `down_since` and the one WARNING as they were."""
        backoff = 1
        while True:
            connected_at: datetime | None = None
            opened_at: float | None = None  # monotonic: a wall-clock step cannot make a short connection "lasting"
            try:
                async with self._api.session.ws_connect(
                    URL_P2P_WS, headers=HEADERS, heartbeat=30
                ) as ws:
                    self.connected = True
                    connected_at = dt_util.utcnow()
                    opened_at = self._monotonic()
                    self._state_changed()  # the sensor's `connected` attribute follows the socket
                    # History AFTER the socket is open: anything published while we connected is
                    # then in one or the other; id dedupe absorbs the overlap.
                    # Nothing is waited for: the history (the hub's task, it ends with the next connection or
                    # the stop) and the tsunami list (cancelled with this connection) run beside the socket loop;
                    # frames that arrive meanwhile are handled at once, the trackers dedupe.
                    self._start_backfill()
                    retry = asyncio.ensure_future(self._tsunami_retry())
                    try:
                        self._lasting = async_call_later(self._hass, LASTING_S, self._mark_back)  # ends the outage
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                self._received()
                                try:
                                    payload = json.loads(msg.data)
                                except (ValueError, RecursionError):  # not JSON, or nested past the parser
                                    _LOGGER.debug("P2P socket: frame is not JSON, dropped: %.80r", msg.data)
                                    continue
                                self._handle(payload, dt_util.now())
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                    finally:
                        retry.cancel()
                        # Waited for, so a retry cannot outlive its connection (or run on into the next one).
                        await asyncio.gather(retry, return_exceptions=True)
                        if self._lasting is not None:
                            self._lasting()
                            self._lasting = None
            except asyncio.CancelledError:
                raise
            except (TimeoutError, aiohttp.ClientError, OSError) as err:
                self._log_outage(connected_at is not None, str(err) or type(err).__name__)
            except Exception as err:  # noqa: BLE001 - the quake socket must never stop for good
                # The traceback is kept for the first failure of an outage only, not once a minute.
                self._log_outage(connected_at is not None, f"unexpected {type(err).__name__}", exc_info=True)
            else:
                self._log_outage(True, "closed by the server")
            finally:
                now = dt_util.utcnow()
                if opened_at is not None and self._monotonic() - opened_at >= LASTING_S:
                    backoff = 1
                changed = self.connected
                if self.down_since is None:
                    self.down_since = now  # a lasting connection ended the last outage; otherwise it continues
                    changed = True
                self.connected = False
                if changed:
                    self._state_changed()
            await self._retry_sleep(backoff * random.uniform(1.0, 1.25))
            backoff = min(backoff * 2, 60)


@callback
def async_subscribe(hass: HomeAssistant, api: JmaApi, client: QuakeClient) -> CALLBACK_TYPE:
    """Subscribe an entry to the one connection; the first subscriber opens it, the last one to go closes it. An entry
    that comes while the connection is up fetches the history and the tsunami list for itself."""
    data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    existing: QuakeHub | None = data.get(HUB_KEY)
    if existing is None:
        hub = data[HUB_KEY] = QuakeHub(hass, api)
        hub.task = hass.async_create_background_task(hub.run(), "jma p2p quake socket")
    else:
        hub = existing
    unsubscribe = hub.subscribe(client)
    catch_up: asyncio.Task[None] | None = None
    if hub.connected:
        catch_up = hass.async_create_background_task(client.catch_up(), "jma p2p quake catch-up")

    @callback
    def release() -> None:
        unsubscribe()
        if catch_up is not None and not catch_up.done():
            catch_up.cancel()
        if not hub.clients and data.get(HUB_KEY) is hub:
            data.pop(HUB_KEY)
            if hub.task is not None:
                hub.task.cancel()

    return release
