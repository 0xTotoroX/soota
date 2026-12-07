import json
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from soota.errors import ContractError, InputError, SourceError
from soota.models import TranscriptMode, TranscriptSource
from soota.pipeline import estimate, ingest
from soota.planning.routes import _steps
from soota.providers.baidu import BaiduProvider, parse_manifest
from soota.providers.priority import ordered_names
from soota.providers.process import ProcessResult
from soota.routing import recognize
from soota.tasks.entry import execution_context, prepare_task
from soota.tasks.runner import execute

MANGO = "https://www.mgtv.com/b/123/456.html"
BAIDU = "https://pan.baidu.com/pfile/video?path=" + quote("/课程/示例.mp4", safe="")
BODY = "1\n00:00:00,200 --> 00:00:01,000\n字幕内容\n\n"
META = {
    "status": "ready",
    "account": "account-a",
    "fsid": "12345",
    "md5": "abc",
    "size": 100,
    "title": "示例.mp4",
    "duration": 2,
}
MANIFEST = (
    '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="中文, AI",LANGUAGE="zh-CN",'
    'AI-SUB=YES,URI="https://example.baidupcs.com/captions.srt?token=private-token"\n'
)


def baidu_stub(monkeypatch, *, metadata=None, manifest=MANIFEST):
    calls = []
    meta = dict(META if metadata is None else metadata)

    def read(self, source, mode):
        calls.append(mode)
        return dict(meta, **({"manifest": manifest} if mode == "captions" else {}))

    monkeypatch.setattr(BaiduProvider, "_read", read)
    monkeypatch.setattr(BaiduProvider, "_download", lambda self, url: BODY)
    return calls


def test_links_are_canonical_and_file_specific():
    mango = recognize("https://w.mgtv.com/h/123/456.html?lang=en")
    assert mango.platform == "mgtv" and mango.id == "456"
    assert mango.canonical_url == MANGO
    a = recognize(BAIDU + "&theme=dark")
    b = recognize(BAIDU)
    assert a.cache_identity == b.cache_identity and a.canonical_url == b.canonical_url
    with pytest.raises(SourceError, match="播放页"):
        recognize("https://pan.baidu.com/s/1Example?pwd=1234")


def test_baidu_browser_change_does_not_invalidate_other_provider_context(settings):
    old_mango = execution_context(settings, "yt-dlp", scope="fixed")
    old_baidu = execution_context(settings, "baidu", scope="fixed")
    settings.baidu.browser = "ego"
    assert execution_context(settings, "yt-dlp", scope="fixed") == old_mango
    assert execution_context(settings, "baidu", scope="fixed") != old_baidu


def test_mango_subtitles_keep_unknown_type_and_do_not_download_audio(settings, monkeypatch):
    calls = []
    info = {"id": "456", "title": "Example", "duration": 2, "subtitles": {"zh_hk": [{"ext": "srt"}]}}

    def run(argv, **kwargs):
        calls.append(argv)
        if "--dump-single-json" in argv:
            return ProcessResult(0, json.dumps(info), "")
        template = argv[argv.index("-o") + 1]
        Path(template.replace("%(ext)s", "zh_hk.srt")).write_text(BODY)
        return ProcessResult(0, "", "")

    monkeypatch.setattr("soota.providers.ytdlp.shutil.which", lambda _: "/test/yt-dlp")
    monkeypatch.setattr("soota.providers.ytdlp.run_process", run)
    result = ingest(settings, MANGO, provider="yt-dlp", transcript=TranscriptMode.CAPTIONS_ONLY, max_cost=0)
    manifest = json.loads(Path(result.data["manifest"]).read_text())
    assert result.ok and manifest["transcript"]["source"] == "unknown"
    assert manifest["transcript"]["language"] == "zh-hk"
    assert len(calls) == 2 and all("--skip-download" in call for call in calls)
    assert "--write-subs" in calls[-1] and "--write-auto-subs" not in calls[-1]


def test_mango_missing_tracks_do_not_start_asr(settings, monkeypatch):
    def run(argv, **kwargs):
        assert "--dump-single-json" in argv
        return ProcessResult(0, json.dumps({"id": "456", "subtitles": {}}), "")

    monkeypatch.setattr("soota.providers.ytdlp.shutil.which", lambda _: "/test/yt-dlp")
    monkeypatch.setattr("soota.providers.ytdlp.run_process", run)
    result = ingest(settings, MANGO, provider="yt-dlp", max_cost=0)
    assert not result.ok and result.data["transcript_status"] == "missing"
    assert result.data["audio_provider"] is None


@pytest.mark.parametrize("url,provider", [(MANGO, "yt-dlp"), (BAIDU, "baidu")])
def test_new_platform_plans_choose_only_caption_route(settings, url, provider):
    spec = prepare_task(settings, url, want="transcript,context", max_cost=0)
    rows = _steps(settings, spec, spec.inputs[0])
    assert len(rows) == 1 and rows[0]["capability"] == "captions"
    assert rows[0]["order"] == [provider]
    spec.transcript_mode = TranscriptMode.ASR
    with pytest.raises(InputError, match="已有字幕"):
        _steps(settings, spec, spec.inputs[0])
    quote = estimate(settings, url, provider=provider, audio_provider="auto")
    assert quote.ok and quote.data["conditional_audio"] is None


def test_baidu_preserves_ai_marker_and_gets_standard_transcript(settings, monkeypatch):
    calls = baidu_stub(monkeypatch)
    result = ingest(settings, BAIDU, provider="baidu", transcript=TranscriptMode.CAPTIONS_ONLY, max_cost=0)
    manifest = json.loads(Path(result.data["manifest"]).read_text())
    assert result.ok and manifest["transcript"]["source"] == "auto"
    assert manifest["transcript"]["language"] == "zh-CN"
    assert manifest["metadata"]["provenance"]["read_existing_only"]
    assert calls == ["inspect", "captions"]
    assert all("private-token" not in file.read_text() for file in settings.cache_dir.rglob("*.json"))
    cached = ingest(settings, BAIDU, provider="baidu", max_cost=0, force=True)
    assert cached.ok and calls == ["inspect", "captions", "inspect"]


def test_baidu_cache_is_partitioned_by_account_file_and_language(settings, monkeypatch):
    calls = baidu_stub(monkeypatch)
    source = recognize(BAIDU)
    client = BaiduProvider(settings)
    item = client.inspect(source)
    ready = client.get_captions(item)
    client.cache_captions(item, ready)
    for key, changed in (("account", "account-b"), ("md5", "changed"), ("size", 200)):
        client.identities[source.cache_identity] = {**META, key: changed}
        cache = client._cache(client.identities[source.cache_identity])
        assert cache.get_json(source, "captions") is None
    client.identities[source.cache_identity] = META
    settings.default_language = "en"
    assert client._cache(META).get_json(source, "captions") is None
    assert calls == ["inspect", "captions"]


def test_baidu_unknown_account_never_authorizes_cache_or_bundle_reuse(settings, monkeypatch):
    baidu_stub(monkeypatch, metadata={**META, "account": None})
    client = BaiduProvider(settings)
    item = client.inspect(recognize(BAIDU))
    assert client._cache(client.identities[item.source.cache_identity]) is None
    assert item.provenance["file_identity"] is None


def test_baidu_does_not_generate_or_asr_when_tracks_are_unavailable(settings, monkeypatch):
    calls = baidu_stub(monkeypatch, manifest="#EXTM3U\n")
    result = ingest(settings, BAIDU, provider="baidu", max_cost=0)
    assert not result.ok and result.data["transcript_status"] == "unknown"
    assert result.data["audio_provider"] is None and calls == ["inspect", "captions"]
    assert not list((settings.cache_dir / "baidu").rglob("captions.json"))


def test_baidu_rejects_account_switch_during_acquisition(settings, monkeypatch):
    baidu_stub(monkeypatch)
    client = BaiduProvider(settings)
    item = client.inspect(recognize(BAIDU))
    monkeypatch.setattr(client, "_read", lambda *_: {**META, "account": "other", "manifest": MANIFEST})
    with pytest.raises(ContractError, match="账号或文件"):
        client.get_captions(item)


def test_unified_baidu_bundle_is_not_reused_after_account_switch(settings, monkeypatch):
    baidu_stub(monkeypatch)
    spec = prepare_task(settings, BAIDU, want="transcript,context", provider="baidu", max_cost=0)
    first = execute(settings, spec)
    assert first.ok
    manifest_path = Path(first.data["items"][0]["bundle"]) / "manifest.json"
    original = manifest_path.read_bytes()
    baidu_stub(monkeypatch, metadata={**META, "account": "different-account"})
    second = execute(settings, prepare_task(settings, BAIDU, want="transcript,context", provider="baidu", max_cost=0))
    assert not second.ok
    assert "账号或文件" in json.dumps(second.data, ensure_ascii=False)
    assert manifest_path.read_bytes() == original


def test_baidu_follows_opencli_disable_and_priority(settings):
    source = recognize(BAIDU)
    assert ordered_names(settings, source, "captions", ["baidu"], max_cost=0) == ["baidu"]
    settings.routing.disabled_providers.add("opencli")
    assert ordered_names(settings, source, "captions", ["baidu"], max_cost=0) == []
    with pytest.raises(InputError):
        BaiduProvider(settings)
    settings.baidu.browser = "ego"
    assert ordered_names(settings, source, "captions", ["baidu"], max_cost=0) == ["baidu"]
    assert BaiduProvider(settings).profile == "ego-default"


def test_manifest_supports_baidu_next_line_uri_and_missing_ai_marker():
    body = '#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="English",LANGUAGE="en"\n'
    tracks = parse_manifest(body + "https://example.baidupcs.com/sub.srt\n")
    assert tracks[0]["kind"] == TranscriptSource.UNKNOWN
    assert parse_manifest(MANIFEST)[0]["name"] == "中文, AI"
    assert parse_manifest(MANIFEST.replace("zh-CN", "中文"))[0]["language"] == "zh"
    with pytest.raises(ContractError):
        parse_manifest(body + "https://127.0.0.1/sub.srt\n")


@pytest.mark.parametrize("redirect", [False, True])
def test_baidu_bounded_download_blocks_external_redirects(settings, monkeypatch, redirect):
    client = BaiduProvider(settings)
    requests = []
    real_client = httpx.Client

    def handler(request):
        requests.append(request)
        if redirect:
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})
        return httpx.Response(200, text=BODY)

    monkeypatch.setattr(
        "soota.providers.browser.httpx.Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    if redirect:
        with pytest.raises(ContractError):
            client._download("https://example.baidupcs.com/sub.srt")
    else:
        assert client._download("https://example.baidupcs.com/sub.srt") == BODY
    assert len(requests) == 1


def test_baidu_download_never_logs_signed_failure_url(settings, monkeypatch):
    client = BaiduProvider(settings)
    real_client = httpx.Client

    def handler(request):
        raise httpx.ReadTimeout("secret-url", request=request)

    monkeypatch.setattr(
        "soota.providers.browser.httpx.Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    with pytest.raises(SourceError) as exc:
        client._download("https://example.baidupcs.com/sub.srt?token=private-token")
    assert "private-token" not in str(exc.value) and "secret-url" not in str(exc.value)


@pytest.mark.parametrize("positional", [True, False])
def test_baidu_browser_session_is_owned_and_cleaned_up(settings, monkeypatch, positional):
    calls = []
    monkeypatch.setattr("soota.providers.browser.preflight", lambda *args: None)
    monkeypatch.setattr("soota.providers.baidu.OpenCLIRuntime.resolve", lambda self: ("/test/opencli", "managed"))

    def run(argv, **kwargs):
        calls.append(argv)
        if "--version" in argv:
            return ProcessResult(0, "1.8.8", "")
        if "--help" in argv:
            return ProcessResult(0, "Usage: opencli browser " + ("<session>" if positional else "[options]"), "")
        if "eval" in argv:
            return ProcessResult(0, json.dumps(META), "")
        return ProcessResult(0, "{}", "")

    monkeypatch.setattr("soota.providers.baidu.run_process", run)
    client = BaiduProvider(settings)
    assert client.inspect(recognize(BAIDU)).title == "示例.mp4"
    browser_calls = calls[2:]
    assert browser_calls[-1][-1] == "close"
    assert all(any(arg.startswith("soota-baidu-") for arg in argv) for argv in browser_calls)
    assert all(("--session" in argv) != positional for argv in browser_calls)


@pytest.mark.parametrize("external", [None, 12])
def test_ego_reads_stderr_and_preserves_callers_space(settings, monkeypatch, external):
    settings.baidu.browser = "ego"
    settings.baidu.ego_space_id = external
    monkeypatch.setattr("soota.providers.baidu.shutil.which", lambda _: "/test/ego-browser")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[-1])
        if "SOOTA_BAIDU_RESULT:" in argv[-1]:
            return ProcessResult(0, "", 'SOOTA_BAIDU_SESSION:{"space_id":12}\nSOOTA_BAIDU_RESULT:' + json.dumps(META))
        return ProcessResult(0, "", "")

    monkeypatch.setattr("soota.providers.baidu.run_process", run)
    item = BaiduProvider(settings).inspect(recognize(BAIDU))
    assert item.title == "示例.mp4"
    assert len(calls) == (1 if external else 2)
    assert ("taskSpace(12)" in calls[0]) == bool(external)
    if not external:
        assert "task.finish" in calls[-1]


def test_failed_ego_read_resumes_same_space_and_does_not_close_it(settings, monkeypatch):
    settings.baidu.browser = "ego"
    monkeypatch.setattr("soota.providers.baidu.shutil.which", lambda _: "/test/ego-browser")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[-1])
        return ProcessResult(1, "", 'SOOTA_BAIDU_SESSION:{"space_id":9}\nuser control')

    monkeypatch.setattr("soota.providers.baidu.run_process", run)
    for _ in range(2):
        with pytest.raises(SourceError) as error:
            BaiduProvider(settings).inspect(recognize(BAIDU))
        assert error.value.details["browser_session"] == {"space_id": 9}
    assert calls[0] == calls[1] and all("task.finish" not in c for c in calls)
