"""Tests for _call() — URL construction, headers, body, response handling."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tbank_invest_mcp import server
from tbank_invest_mcp.server import BASE_URL, SERVICE_PREFIX, _call


@pytest.fixture(autouse=True)
def reset_client():
    """_call() reuses one module-level client; drop it so each test gets its mock."""
    server._client = None
    server._proxy_client = None
    server._proxy_down_until = 0.0
    yield
    server._client = None
    server._proxy_client = None
    server._proxy_down_until = 0.0


def _make_mock_response(data: dict, status_code: int = 200):
    resp = MagicMock()
    resp.json.return_value = data
    resp.status_code = status_code
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


@pytest.fixture
def make_http_mock():
    """Factory: make_http_mock(data, status_code) → configured AsyncClient mock."""
    def _make(data=None, status_code=200):
        resp = _make_mock_response(data or {}, status_code)
        client = AsyncMock()
        client.post.return_value = resp
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        return client
    return _make


class TestCallUrlConstruction:
    async def test_url_format(self, make_http_mock):
        client = make_http_mock({"ok": True})
        with patch("httpx.AsyncClient", return_value=client):
            await _call("UsersService", "GetAccounts", {})
        url = client.post.call_args[0][0]
        assert url == f"{BASE_URL}/{SERVICE_PREFIX}.UsersService/GetAccounts"

    async def test_url_contains_base(self, make_http_mock):
        client = make_http_mock()
        with patch("httpx.AsyncClient", return_value=client):
            await _call("MarketDataService", "GetCandles", {})
        url = client.post.call_args[0][0]
        assert url.startswith(BASE_URL)
        assert "MarketDataService" in url
        assert "GetCandles" in url


class TestCallHeaders:
    async def test_auth_header_sent(self, make_http_mock):
        client = make_http_mock()
        with patch("httpx.AsyncClient", return_value=client):
            await _call("UsersService", "GetInfo", {})
        headers = client.post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-token"
        assert headers["Content-Type"] == "application/json"


class TestCallBody:
    async def test_none_body_sends_empty_dict(self, make_http_mock):
        client = make_http_mock()
        with patch("httpx.AsyncClient", return_value=client):
            await _call("UsersService", "GetInfo", None)
        assert client.post.call_args[1]["json"] == {}

    async def test_body_passed_as_json(self, make_http_mock):
        client = make_http_mock()
        body = {"accountId": "acc123", "limit": 50}
        with patch("httpx.AsyncClient", return_value=client):
            await _call("OperationsService", "GetPortfolio", body)
        assert client.post.call_args[1]["json"] == body


class TestCallResponse:
    async def test_returns_json(self, make_http_mock):
        expected = {"accounts": [{"id": "123"}]}
        client = make_http_mock(expected)
        with patch("httpx.AsyncClient", return_value=client):
            result = await _call("UsersService", "GetAccounts", {})
        assert result == expected

    async def test_raises_on_http_error(self, make_http_mock):
        client = make_http_mock(status_code=401)
        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(httpx.HTTPStatusError):
                await _call("UsersService", "GetAccounts", {})

    async def test_raises_on_404(self, make_http_mock):
        client = make_http_mock(status_code=404)
        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(httpx.HTTPStatusError):
                await _call("InstrumentsService", "GetInstrumentBy", {"id": "xxx"})


class TestCallErrorMessage:
    """The exception text is what the model reads as the tool error."""

    @staticmethod
    async def _error(response: httpx.Response) -> httpx.HTTPStatusError:
        # A real httpx.Response, so raise_for_status() behaves exactly as in production.
        response.request = httpx.Request("POST", f"{BASE_URL}/{SERVICE_PREFIX}.InstrumentsService/GetInstrumentBy")
        client = AsyncMock()
        client.post.return_value = response
        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await _call("InstrumentsService", "GetInstrumentBy", {"id": "xxx"})
        return exc_info.value

    async def test_carries_api_message_and_code(self):
        error = await self._error(httpx.Response(
            404, json={"code": 5, "message": "Instrument not found", "description": "50002"},
        ))
        assert str(error) == (
            "T-Bank API returned HTTP 404 for InstrumentsService/GetInstrumentBy: "
            "Instrument not found (error code 50002)"
        )

    async def test_message_without_code(self):
        error = await self._error(httpx.Response(400, json={"message": "`interval` is invalid"}))
        assert str(error).endswith("GetInstrumentBy: `interval` is invalid")

    async def test_non_json_body_is_quoted(self):
        error = await self._error(httpx.Response(502, text="<html>Bad Gateway</html>"))
        assert str(error).endswith("HTTP 502 for InstrumentsService/GetInstrumentBy: <html>Bad Gateway</html>")

    async def test_empty_body(self):
        error = await self._error(httpx.Response(503))
        assert str(error).endswith("no details in the response")

    async def test_json_without_message_is_quoted(self):
        error = await self._error(httpx.Response(500, json={"unexpected": True}))
        assert '"unexpected"' in str(error)

    async def test_long_body_is_truncated(self):
        error = await self._error(httpx.Response(500, text="x" * 5000))
        assert len(str(error)) < 500

    async def test_no_url_or_token_in_message(self):
        error = await self._error(httpx.Response(401, json={"message": "Authentication token is missing or invalid"}))
        assert "https://" not in str(error)
        assert "test-token" not in str(error)

    async def test_response_stays_available(self):
        error = await self._error(httpx.Response(404, json={"message": "Instrument not found"}))
        assert error.response.status_code == 404


class TestCallTransportErrors:
    """Failures with no HTTP status at all: the model still has to be told what happened."""

    @staticmethod
    async def _error(exc: Exception, expected: type[Exception]) -> Exception:
        client = AsyncMock()
        client.post.side_effect = exc
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            with pytest.raises(expected) as exc_info:
                await _call("MarketDataService", "GetTradingStatus", {})
        return exc_info.value

    async def test_timeout_is_not_an_empty_message(self):
        # httpx raises timeouts with an empty message; FastMCP would report "Error executing tool x: ".
        error = await self._error(httpx.ReadTimeout(""), httpx.ReadTimeout)
        assert str(error) == (
            "T-Bank API request MarketDataService/GetTradingStatus failed (ReadTimeout): "
            "no answer within 30 seconds; the request can be retried"
        )

    async def test_connect_timeout_keeps_its_type(self):
        error = await self._error(httpx.ConnectTimeout(""), httpx.ConnectTimeout)
        assert "ConnectTimeout" in str(error)
        assert isinstance(error, httpx.TimeoutException)

    async def test_connect_timeout_says_how_long_and_how_often(self):
        error = await self._error(httpx.ConnectTimeout(""), httpx.ConnectTimeout)
        assert "no connection within 4 seconds in 6 attempts" in str(error)

    async def test_network_error_keeps_its_details(self):
        error = await self._error(httpx.ConnectError("Name or service not known"), httpx.ConnectError)
        assert str(error) == (
            "T-Bank API request MarketDataService/GetTradingStatus failed (ConnectError): "
            "Name or service not known"
        )

    async def test_token_never_reaches_the_message(self):
        # h11 quotes the whole header when it refuses one; whatever an error quotes, not the token.
        error = await self._error(
            httpx.LocalProtocolError("Illegal header value b'Bearer test-token'"), httpx.LocalProtocolError
        )
        assert "test-token" not in str(error)
        assert "Bearer <token>" in str(error)

    async def test_error_without_details(self):
        error = await self._error(httpx.ReadError(""), httpx.ReadError)
        assert str(error).endswith("failed (ReadError): no details")


class TestCallRetriesLostConnections:
    """New connections get dropped on some networks: a request that never got through is resent."""

    @staticmethod
    def _ok():
        response = httpx.Response(200, json={"ok": True})
        response.request = httpx.Request("POST", BASE_URL)
        return response

    async def test_a_dropped_handshake_is_retried(self):
        client = AsyncMock()
        client.post.side_effect = [httpx.ConnectTimeout(""), httpx.ConnectTimeout(""), self._ok()]
        with patch("httpx.AsyncClient", return_value=client), \
                patch.object(server.asyncio, "sleep", AsyncMock()) as sleep:
            assert await _call("UsersService", "GetAccounts", {}) == {"ok": True}
        assert client.post.await_count == 3
        assert [c.args[0] for c in sleep.await_args_list] == [0.2, 0.5]

    async def test_a_stale_kept_alive_connection_is_retried(self):
        client = AsyncMock()
        client.post.side_effect = [httpx.RemoteProtocolError("Server disconnected"), self._ok()]
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            assert await _call("UsersService", "GetAccounts", {}) == {"ok": True}
        assert client.post.await_count == 2

    async def test_gives_up_after_the_last_attempt(self):
        client = AsyncMock()
        client.post.side_effect = httpx.ConnectTimeout("")
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            with pytest.raises(httpx.ConnectTimeout):
                await _call("UsersService", "GetAccounts", {})
        assert client.post.await_count == server.CONNECT_ATTEMPTS

    async def test_a_gateway_giving_up_on_a_slow_request_is_not_repeated(self):
        client = AsyncMock()
        client.post.side_effect = httpx.RemoteProtocolError("Server disconnected")
        clock = iter([0.0, 30.0])
        with patch("httpx.AsyncClient", return_value=client), \
                patch.object(server.asyncio, "sleep", AsyncMock()), \
                patch.object(server.time, "monotonic", lambda: next(clock)):
            with pytest.raises(httpx.RemoteProtocolError):
                await _call("UsersService", "GetAccounts", {})
        assert client.post.await_count == 1

    async def test_a_read_timeout_is_not_repeated(self):
        # The request reached the API; another 30 s wait would only make the tool call longer.
        client = AsyncMock()
        client.post.side_effect = httpx.ReadTimeout("")
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            with pytest.raises(httpx.ReadTimeout):
                await _call("UsersService", "GetAccounts", {})
        assert client.post.await_count == 1

    async def test_a_broken_request_is_not_repeated(self):
        client = AsyncMock()
        client.post.side_effect = httpx.LocalProtocolError("Illegal header value")
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            with pytest.raises(httpx.LocalProtocolError):
                await _call("UsersService", "GetAccounts", {})
        assert client.post.await_count == 1

    def test_handshake_has_its_own_short_timeout(self):
        client = server._get_client()
        assert client.timeout.connect == server.CONNECT_TIMEOUT_SECONDS
        assert client.timeout.read == server.TIMEOUT_SECONDS


class TestCallProxy:
    """TBANK_PROXY: T-API requests go through it, and direct when it fails."""

    PROXY = "socks5h://127.0.0.1:1080"

    @staticmethod
    def _ok(tag="ok"):
        response = httpx.Response(200, json={"via": tag})
        response.request = httpx.Request("POST", BASE_URL)
        return response

    @staticmethod
    def _clients(proxied, direct):
        """httpx.AsyncClient stand-in: the proxied mock for a client made with proxy=, else direct."""
        made = []

        def factory(*args, **kwargs):
            made.append(kwargs.get("proxy"))
            return proxied if kwargs.get("proxy") else direct
        return factory, made

    async def test_without_the_variable_requests_go_direct(self):
        direct = AsyncMock()
        direct.post.return_value = self._ok("direct")
        factory, made = self._clients(AsyncMock(), direct)
        with patch("httpx.AsyncClient", side_effect=factory):
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "direct"}
        assert made == [None]

    async def test_requests_go_through_the_proxy(self, monkeypatch):
        monkeypatch.setenv("TBANK_PROXY", self.PROXY)
        proxied, direct = AsyncMock(), AsyncMock()
        proxied.post.return_value = self._ok("proxy")
        factory, made = self._clients(proxied, direct)
        with patch("httpx.AsyncClient", side_effect=factory):
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "proxy"}
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "proxy"}
        assert made == [self.PROXY]  # one client, reused
        direct.post.assert_not_awaited()

    @pytest.mark.parametrize("failure", [
        httpx.ConnectError("[Errno 61] Connection refused"),  # nothing listens where the proxy was
        httpx.ConnectTimeout(""),  # no such host on this network
        httpx.ProxyError("Connection refused by destination"),  # the proxy cannot reach T-API
    ])
    async def test_a_failing_proxy_falls_back_to_direct_at_once(self, monkeypatch, failure):
        monkeypatch.setenv("TBANK_PROXY", self.PROXY)
        proxied, direct = AsyncMock(), AsyncMock()
        proxied.post.side_effect = failure
        direct.post.return_value = self._ok("direct")
        factory, _ = self._clients(proxied, direct)
        with patch("httpx.AsyncClient", side_effect=factory), \
                patch.object(server.asyncio, "sleep", AsyncMock()) as sleep:
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "direct"}
        assert proxied.post.await_count == 1  # no retries through a proxy that is not there
        sleep.assert_not_awaited()

    async def test_a_failed_proxy_is_left_alone_for_a_while_then_tried_again(self, monkeypatch):
        monkeypatch.setenv("TBANK_PROXY", self.PROXY)
        proxied, direct = AsyncMock(), AsyncMock()
        proxied.post.side_effect = [httpx.ConnectError("refused"), self._ok("proxy")]
        direct.post.return_value = self._ok("direct")
        factory, _ = self._clients(proxied, direct)
        now = [1000.0]
        with patch("httpx.AsyncClient", side_effect=factory), \
                patch.object(server.time, "monotonic", lambda: now[0]):
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "direct"}
            now[0] += server.PROXY_RETRY_SECONDS - 1
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "direct"}
            assert proxied.post.await_count == 1
            now[0] += 2
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "proxy"}
        assert proxied.post.await_count == 2

    async def test_a_stale_connection_to_the_proxy_is_retried_through_it(self, monkeypatch):
        monkeypatch.setenv("TBANK_PROXY", self.PROXY)
        proxied, direct = AsyncMock(), AsyncMock()
        proxied.post.side_effect = [httpx.RemoteProtocolError("Server disconnected"), self._ok("proxy")]
        factory, _ = self._clients(proxied, direct)
        with patch("httpx.AsyncClient", side_effect=factory), patch.object(server.asyncio, "sleep", AsyncMock()):
            assert await _call("UsersService", "GetAccounts", {}) == {"via": "proxy"}
        direct.post.assert_not_awaited()

    async def test_an_api_error_through_the_proxy_is_not_a_reason_to_go_direct(self, monkeypatch):
        monkeypatch.setenv("TBANK_PROXY", self.PROXY)
        proxied, direct = AsyncMock(), AsyncMock()
        response = httpx.Response(404, json={"message": "Instrument not found", "description": "50002"})
        response.request = httpx.Request("POST", BASE_URL)
        proxied.post.return_value = response
        factory, _ = self._clients(proxied, direct)
        with patch("httpx.AsyncClient", side_effect=factory):
            with pytest.raises(httpx.HTTPStatusError, match="Instrument not found"):
                await _call("InstrumentsService", "GetInstrumentBy", {})
        direct.post.assert_not_awaited()

    @pytest.mark.parametrize("value", [
        "user:secret@proxy.lan:1080", "socks4://user:secret@proxy.lan:1080", "ftp://user:secret@proxy.lan",
    ])
    async def test_a_malformed_proxy_is_named_without_echoing_it(self, monkeypatch, value):
        monkeypatch.setenv("TBANK_PROXY", value)
        with pytest.raises(ValueError, match="TBANK_PROXY must be a proxy URL") as exc_info:
            await _call("UsersService", "GetAccounts", {})
        assert "secret" not in str(exc_info.value)  # a proxy URL may carry a password

    def test_the_proxied_client_is_configured_like_the_direct_one(self):
        client = server._get_proxy_client(self.PROXY)
        assert client.timeout.connect == server.CONNECT_TIMEOUT_SECONDS
        assert client.timeout.read == server.TIMEOUT_SECONDS


class TestCallRateLimit:
    """HTTP 429: the API is out of requests for this minute and says when the next one starts."""

    @staticmethod
    def _response(status, headers=None, body=None):
        response = httpx.Response(status, headers=headers or {}, json=body if body is not None else {})
        response.request = httpx.Request("POST", f"{BASE_URL}/{SERVICE_PREFIX}.InstrumentsService/FindInstrument")
        return response

    async def test_waits_for_the_next_minute_and_repeats_once(self):
        limited = self._response(429, {"x-ratelimit-limit": "200, 200;w=60", "x-ratelimit-reset": "7"})
        client = AsyncMock()
        client.post.side_effect = [limited, self._response(200, body={"instruments": []})]
        with patch("httpx.AsyncClient", return_value=client), \
                patch.object(server.asyncio, "sleep", AsyncMock()) as sleep:
            assert await _call("InstrumentsService", "FindInstrument", {}) == {"instruments": []}
        assert client.post.await_count == 2
        sleep.assert_awaited_once_with(8)  # the seconds left of the minute, and one more

    async def test_a_second_refusal_is_an_error_that_says_why(self):
        limited = self._response(429, {"x-ratelimit-limit": "200, 200;w=60", "x-ratelimit-reset": "30"})
        client = AsyncMock()
        client.post.return_value = limited
        with patch("httpx.AsyncClient", return_value=client), patch.object(server.asyncio, "sleep", AsyncMock()):
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await _call("InstrumentsService", "FindInstrument", {})
        assert client.post.await_count == 2
        message = str(exc_info.value)
        assert "rate limit of InstrumentsService (200 requests a minute)" in message
        assert "resets in 30 seconds" in message

    async def test_does_not_wait_longer_than_a_tool_call_should_take(self):
        limited = self._response(429, {"x-ratelimit-reset": str(server.RATE_LIMIT_WAIT_SECONDS + 1)})
        client = AsyncMock()
        client.post.return_value = limited
        with patch("httpx.AsyncClient", return_value=client), \
                patch.object(server.asyncio, "sleep", AsyncMock()) as sleep:
            with pytest.raises(httpx.HTTPStatusError):
                await _call("InstrumentsService", "FindInstrument", {})
        assert client.post.await_count == 1
        sleep.assert_not_awaited()

    async def test_without_the_reset_header_there_is_nothing_to_wait_for(self):
        client = AsyncMock()
        client.post.return_value = self._response(429)
        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(httpx.HTTPStatusError, match="rate limit of InstrumentsService is used up"):
                await _call("InstrumentsService", "FindInstrument", {})
        assert client.post.await_count == 1
