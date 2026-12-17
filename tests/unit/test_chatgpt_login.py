"""Only use local sockets and synthetic OAuth messages. Never launch a real browser."""
import asyncio
from io import BytesIO
import socket
import sys
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import pytest

from scripts import chatgpt_login as cli

_HOST = '127.0.0.1:12000'
_STATE = 'SYNTHETIC_STATE'
_CODE = 'SYNTHETIC_CODE'
_QUERY = f"state={_STATE}&code={_CODE}&client_id=fixture"
_URL = 'https://auth.openai.com/api/accounts/authorize?state=' + _STATE


def request(host=_HOST, query=_QUERY, path='/auth/callback', method='GET'):
    return f"{method} {path}?{query} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()


@pytest.mark.parametrize('payload', [
    request(host="evil.invalid"), request(host="localhost:12000"), request(host=f"{_HOST}\r\nHost: {_HOST}"),
    request(path="/auth/callback/"), request(path="http://evil.invalid/auth/callback"), request(method="POST"),
    request(query=f"state=other&code={_CODE}"), request(query=f"state={_STATE}&error=access_denied&code=x"),
    request(query="code=abc"), request(query="state=" + _STATE),
    request(query=_QUERY + "&code=abc"), request(query=_QUERY + "&%73tate=" + _STATE),
    request(query=_QUERY + "&scope=%zz"), request(query=_QUERY + "&scope=%FF"),
    request(query=_QUERY + "&scope=" + "a" * 17000), request(query="state=%C3%B1&code=x"),
])
def test_callback_rejects_invalid_requests(payload):
    assert cli._callback(payload, _HOST, _STATE) is None


class Auth:
    def __init__(self):
        self.calls = []
        self.context = SimpleNamespace(state=_STATE)

    def begin_login(self, redirect_uri):
        uri = urlsplit(redirect_uri)
        assert uri.scheme == 'http' and uri.hostname == '127.0.0.1'
        assert uri.port and uri.path == '/auth/callback'
        self.host = uri.netloc
        self.address = (uri.hostname, uri.port)
        return _URL, self.context

    def complete_login(self, context, params):
        assert context is self.context
        self.calls.append(params)

    def status(self):
        return {"authorized": bool(self.calls)}

    def send(self, query):
        with socket.create_connection(self.address, timeout=2) as client:
            client.sendall(request(self.host, query))
            data = client.recv(4096).decode()
        assert 'no-store' in data and 'no-referrer' in data
        assert _CODE not in data and _STATE not in data
        return data.split()[1]


def test_login_ignores_malformed_and_slow_peers(monkeypatch, capsys):
    auth = Auth()

    def open_tab(url, new):
        assert url == _URL
        with socket.create_connection(auth.address, timeout=2):
            assert auth.send("state=other&error=access_denied") == "400"
            assert auth.send(_QUERY + '&client_id=other') == "400"
            assert auth.send(_QUERY) == "200"
            assert auth.send(_QUERY) == "400"
        return True

    monkeypatch.setattr(cli.webbrowser, "open", open_tab)
    assert asyncio.run(cli._login(auth)) == 0
    assert auth.calls == [{"client_id": "fixture", "state": _STATE, "code": _CODE}]
    captured = capsys.readouterr()
    assert 'Continue with ChatGPT' in captured.out
    for value in (_URL, _CODE, _STATE):
        assert value not in captured.out + captured.err
    with pytest.raises(OSError):
        socket.create_connection(auth.address, timeout=1)


def test_declined_and_timeout_do_not_exchange(monkeypatch):
    auth = Auth()

    def decline(url, new):
        assert auth.send("state=" + _STATE + "&error=access_denied") == "200"
        return True

    monkeypatch.setattr(cli.webbrowser, 'open', decline)
    assert asyncio.run(cli._login(auth)) == 3
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a, **kw: True)
    assert asyncio.run(cli._login(auth, timeout=0.01)) == 4
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a, **kw: False)
    assert asyncio.run(cli._login(auth)) == 2
    assert not auth.calls


def test_untrusted_authorization_endpoint_never_opens(monkeypatch):
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a, **kw: pytest.fail("unexpected browser launch"))
    assert not cli._open_browser("https://auth.openai.com.evil.invalid/api/accounts/authorize")
    assert not cli._open_browser("http://auth.openai.com/api/accounts/authorize")


def test_main_hides_browser_and_token_exceptions(monkeypatch, capsys):
    from src import services
    auth = Auth()
    monkeypatch.setattr(services, 'chatgpt_auth', auth, raising=False)
    monkeypatch.setitem(sys.modules, 'src.services.chatgpt_auth', auth)
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a, **kw: auth.send(_QUERY) == "200")

    def fail(*args):
        raise RuntimeError(_URL + _CODE)

    monkeypatch.setattr(auth, 'complete_login', fail)
    assert cli.main([]) == 1
    captured = capsys.readouterr()
    assert "登录失败" in captured.err
    assert _STATE not in captured.out + captured.err and _CODE not in captured.out + captured.err


def registration(redirect_uri):
    return 'https://auth.openai.com/api/accounts/authorize?' + urlencode({
        'state': _STATE, 'redirect_uri': redirect_uri,
        'resource': "https://api.openai.com/v1", 'response_type': 'code',
        'code_challenge_method': 'S256', 'code_challenge': 'PUBLIC_DIGEST',
        'nonce': 'fixture', 'client_id': 'dynamic_agent_client',
    })


@pytest.mark.parametrize("mutation", [
    lambda url: url.replace("auth.openai.com", "auth.openai.com.evil.invalid"),
    lambda url: url.replace("/authorize", "/wrong"),
    lambda url: url.replace("12000", "12001"),
    lambda url: url + "&state=" + _STATE,
    lambda url: url + "&id_token_hint=private",
    lambda url: url.replace(_STATE, "other"),
    lambda url: url.replace('S256', 'plain'),
])
def test_nas_authorization_must_match_loopback_and_public_issuer(mutation):
    uri = "http://" + _HOST + "/auth/callback"
    with pytest.raises(ValueError):
        cli._validate_authorization(mutation(registration(uri)), _STATE, uri)


def test_stdio_only_returns_public_challenge_and_confirmation(monkeypatch):
    auth = Auth()
    monkeypatch.setattr(auth, 'begin_login', lambda uri: (registration(uri), auth.context))
    monkeypatch.setattr(auth, 'status', lambda: {'authorized': True, 'access_token': 'SECRET'})
    callback = {"state": _STATE, "code": _CODE, "client_id": "fixture"}
    source = BytesIO(cli._encode({'port': 12000}) + cli._encode(callback))
    sink = BytesIO()
    assert cli._serve_stdio(auth, source, sink) == 0
    assert auth.calls == [callback]
    assert b'SECRET' not in sink.getvalue() and _CODE.encode() not in sink.getvalue()
    sink.seek(0)
    assert cli._decode(sink.readline()) == {
        'url': registration('http://' + _HOST + '/auth/callback'), 'state': _STATE}
    assert cli._decode(sink.readline()) == {'authorized': True}


@pytest.mark.parametrize("data", [
    b'{"port": 0}\n', b'{"port": true}\n', b'{"port": 80, "host": "localhost"}\n',
    b'{"port": 12000}\n{"code":"x","state":"wrong"}\n',
    b'{"port": 12000}\n{"state":"SYNTHETIC_STATE","code":"x","extra":"bad"}\n',
    b'{"port": 12000}\n',
])
def test_stdio_rejects_invalid_hello_callback_or_disconnect(monkeypatch, data):
    auth = Auth()
    monkeypatch.setattr(auth, 'begin_login', lambda uri: (registration(uri), auth.context))
    with pytest.raises(ValueError):
        cli._serve_stdio(auth, BytesIO(data), BytesIO())
    assert auth.calls == []


def test_nas_roundtrip_uses_only_fixed_ssh_command_and_no_local_auth(monkeypatch, capsys):
    auth = Auth()
    messages = []

    class Pipe:
        closed = False

        def write(self, frame):
            messages.append(cli._decode(frame))

        async def drain(self):
            pass

        async def readline(self):
            if len(messages) == 1:
                redirect = f"http://127.0.0.1:{messages[0]['port']}/auth/callback"
                auth.begin_login(redirect)
                return cli._encode({'url': registration(redirect), 'state': _STATE})
            return cli._encode({'authorized': True})

        def close(self):
            self.closed = True

        async def wait(self):
            if not self.closed:
                await asyncio.Future()
            return 0

    pipe = Pipe()
    pipe.stdout = pipe.stdin = pipe

    async def start(*args, **kw):
        assert args == cli._SSH and '-T' in args and 'nas' in args
        assert _CODE not in str(args) and _STATE not in str(args)
        return pipe

    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(cli.webbrowser, 'open', lambda *a, **kw: auth.send(_QUERY + "&scope=openid") == '200')
    assert cli.main(["--nas"]) == 0
    assert messages == [{'port': auth.address[1]}, {'state': _STATE, 'code': _CODE, 'client_id': 'fixture'}]
    assert pipe.closed and not auth.calls
    captured = capsys.readouterr()
    assert _STATE not in captured.out + captured.err and _CODE not in captured.out + captured.err


def test_real_registration_is_compatible_with_nas_without_transmitting_verifier(tmp_path, monkeypatch):
    from src.services import chatgpt_auth

    monkeypatch.setenv('CHATGPT_AUTH_DIR', str(tmp_path / "login"))
    redirect = 'http://' + _HOST + '/auth/callback'
    url, context = chatgpt_auth.begin_login(redirect)
    cli._validate_authorization(url, context.state, redirect)
    assert context.verifier not in url


def test_wait_callback_stops_if_ssh_closes():
    async def wait():
        return 255

    async def check():
        pending = asyncio.get_running_loop().create_future()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(cli._wait_callback(pending, SimpleNamespace(wait=wait)), timeout=0.5)

    asyncio.run(check())
