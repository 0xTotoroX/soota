"""Independent node boundaries use synthetic records; no personal subscriptions or credentials."""

import json
import plistlib
import shutil
import socket
import subprocess
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr

from soota.errors import AuthBudgetError, InputError, SourceError, StorageError
from soota.proxy import ProxyConfig, ProxyFailure, ProxyNode, check_result, execute, load_config, save_config
from soota.proxy_sources import catalog, network, reference, singbox
from soota.proxy_sources.formats import outbounds
from soota.proxy_sources.shadowrocket import decode_archive

ID = str(uuid.UUID(int=1))
BACKUP = str(uuid.UUID(int=2))


def node(identity=ID, **changes):
    return dict(
        uuid=identity,
        type="Trojan",
        title="Synthetic",
        host="proxy.example.test",
        port="443",
        password="synthetic-private-value",
        peer="tls.example.test",
        **changes,
    )


def archive(records):
    return plistlib.dumps(
        {
            "$archiver": "NSKeyedArchiver",
            "$objects": ["$null", {"NS.objects": records}],
            "$top": {"root": plistlib.UID(1)},
        },
        fmt=plistlib.FMT_BINARY,
    )


def test_archive_decodes_without_executing_classes_and_rejects_cycles():
    assert decode_archive(archive([{"$class": plistlib.UID(0), **node()}, {"type": "Subscribe"}])) == [node()]
    grouped = decode_archive(
        archive(
            [
                node(data="https://sub.example.test/west"),
                {"type": "Subscribe", "title": "WestData", "host": "https://sub.example.test/west"},
            ]
        )
    )
    assert grouped[0]["group"] == "WestData"
    for raw in (b"not a plist", archive([node(), node()]), archive([plistlib.UID(1)])):
        with pytest.raises(StorageError, match="未更改原应用"):
            decode_archive(raw)


def test_protocol_auth_tls_and_chain_are_preserved():
    records = [node(chain="Upstream", data="private-source"), node(BACKUP, data="private-source")]
    records[1]["title"] = "Upstream"
    routes = outbounds(ID, records, "en1")
    assert routes[-1]["detour"] == BACKUP and "bind_interface" not in routes[-1]
    assert routes[0]["bind_interface"] == "en1"
    assert routes[0]["domain_resolver"] == {"server": "physical", "strategy": "ipv4_only"}
    assert routes[-1]["password"] == "synthetic-private-value"
    assert routes[-1]["tls"]["server_name"] == "tls.example.test"
    records[1]["chain"] = ID
    with pytest.raises(ValueError):
        outbounds(ID, records, "en1")
    records[1]["chain"] = ""
    records[1]["type"] = "Vmess"
    with pytest.raises(ValueError):
        outbounds(ID, records, "en1")


def test_vless_uses_protocol_uuid_and_reality_not_record_identity():
    record = node()
    record.update(type="VLESS", password=BACKUP, tls=True, xtls=2, publicKey="synthetic-public-key", shortId="abcd")
    route = outbounds(ID, [record], "en1")[0]
    assert route["uuid"] == BACKUP and route["tag"] == ID
    assert route["flow"] == "xtls-rprx-vision"
    assert route["tls"]["reality"]["public_key"] == "synthetic-public-key"


def test_catalog_and_saved_reference_do_not_expose_node_credentials(settings, monkeypatch):
    monkeypatch.setattr("soota.proxy_sources.read_nodes", lambda: [node(), node(BACKUP)])
    data = catalog()
    assert data["nodes"][0]["supported"]
    assert not any(value in json.dumps(data) for value in ("private-value", "proxy.example.test", "tls.example.test"))
    managed = ProxyNode(**reference(ID))
    save_config(settings, ProxyConfig(nodes=[managed], selected={"default": managed.name}))
    raw = (settings.config_dir / "credentials/proxies.json").read_text()
    assert "private-value" not in raw and "proxy.example.test" not in raw
    assert load_config(settings).nodes[0].source_id == ID
    with pytest.raises(InputError):
        reference(str(uuid.UUID(int=99)))


def test_independent_failover_never_enters_shared_proxy_and_cleans_each_core(settings, monkeypatch):
    nodes = [
        ProxyNode(name="primary", source="shadowrocket", source_id=ID),
        ProxyNode(name="shared", url=SecretStr("http://127.0.0.1:1082")),
        ProxyNode(name="backup", source="shadowrocket", source_id=BACKUP),
    ]
    save_config(
        settings, ProxyConfig(nodes=nodes, selected={"default": "primary"}, auto_failover=True, interval_seconds=0)
    )
    events = []

    @contextmanager
    def endpoint(identity):
        events.append(("start", identity))
        try:
            yield "http://soota:local-auth@127.0.0.1:10000"
        finally:
            events.append(("stop", identity))

    monkeypatch.setattr(singbox, "endpoint", endpoint)
    calls = []

    def invoke(route):
        calls.append(route.name)
        assert route.source_id and b"local-auth" in route.private_config()
        if route.name == "primary":
            raise ProxyFailure("rate_limit")
        return "collected"

    assert execute(settings, "youtube", invoke) == "collected"
    assert calls == ["primary", "backup"]
    assert events == [("start", ID), ("stop", ID), ("start", BACKUP), ("stop", BACKUP)]
    assert execute(settings, "youtube", invoke) == "collected"
    assert calls[-1] == "backup"


def test_independent_network_errors_rotate_but_auth_and_certificate_errors_do_not():
    with pytest.raises(ProxyFailure):
        check_result(1, "Connection reset by peer", "youtube", independent=True)
    for error in ("HTTP Error 403", "captcha required", "certificate verify failed"):
        with pytest.raises((AuthBudgetError, SourceError)) as caught:
            check_result(1, error, "youtube", independent=True)
        assert not isinstance(caught.value, ProxyFailure)


def test_physical_network_excludes_tun_and_fake_dns(monkeypatch):
    monkeypatch.setattr(network.sys, "platform", "darwin")
    monkeypatch.setattr(network.socket, "if_nameindex", lambda: [(1, "utun4"), (2, "en1")])
    monkeypatch.delenv("SOOTA_PROXY_INTERFACE", raising=False)
    monkeypatch.delenv("SOOTA_PROXY_DNS", raising=False)

    def command(args):
        if args[-1] == "-listnetworkserviceorder":
            return "Device: en0)\nDevice: en1)"
        if args[1] == "getifaddr":
            return "192.168.1.2" if args[-1] == "en1" else ""
        return "domain_name_server (ip_mult): {192.168.1.1}"

    monkeypatch.setattr(network, "command", command)
    assert network.physical_network() == ("en1", "192.168.1.1")
    monkeypatch.setenv("SOOTA_PROXY_DNS", "198.18.0.1")
    with pytest.raises(SourceError):
        network.physical_network()
    monkeypatch.setenv("SOOTA_PROXY_INTERFACE", "utun4")
    with pytest.raises(SourceError):
        network.physical_network()


@pytest.mark.skipif(not shutil.which("sing-box"), reason="installed sing-box integration")
def test_real_core_authenticated_loopback_stdin_and_cleanup(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(b"synthetic-origin")))
            self.end_headers()
            self.wfile.write(b"synthetic-origin")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(singbox, "physical_network", lambda: ("en1", "192.0.2.1"))
    monkeypatch.setattr(singbox, "read_nodes", lambda: [node()])
    monkeypatch.setattr(singbox, "outbounds", lambda *args: [{"type": "direct", "tag": ID}])
    children = []
    original = singbox.subprocess.Popen

    def popen(args, **kwargs):
        is_core = args[0] != "curl"
        if is_core:
            assert args[-2:] == ["-c", "stdin"] and "private-value" not in repr(args)
        child = original(args, **kwargs)
        if is_core:
            children.append(child)
        return child

    monkeypatch.setattr(singbox.subprocess, "Popen", popen)
    try:
        with pytest.raises(RuntimeError, match="cancel"):
            with singbox.endpoint(ID) as proxy:
                address = urlsplit(proxy)
                assert address.hostname == "127.0.0.1" and address.password
                result = subprocess.run(
                    ["curl", "--config", "-", "--noproxy", "", "--silent", "--fail", "--max-time", "4"],
                    input=f'proxy = "{proxy}"\nurl = "http://127.0.0.1:{server.server_port}/"\n',
                    text=True,
                    capture_output=True,
                    timeout=6,
                )
                assert result.returncode == 0 and result.stdout == "synthetic-origin"
                raise RuntimeError("cancel")
        assert children and all(child.poll() is not None for child in children)
        with socket.socket() as client:
            assert client.connect_ex(("127.0.0.1", address.port)) != 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
