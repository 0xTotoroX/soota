import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from soota.cli import app
from soota.errors import AuthBudgetError, InputError, SourceError, StorageError
from soota.providers.process import ProcessResult
from soota.providers.ytdlp import YtDlpProvider
from soota.proxy import ProxyConfig, ProxyFailure, ProxyNode, check_result, execute, inventory, load_config, save_config
from soota.routing import recognize

URL = "https://www.youtube.com/watch?v=--Example01"


def pool(settings, *, auto=True, attempts=3, interval=0):
    config = ProxyConfig(
        nodes=[
            ProxyNode(name=n, url=SecretStr(f"http://user:synthetic-secret@{n}.invalid:8080"))
            for n in ("primary", "backup", "third")
        ],
        selected={"default": "primary"},
        auto_failover=auto,
        max_attempts=attempts,
        interval_seconds=interval,
    )
    save_config(settings, config)
    return config


def test_failover_is_sticky_and_cooldown_survives_new_calls(settings):
    pool(settings)
    calls = []

    def invoke(route):
        calls.append(route.name)
        if route.name == "primary":
            raise ProxyFailure("rate_limit")
        return route.name

    assert execute(settings, "youtube", invoke) == "backup"
    assert execute(settings, "youtube", invoke) == "backup"
    assert calls == ["primary", "backup", "backup"]
    status = inventory(settings)
    assert status["platforms"]["youtube"][0]["name"] == "backup"
    assert next(r for r in status["platforms"]["youtube"] if r["name"] == "primary")["cooldown_seconds"] > 0
    assert "synthetic-secret" not in json.dumps(status)
    assert "primary.invalid" not in json.dumps(status)


def test_platforms_keep_independent_cooldowns(settings):
    pool(settings)
    with pytest.raises(AuthBudgetError):
        execute(settings, "youtube", lambda _: check_result(1, "HTTP Error 429: Too Many Requests", "youtube"))
    assert execute(settings, "bilibili", lambda r: r.name) == "primary"
    blocked = []
    with pytest.raises(AuthBudgetError) as failure:
        execute(settings, "youtube", lambda r: blocked.append(r.name))
    assert blocked == [] and failure.value.details["reason"] == "proxy_cooldown"
    assert failure.value.details["retry_after_seconds"] > 0


@pytest.mark.parametrize(
    "message",
    [
        "Sign in to confirm you're not a bot",
        "Join this channel to get access to members-only content",
        "Private video",
        "HTTP Error 403: Forbidden",
        "HTTP Error 401: Unauthorized",
        "captcha required",
        "Requested format is not available",
        "Video unavailable",
        "HTTP Error 404: Not Found",
    ],
)
def test_non_network_restrictions_do_not_rotate(settings, message):
    pool(settings)
    calls = []

    def invoke(route):
        calls.append(route.name)
        check_result(1, message, "youtube")

    with pytest.raises((AuthBudgetError, SourceError)):
        execute(settings, "youtube", invoke)
    assert calls == ["primary"]


def test_members_only_and_private_reasons_are_distinct():
    with pytest.raises(AuthBudgetError) as members_err:
        check_result(1, "Join this channel to get access to members-only content", "youtube")
    assert members_err.value.details["reason"] == "members_only"
    with pytest.raises(AuthBudgetError) as private_err:
        check_result(1, "Private video. Sign in if you've been granted access", "youtube")
    assert private_err.value.details["reason"] == "private_video"


@pytest.mark.parametrize(
    ("platform", "message"),
    [
        ("youtube", "HTTP Error 429"),
        ("bilibili", "HTTP Error 412"),
        ("bilibili", "code: -352"),
        ("youtube", "Unable to connect to proxy"),
    ],
)
def test_retryable_classification(platform, message):
    with pytest.raises(ProxyFailure):
        check_result(1, message, platform)


def test_nonfatal_rate_limit_warning_is_not_treated_as_complete_success():
    with pytest.raises(ProxyFailure):
        check_result(0, "WARNING: Unable to download subtitles: HTTP Error 429", "youtube")


def test_manual_and_attempt_cap_never_fall_back_to_direct(settings):
    pool(settings, attempts=2)
    calls = []

    def invoke(route):
        calls.append(route.name)
        raise ProxyFailure("proxy_unavailable")

    with pytest.raises(AuthBudgetError):
        execute(settings, "youtube", invoke)
    assert calls == ["primary", "backup"]
    assert execute(settings, "youtube", lambda r: r.name) == "third"
    pool(settings, auto=False)
    with pytest.raises(AuthBudgetError) as failure:
        execute(settings, "youtube", invoke)
    assert failure.value.details["proxy_attempts"] == []  # 原主节点的冷却没有被改策略清空。


def test_environment_override_is_exclusive_and_invalid_does_not_fall_back(settings, monkeypatch):
    pool(settings)
    monkeypatch.setenv("SOOTA_PROXY_URL", "socks5://user:synthetic-secret@localhost:1080")
    config = load_config(settings)
    assert [n.name for n in config.nodes] == ["environment"] and not config.auto_failover
    with pytest.raises(InputError):
        save_config(settings, config)
    monkeypatch.setenv("SOOTA_PROXY_URL", "malformed-secret")
    with pytest.raises(InputError):
        execute(settings, "youtube", lambda _: pytest.fail("invalid override must stop before dispatch"))


@pytest.mark.parametrize(
    "url",
    [
        "http://host",
        "ftp://host:21",
        "http://host:80/x",
        "http://host:99999",
        "http://host:80?token=private",
        "http://host:80\n--option",
    ],
)
def test_invalid_proxy_is_rejected_without_secret(url):
    with pytest.raises(InputError) as failure:
        ProxyNode(name="example", url=SecretStr(url))
    assert url not in str(failure.value)


def test_corrupt_config_and_state_stop_without_reset(settings):
    pool(settings)
    path = settings.data_dir / "proxy" / "youtube.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"cooldowns": "invalid"}')
    with pytest.raises(StorageError):
        execute(settings, "youtube", lambda _: pytest.fail("must not dispatch"))
    assert path.read_text() == '{"cooldowns": "invalid"}'
    (settings.config_dir / "credentials" / "proxies.json").write_text("broken")
    with pytest.raises(StorageError):
        load_config(settings)


def test_provider_passes_proxy_only_over_stdin_and_records_each_attempt(settings, monkeypatch):
    pool(settings)
    calls = []

    def process(argv, **kwargs):
        calls.append((argv, kwargs))
        assert "synthetic-secret" not in str(argv)
        assert "--config-locations" in argv
        assert argv[argv.index("--sleep-requests") + 1] == "0.75"
        if len(calls) == 1:
            return ProcessResult(1, "", "HTTP Error 429 signed-secret-url")
        return ProcessResult(0, '{"id":"--Example01", "subtitles":{}, "automatic_captions":{}}', "")

    monkeypatch.setattr("soota.providers.ytdlp.shutil.which", lambda _: "/test/yt-dlp")
    monkeypatch.setattr("soota.providers.ytdlp.run_process", process)
    provider = YtDlpProvider(settings)
    assert provider.inspect(recognize(URL)).source.id == "--Example01"
    assert len(calls) == len(provider.records) == 2
    assert b"primary.invalid" in calls[0][1]["input_bytes"]
    assert b"backup.invalid" in calls[1][1]["input_bytes"]
    assert [r.note for r in provider.records] == ["proxy:primary", "proxy:backup"]


def test_platform_calls_are_serialized_and_throttled(settings, monkeypatch):
    pool(settings, interval=2)
    entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
    pauses = []
    monkeypatch.setattr("soota.proxy._pause", pauses.append)

    def first(_):
        entered.set()
        assert release.wait(3)

    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(execute, settings, "youtube", first)
        assert entered.wait(3)
        two = workers.submit(execute, settings, "youtube", lambda _: second_entered.set())
        assert not second_entered.wait(0.1)
        release.set()
        one.result(timeout=3)
        two.result(timeout=3)
    assert second_entered.is_set() and len(pauses) == 1 and 0 < pauses[0] <= 2


def test_cli_manual_selection_and_policy_without_leaking_credentials(settings, monkeypatch):
    for key, value in (
        ("SOOTA_CONFIG_DIR", settings.config_dir),
        ("SOOTA_DATA_DIR", settings.data_dir),
        ("SOOTA_CACHE_DIR", settings.cache_dir),
    ):
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("TEST_PROXY_URL", "http://user:synthetic-secret@proxy.invalid:8080")
    runner = CliRunner()
    for args in (
        ["add", "example", "--url-env", "TEST_PROXY_URL"],
        ["use", "example", "--platform", "youtube"],
        ["policy", "--auto-failover", "--interval", "3"],
    ):
        result = runner.invoke(app, ["proxy", *args, "--json"])
        assert result.exit_code == 0, result.stdout
        assert "synthetic-secret" not in result.output and "proxy.invalid" not in result.output
        json.loads(result.stdout)
    config = load_config(settings)
    assert config.selected["youtube"] == "example" and config.auto_failover and config.interval_seconds == 3
    result = runner.invoke(app, ["proxy", "use", "missing", "--json"])
    assert result.exit_code == 3
    assert load_config(settings).selected["youtube"] == "example"


def test_round_robin_rotates_each_request_and_skips_cooldown_nodes(settings):
    config = pool(settings, auto=True, attempts=3, interval=0)
    config.round_robin = True
    save_config(settings, config)
    seen = []

    def invoke(route):
        seen.append(route.name)
        return route.name

    assert [execute(settings, "youtube", invoke) for _ in range(4)] == ["primary", "backup", "third", "primary"]

    def fail_backup(route):
        seen.append(route.name)
        if route.name == "backup":
            raise ProxyFailure("rate_limit")
        return route.name

    assert execute(settings, "youtube", fail_backup) == "third"
    assert execute(settings, "youtube", invoke) == "primary"
    assert execute(settings, "youtube", invoke) == "third"
