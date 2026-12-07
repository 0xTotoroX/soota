"""真实 yt-dlp + 本机 HTTP 代理；不访问平台、不读取 Cookie。"""

import base64
import json
import shutil
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import SecretStr

from soota.providers.process import run_process
from soota.proxy import ProxyConfig, ProxyNode, check_result, execute, save_config


@contextmanager
def proxy_server(status, requests):
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.reply()

        def do_GET(self):
            self.reply()

        def reply(self):
            requests.append((self.path, self.headers.get("Proxy-Authorization")))
            self.send_response(status)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", "3")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b"ID3")

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def test_actual_ytdlp_uses_authenticated_proxy_then_switches_on_429(settings, monkeypatch):
    binary = shutil.which("yt-dlp")
    if binary is None:
        pytest.skip("yt-dlp is an optional external runtime")
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SOOTA_PROXY_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    first, second = [], []
    with proxy_server(429, first) as primary, proxy_server(200, second) as backup:
        save_config(
            settings,
            ProxyConfig(
                nodes=[
                    ProxyNode(name=n, url=SecretStr(f"http://sample:testpass@127.0.0.1:{port}"))
                    for n, port in (("primary", primary), ("backup", backup))
                ],
                selected={"default": "primary"},
                auto_failover=True,
                interval_seconds=0,
            ),
        )
        attempts = []

        def invoke(route):
            attempts.append(route.name)
            result = run_process(
                [
                    binary,
                    "--ignore-config",
                    "--config-locations",
                    "-",
                    "--force-generic-extractor",
                    "--skip-download",
                    "--dump-single-json",
                    "--simulate",
                    "--retries",
                    "0",
                    "--extractor-retries",
                    "0",
                    "--socket-timeout",
                    "3",
                    "--",
                    "http://source.invalid/sample.mp3",
                ],
                timeout=15,
                max_bytes=200000,
                input_bytes=route.private_config(),
            )
            check_result(result.returncode, result.stderr, "youtube")
            return json.loads(result.stdout)

        result = execute(settings, "youtube", invoke)
    assert result["id"] == "sample"
    assert attempts == ["primary", "backup"]
    assert first and second
    expected_auth = "Basic " + base64.b64encode(b"sample:testpass").decode()
    assert all(path == "http://source.invalid/sample.mp3" and auth == expected_auth for path, auth in first + second)
