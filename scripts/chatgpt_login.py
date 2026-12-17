"""Interactive local login for the Goofish monitor. Never print authorization URLs."""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import hmac
import re
import sys
import webbrowser
from urllib.parse import parse_qsl, urlsplit

_HOST = "127.0.0.1"
_PATH = "/auth/callback"
_MAX_BYTES = 16384


def _callback(request: bytes, host: str, state: str) -> dict[str, str] | None:
    """Accept one unambiguous, state-bound GET from the system browser."""
    if len(request) > _MAX_BYTES:
        return None
    try:
        first, *headers = request.decode("ascii").split("\r\n")
        method, target, version = first.split(" ")
        if method != "GET" or version not in ("HTTP/1.0", "HTTP/1.1"):
            return None
        hosts = []
        for line in headers:
            if not line:
                break
            name, value = line.split(":", 1)
            if name.strip() != name or not name or "\n" in line or "\r" in line:
                return None
            if name.lower() == "host":
                hosts.append(value.strip())
        if hosts != [host] or "#" in target or re.search(r"%(?![0-9a-fA-F]{2})", target):
            return None
        path, query = target.split("?", 1)
        if path != _PATH:
            return None
        fields = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                           max_num_fields=16, errors="strict")
        params = dict(fields)
        if len(fields) != len(params) or not state or not hmac.compare_digest(params.get("state", ""), state):
            return None
        if "error" in params:
            return params if params["error"] == "access_denied" and "code" not in params else None
        if not params.get("code", "").strip():
            return None
        return params
    except (ValueError, TypeError):
        return None


def _open_browser(url: str) -> bool:
    destination = urlsplit(url)
    if (destination.scheme, destination.netloc, destination.path) != (
        "https", "auth.openai.com", "/api/accounts/authorize"
    ):
        return False
    return webbrowser.open(url, new=2)



# Only the NAS stores the PKCE verifier, issued tokens and account metadata.
# Never put the callback, authorization URL or code on an SSH command line.
_SSH = (
    "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
    "nas", "/usr/local/bin/docker", "exec", "-i", "ai-goofish-monitor-app",
    "python", "-m", "scripts.chatgpt_login", "--stdio",
)
_CALLBACK_KEYS = {"state", "code", "client_id"}
_REQUEST_KEYS = {
    "client_id", "agent_name_hint", "ext_agent_host_id", "response_type", "redirect_uri",
    "scope", "resource", "state", "nonce", "code_challenge_method", "code_challenge", "prompt",
}


def _validate_authorization(url: str, state: str, redirect: str):
    if not isinstance(url, str) or not isinstance(state, str) or not state:
        raise ValueError
    target = urlsplit(url)
    fields = parse_qsl(target.query, max_num_fields=16, strict_parsing=True, keep_blank_values=True)
    query = dict(fields)
    if (not url.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in url)
            or (target.scheme, target.netloc, target.path, target.fragment) !=
               ("https", "auth.openai.com", "/api/accounts/authorize", "")
            or len(fields) != len(query) or query.keys() - _REQUEST_KEYS
            or query.get("redirect_uri") != redirect or query.get("state") != state
            or query.get("resource") != "https://api.openai.com/v1"
            or query.get("response_type") != "code" or not query.get("code_challenge")
            or query.get("code_challenge_method") != "S256"):
        raise ValueError


def _encode(value: dict) -> bytes:
    line = (json.dumps(value) + "\n").encode()
    if len(line) > _MAX_BYTES:
        raise ValueError
    return line


def _decode(line: bytes) -> dict:
    if len(line) > _MAX_BYTES or not line.endswith(b"\n"):
        raise ValueError
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _serve_stdio(auth, source, sink) -> int:
    hello = _decode(source.readline(_MAX_BYTES + 1))
    port = hello.get("port")
    if set(hello) != {"port"} or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    redirect = f"http://{_HOST}:{port}{_PATH}"
    url, context = auth.begin_login(redirect)
    _validate_authorization(url, context.state, redirect)
    sink.write(_encode({"url": url, "state": context.state}))
    sink.flush()
    params = _decode(source.readline(_MAX_BYTES + 1))
    if (params.keys() - _CALLBACK_KEYS or not params.get("code")
            or not all(isinstance(v, str) for v in params.values())
            or not hmac.compare_digest(params.get("state", ""), context.state)):
        raise ValueError
    auth.complete_login(context, params)
    if not auth.status()["authorized"]:
        return 1
    sink.write(_encode({"authorized": True}))
    sink.flush()
    return 0


async def _exchange(remote, payload: dict, timeout: int) -> dict:
    async def exchange():
        remote.stdin.write(_encode(payload))
        await remote.stdin.drain()
        return _decode(await remote.stdout.readline())

    return await asyncio.wait_for(exchange(), timeout)


async def _nas_login() -> int:
    remote = await asyncio.create_subprocess_exec(
        *_SSH, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=_MAX_BYTES,
    )
    try:
        return await _login(None, remote=remote)
    finally:
        remote.stdin.close()
        try:
            await asyncio.wait_for(remote.wait(), 2)
        except asyncio.TimeoutError:
            remote.kill()
            await remote.wait()


async def _wait_callback(callback, remote):
    if remote is None:
        return await callback
    closed = asyncio.create_task(remote.wait())
    try:
        await asyncio.wait((callback, closed), return_when=asyncio.FIRST_COMPLETED)
        if closed.done():
            raise ConnectionError
        return callback.result()
    finally:
        closed.cancel()
        await asyncio.gather(closed, return_exceptions=True)


async def _login(auth, *, timeout: float = 300, remote=None) -> int:
    callback = asyncio.get_running_loop().create_future()
    pending: set[asyncio.Task] = set()

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            # A browser preconnecting or a slow local peer cannot monopolize the listener.
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            params = _callback(request, host, state)
            if params is not None and not callback.done():
                callback.set_result(params)
                status = "200 OK"
                message = "已收到登录回调。请关闭此页，回到终端查看授权结果。"
            else:
                status = "400 Bad Request"
                message = "此请求无效。请在原浏览器窗口继续授权。"
            writer.write((
                f"HTTP/1.1 {status}\r\nConnection: close\r\n"
                "Content-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\n"
                "Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n"
                "Referrer-Policy: no-referrer\r\nX-Content-Type-Options: nosniff\r\n\r\n"
                + message
            ).encode())
            await asyncio.wait_for(writer.drain(), 1)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    def accept(reader, writer):
        task = asyncio.create_task(receive(reader, writer))
        pending.add(task)
        task.add_done_callback(pending.discard)

    server = await asyncio.start_server(accept, _HOST, 0, start_serving=False, limit=_MAX_BYTES)
    try:
        async with server:
            port = server.sockets[0].getsockname()[1]
            host = f"{_HOST}:{port}"
            redirect = f"http://{host}{_PATH}"
            if remote is None:
                url, context = auth.begin_login(redirect)
                state = context.state
            else:
                hello = await _exchange(remote, {"port": port}, 20)
                url, state = hello["url"], hello["state"]
                _validate_authorization(url, state, redirect)
            await server.start_serving()
            print("Continue with ChatGPT\n启用后，闲鱼商品分析将使用你的 ChatGPT 套餐额度。"
                  "请在本机浏览器确认授权，无需复制任何链接或凭据。", flush=True)
            if not await asyncio.to_thread(_open_browser, url):
                print("无法打开系统浏览器，请在有图形界面的本机重试。", file=sys.stderr)
                return 2
            try:
                params = await asyncio.wait_for(_wait_callback(callback, remote), timeout)
            except asyncio.TimeoutError:
                print("登录已超时，请重新运行登录命令。", file=sys.stderr)
                return 4
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    if "error" in params:
        print("已取消授权。", file=sys.stderr)
        return 3
    if remote is None:
        auth.complete_login(context, params)
        result = auth.status()
    else:
        result = await _exchange(remote, {k: params[k] for k in _CALLBACK_KEYS if k in params}, 90)
    if result.get("authorized") is not True:
        print("尚未获得 ChatGPT 套餐使用权限。", file=sys.stderr)
        return 1
    print("已完成 ChatGPT 授权。请在闲鱼设置中检查连接及模型。")
    print("套餐用量管理 https://chatgpt.com/settings/usage")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="通过本机浏览器授权闲鱼商品分析")
    location = parser.add_mutually_exclusive_group()
    location.add_argument("--nas", action="store_true", help="通过 SSH 别名 nas 在闲鱼容器内完成授权")
    location.add_argument("--stdio", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.nas:
            return asyncio.run(_nas_login())
        from src.services import chatgpt_auth
        if args.stdio:
            if sys.stdin.isatty() or sys.stdout.isatty():
                return 1
            signal.alarm(450)  # Bound an abandoned SSH exchange in the Linux container.
            try:
                return _serve_stdio(chatgpt_auth, sys.stdin.buffer, sys.stdout.buffer)
            finally:
                signal.alarm(0)
        return asyncio.run(_login(chatgpt_auth))
    except KeyboardInterrupt:
        print("已中断登录。", file=sys.stderr)
        return 130
    except Exception:
        # Browser, HTTP and token errors may contain callback URLs and credentials.
        print("登录失败，请检查网络、SSH 连接（NAS 模式）、依赖、授权目录权限和账号的套餐授权。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
