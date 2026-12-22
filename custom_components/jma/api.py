"""The only place that talks HTTP. One shared aiohttp session and the integration's own User-Agent.

P2P地震情報 answers 403 to Python-urllib's default UA, so every request names itself.

Two savings, both in SharedHttp (one per Home Assistant, ref-counted by the entries, see `async_shared_http`):

- Conditional GETs. A text or JSON answer that came with an `ETag` or a `Last-Modified` is kept (bounded by count and
  bytes); the next request for it sends `If-None-Match` / `If-Modified-Since`, and a `304 Not Modified` returns the
  kept body. Tiles and other binary bodies (unique per frame) are not kept.
- One request for the same file. A GET that is under way for the same URL and parameters is joined, not sent again;
  and while two or more entries share the layer, an answer is reused for FRESH_S. Every entry polls the nationwide
  files (targetTc.json, volcano/warning.json, volcano_list.json, 010000.json, extra.xml, the targetTimes_* lists,
  latest_time.txt, alert_*.csv), so a poll round asks for each once, whatever the number of places.
- Tsunami catch-up shares only requests that are still queued and uses a single request budget across entries.
"""

from __future__ import annotations

import asyncio
import json
import time
from asyncio import sleep
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

import aiohttp

from .const import HTTP_MAX_BODY_BYTES, URL_P2P_HISTORY, URL_P2P_TSUNAMI, USER_AGENT
from .errors import JmaFetchError, JmaParseError, JmaUnreachableError

# `total` covers the whole exchange, the body read included: a body that drips in cannot hold a poll for good.
TIMEOUT = aiohttp.ClientTimeout(total=20)
HEADERS = {"User-Agent": USER_AGENT}
CHUNK_BYTES = 64 * 1024
# An answer reused by the other entries for this long (only while two or more share the layer). Well under the
# shortest poll (warnings, 60 s): an entry's own next poll, which HA may run a moment early, never finds its own answer.
FRESH_S = 30
CONDITIONAL_MAX = 64  # answers kept for conditional GETs ...
CONDITIONAL_MAX_BYTES = 16 * 1024 * 1024  # ... and their bytes together at most
FRESH_MAX = 256  # answers kept for reuse at most (they go after FRESH_S anyway) ...
FRESH_MAX_BYTES = 8 * 1024 * 1024  # ... and their bytes together at most
# P2P's /jma budget is 10 requests per minute per IP. The hub and its entries share it.
TSUNAMI_REQUEST_LIMIT = 10
TSUNAMI_REQUEST_WINDOW_S = 60

type _Key = tuple[str, str, bool]  # (url, parameters, conditional)


def _key(url: str, params: Any, conditional: bool) -> _Key:
    if isinstance(params, dict):
        return url, json.dumps(params, sort_keys=True, separators=(",", ":"), default=repr), conditional
    return url, repr(params), conditional


class SharedHttp:
    """What the entries of one Home Assistant share: validators and bodies for conditional GETs, the requests under
    way, and the answers of the last FRESH_S. `users` is the number of entries (async_shared_http)."""

    def __init__(self, now: Callable[[], float] | None = None, *, tsunami_starts: deque[float] | None = None) -> None:
        self.users = 0
        # Monotonic: a clock step (NTP) can neither lengthen nor shorten the reuse window. Looked up at call time, so a
        # test that freezes time.monotonic sees its frozen clock.
        self._now: Callable[[], float] = now or (lambda: time.monotonic())
        # key -> (ETag, Last-Modified, body)
        self.validators: OrderedDict[_Key, tuple[str | None, str | None, bytes]] = OrderedDict()
        self._validator_bytes = 0
        self.inflight: dict[_Key, asyncio.Future[tuple[int, bytes]]] = {}
        self.fresh: OrderedDict[_Key, tuple[float, int, bytes]] = OrderedDict()
        self._fresh_bytes = 0
        self._tsunami_starts = tsunami_starts if tsunami_starts is not None else deque[float]()
        self.not_modified = 0  # 304 answers served from the kept body (diagnostics)
        self.joined = 0  # requests answered by another entry's request or answer (diagnostics)

    async def wait_for_tsunami_slot(self) -> None:
        """Let queued callers join, then reserve a request in the rolling window before sending."""
        await sleep(0)
        while True:
            now = self._now()
            while self._tsunami_starts and now - self._tsunami_starts[0] >= TSUNAMI_REQUEST_WINDOW_S:
                self._tsunami_starts.popleft()
            if len(self._tsunami_starts) < TSUNAMI_REQUEST_LIMIT:
                self._tsunami_starts.append(now)
                return
            await sleep(TSUNAMI_REQUEST_WINDOW_S - (now - self._tsunami_starts[0]))

    def remember(self, key: _Key, etag: str | None, modified: str | None, body: bytes) -> None:
        old = self.validators.pop(key, None)
        if old is not None:
            self._validator_bytes -= len(old[2])
        if (etag is None and modified is None) or len(body) > CONDITIONAL_MAX_BYTES // 4:
            return
        self.validators[key] = (etag, modified, body)
        self._validator_bytes += len(body)
        while len(self.validators) > CONDITIONAL_MAX or self._validator_bytes > CONDITIONAL_MAX_BYTES:
            _key_out, (_e, _m, dropped) = self.validators.popitem(last=False)
            self._validator_bytes -= len(dropped)

    def fresh_answer(self, key: _Key) -> tuple[int, bytes] | None:
        if self.users < 2:
            return None
        kept = self.fresh.get(key)
        if kept is None:
            return None
        at, status, body = kept
        if self._now() - at > FRESH_S:
            del self.fresh[key]
            self._fresh_bytes -= len(body)
            return None
        return status, body

    def keep_fresh(self, key: _Key, status: int, body: bytes) -> None:
        """Kept also while one entry is alone, so that a second one starting within FRESH_S finds it; it is only
        reused while two or more share the layer (fresh_answer)."""
        old = self.fresh.pop(key, None)
        if old is not None:
            self._fresh_bytes -= len(old[2])
        self.fresh[key] = (self._now(), status, body)
        self._fresh_bytes += len(body)
        limit = self._now() - FRESH_S
        while self.fresh and (len(self.fresh) > FRESH_MAX or self._fresh_bytes > FRESH_MAX_BYTES
                              or next(iter(self.fresh.values()))[0] < limit):
            _key_out, (_at, _status, dropped) = self.fresh.popitem(last=False)
            self._fresh_bytes -= len(dropped)


def _status_error(url: str, status: int) -> JmaFetchError:
    """5xx and 429: the server is down or busy (unreachable). Any other 4xx: the URL moved or is refused."""
    if status >= 500 or status == 429:
        return JmaUnreachableError(f"{url}: HTTP {status}")
    return JmaFetchError(f"{url}: HTTP {status}")


class JmaApi:
    """Thin GET helpers raising JmaFetchError / JmaParseError. With `shared`, the savings in the module doc."""

    def __init__(self, session: aiohttp.ClientSession, shared: SharedHttp | None = None) -> None:
        self.session = session
        self.shared = shared

    async def _get(self, url: str, params: Any = None, conditional: bool = False) -> tuple[int, bytes]:
        shared = self.shared
        # A reconnect needs a snapshot taken after its socket opened. Even a GET already sent by
        # another caller can miss a message. Tsunami callers can share a GET only until it is sent.
        if url == URL_P2P_HISTORY:
            return await self._request(url, params, False)
        tsunami = url == URL_P2P_TSUNAMI
        conditional = conditional and not tsunami
        if shared is None:
            return await self._request(url, params, conditional)
        key = _key(url, params, conditional)
        if not tsunami and (answer := shared.fresh_answer(key)) is not None:
            shared.joined += 1
            return answer
        while (under_way := shared.inflight.get(key)) is not None:
            shared.joined += 1
            await asyncio.wait([under_way])  # a cancel of THIS caller ends the wait, not the other's request
            if not under_way.cancelled():
                return under_way.result()  # (raises the request's error, as the request itself did)
            if not tsunami:
                return await self._request(url, params, conditional)  # its owner went: ask for ourselves
            # For tsunami, rejoin the queue so the replacement still uses the shared budget.
        # The request runs in the caller's task (no task of its own); the others wait on this future.
        under_way = asyncio.get_running_loop().create_future()
        shared.inflight[key] = under_way
        try:
            if tsunami:
                await shared.wait_for_tsunami_slot()
                del shared.inflight[key]  # stop admitting callers before issuing this GET
            answer = await self._request(url, params, conditional)
        except BaseException as err:
            if isinstance(err, asyncio.CancelledError):
                under_way.cancel()
            else:
                under_way.set_exception(err)
                under_way.exception()  # retrieved: no "never retrieved" log when nobody else waited
            raise
        else:
            under_way.set_result(answer)
            if not tsunami and answer[0] == 200:  # a 404 or an error is never reused
                shared.keep_fresh(key, *answer)
            return answer
        finally:
            if shared.inflight.get(key) is under_way:
                del shared.inflight[key]

    async def _request(self, url: str, params: Any, conditional: bool) -> tuple[int, bytes]:
        headers = HEADERS
        key = _key(url, params, conditional)
        kept = self.shared.validators.get(key) if conditional and self.shared is not None else None
        if kept is not None:
            headers = dict(HEADERS)
            if kept[0] is not None:
                headers["If-None-Match"] = kept[0]
            if kept[1] is not None:
                headers["If-Modified-Since"] = kept[1]
        try:
            # No JMA / P2P / WBGT endpoint redirects: a 3xx is never followed to another host (304 is not one).
            async with self.session.get(
                url, params=params, headers=headers, timeout=TIMEOUT, allow_redirects=False
            ) as resp:
                if resp.status == 304 and kept is not None and self.shared is not None:
                    self.shared.not_modified += 1
                    etag = resp.headers.get("ETag") or kept[0]
                    modified = resp.headers.get("Last-Modified") or kept[1]
                    # Another request may have evicted this body while the conditional GET was in flight.
                    # Never resurrect it outside the cache limits or overwrite a newer representation.
                    if self.shared.validators.get(key) is kept:
                        self.shared.remember(key, etag, modified, kept[2])
                    return 200, kept[2]
                if 300 <= resp.status < 400:
                    raise JmaFetchError(f"{url}: HTTP {resp.status} (a redirect is not followed)")
                body = await self._read(url, resp)
                if conditional and self.shared is not None and resp.status == 200:
                    self.shared.remember(key, resp.headers.get("ETag"), resp.headers.get("Last-Modified"), body)
                return resp.status, body
        except aiohttp.ClientSSLError as err:  # a certificate problem is a change to look at, not an outage
            raise JmaFetchError(f"{url}: {err!r}") from err
        except (TimeoutError, aiohttp.ClientConnectionError) as err:
            raise JmaUnreachableError(f"{url}: {err!r}") from err
        except aiohttp.ClientError as err:  # a cut-off or malformed response, among others
            raise JmaFetchError(f"{url}: {err!r}") from err

    @staticmethod
    async def _read(url: str, resp: aiohttp.ClientResponse) -> bytes:
        """The body, never more than HTTP_MAX_BODY_BYTES: the declared length is checked first, then the bytes
        are counted as they arrive (after decompression; a server may declare less than it sends, or nothing)."""
        try:
            declared = int(resp.headers.get("Content-Length", ""))
        except ValueError:
            declared = 0
        if declared > HTTP_MAX_BODY_BYTES:
            raise JmaFetchError(f"{url}: body of {declared} bytes is over the {HTTP_MAX_BODY_BYTES} byte limit")
        chunks: list[bytes] = []
        size = 0
        async for chunk in resp.content.iter_chunked(CHUNK_BYTES):
            size += len(chunk)
            if size > HTTP_MAX_BODY_BYTES:
                raise JmaFetchError(f"{url}: body is over the {HTTP_MAX_BODY_BYTES} byte limit")
            chunks.append(chunk)
        return b"".join(chunks)

    async def get_bytes(self, url: str, conditional: bool = False) -> bytes | None:
        """Body, or None for a 404 (a nowcast frame that aged out). `conditional`: a file asked for again and again (the
        typhoon list, a WBGT file) keeps its validators and body for a conditional GET, as get_text does; a tile is
        new every frame and is not kept."""
        status, body = await self._get(url, conditional=conditional)
        if status == 404:
            return None
        if status >= 400:
            raise _status_error(url, status)
        return body

    async def get_text(self, url: str, params: Any = None) -> str:
        status, body = await self._get(url, params, conditional=True)
        if status >= 400:
            raise _status_error(url, status)
        return body.decode("utf-8", errors="replace")

    async def get_json(self, url: str, params: Any = None) -> Any:
        text = await self.get_text(url, params)
        try:
            return json.loads(text)
        except (ValueError, RecursionError) as err:
            # e.g. a maintenance HTML page served with 200; RecursionError: a body nested thousands of levels deep
            raise JmaParseError(f"{url}: not JSON ({text[:60]!r})") from err


SHARED_KEY = "http"  # hass.data[DOMAIN][SHARED_KEY]: the SharedHttp while an entry uses it
_TSUNAMI_STARTS_KEY = "tsunami_request_starts"


def async_shared_http(data: dict[str, Any]) -> tuple[SharedHttp, Callable[[], None]]:
    """The SharedHttp of `data` (hass.data[DOMAIN]) for one more entry, and the release of it. The last entry to go
    drops cached bodies and requests. The small tsunami budget survives a final-entry reload."""
    shared: SharedHttp | None = data.get(SHARED_KEY)
    if shared is None:
        starts: deque[float] = data.setdefault(_TSUNAMI_STARTS_KEY, deque())
        shared = data[SHARED_KEY] = SharedHttp(tsunami_starts=starts)
    shared.users += 1
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        shared.users -= 1
        if shared.users <= 0 and data.get(SHARED_KEY) is shared:
            del data[SHARED_KEY]

    return shared, release
