import json
import shutil
import subprocess

import pytest

from soota.providers.opencli_patches import (
    DAEMON_DUPLICATE_CONTEXT,
    DAEMON_DUPLICATE_CONTEXT_ANCHOR,
    YOUTUBE_LIVE_TRACK,
    YOUTUBE_LIVE_TRACK_ANCHOR,
    YOUTUBE_PLAYBACK_MUTE,
    YOUTUBE_PLAYBACK_MUTE_ANCHOR,
    YOUTUBE_SILENT_WATCH,
    YOUTUBE_SILENT_WATCH_ANCHOR,
    YOUTUBE_TIMEDTEXT_FILTERS,
    YOUTUBE_TRACK_FALLBACK_FILTERS,
    apply_managed_fixes,
)

RELATIVE = "node_modules/@jackwener/opencli/clis/youtube/transcript.js"


def fixture_source():
    first, second, third = [old for old, _ in YOUTUBE_TIMEDTEXT_FILTERS]
    return (
        """
const videoId = 'Example0001';
function timedtextUrlMatchesVideo(url) {
    return new URL(url).searchParams.get('v') === videoId;
}
function capture(url) {
    if (!url.includes('/api/timedtext')) return false;
"""
        + first
        + """
    if (!timedtextUrlMatchesVideo(url)) return false;
    return true;
}
function resources(urls) {
    return urls.filter(url => url.includes('/api/timedtext')
"""
        + second
        + """
}
function hook(url) {
    if (!url || !url.includes('/api/timedtext')) return false;
    if (!url.includes('fmt=json3')) return false;
"""
        + third
        + """
    return true;
}
"""
    )


def write_fixture(tmp_path):
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(fixture_source())
    return path


def test_patch_accepts_caption_urls_with_or_without_pot_and_keeps_video_scope(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    path = write_fixture(tmp_path)
    script = tmp_path / "check.mjs"
    checks = """
import assert from 'node:assert/strict';
const valid = 'https://www.youtube.com/api/timedtext?v=Example0001&fmt=json3&lang=zh';
for (const filter of [capture, url => resources([url]).length === 1, hook]) {
    assert.equal(filter(valid), EXPECT_NO_POT);
    assert.equal(filter(valid + '&pot=token'), true);
    assert.equal(filter(valid.replace('Example0001', 'Example0002') + '&pot=token'), false);
    assert.equal(filter(valid.replace('Example0001', 'Example0001suffix')), false);
    assert.equal(filter(valid.replace('json3', 'srv3')), false);
    assert.equal(filter(valid.replace('/api/timedtext', '/watch')), false);
}
"""
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text() + checks.replace("EXPECT_NO_POT", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["soota_modification_license"] == "GPL-3.0-only"
    assert "Copyright 2026 Soota contributors; GPL-3.0-only" in path.read_text()
    assert manifest["patches"] == ["youtube-timedtext-optional-pot"]
    assert manifest["files"][0]["file"] == RELATIVE


def test_patch_is_idempotent(tmp_path):
    path = write_fixture(tmp_path)
    apply_managed_fixes(tmp_path)
    original = path.read_bytes()
    manifest = (tmp_path / "soota-compatibility.json").read_bytes()
    apply_managed_fixes(tmp_path)
    assert path.read_bytes() == original
    assert (tmp_path / "soota-compatibility.json").read_bytes() == manifest


@pytest.mark.parametrize("change", ["drift", "duplicate"])
def test_patch_skips_entire_transcript_when_any_capture_path_does_not_match(tmp_path, change):
    path = write_fixture(tmp_path)
    first = YOUTUBE_TIMEDTEXT_FILTERS[0][0]
    altered = path.read_text().replace(first, "// changed upstream") if change == "drift" else path.read_text() + first
    path.write_text(altered)
    apply_managed_fixes(tmp_path)
    assert path.read_text() == altered
    assert not (tmp_path / "soota-compatibility.json").exists()


def test_live_player_url_before_capture_with_bounded_failure_and_identity_checks(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    source = (
        """
import assert from 'node:assert/strict';
let state;
const location = { origin: 'https://www.youtube.com' };
async function extract() {
    const targetVideoId = 'Example0001';
    const track = state.selected || {languageCode: 'zh', vss_id: '.zh'};
    const player = {getPlayerResponse: () => state.response};
    function timedtextUrlMatchesVideo(url) {
        return new URL(url).searchParams.get('v') === targetVideoId;
    }
    function parseJson3(text) {
        try { return {rows: JSON.parse(text).events}; } catch { return {error: 'invalid JSON3'}; }
    }
    const boundOriginalFetch = async (url, options) => {
        state.requests.push(url);
        assert.equal(new URL(url).searchParams.get('fmt'), 'json3');
        assert.equal(options.credentials, 'include');
        assert.ok(options.signal instanceof AbortSignal);
        if (state.failure) throw new Error(state.failure);
        return {ok: state.ok !== false, text: async () => state.body};
    };
"""
        + YOUTUBE_LIVE_TRACK_ANCHOR
        + """
            state.captureCalls++;
          }
          return null;
        } finally {
          state.cleanupCalls++;
        }
}
function reset() {
    state = {
        response: {videoDetails: {videoId: 'Example0001'}, captions: {
            playerCaptionsTracklistRenderer: {captionTracks: [{
                baseUrl: 'https://www.youtube.com/api/timedtext?v=Example0001&lang=zh',
                languageCode: 'zh', vssId: '.zh',
            }]},
        }},
        body: JSON.stringify({events: [{start: 0, end: 1.5, text: 'Synthetic caption'}]}),
        requests: [], captureCalls: 0, cleanupCalls: 0,
    };
}
reset();
assert.deepEqual(await extract(), EXPECT_SUCCESS ? JSON.parse(state.body).events : null);
assert.equal(state.requests.length, EXPECT_SUCCESS ? 1 : 0);
assert.equal(state.captureCalls, EXPECT_SUCCESS ? 0 : 1);
assert.equal(state.cleanupCalls, 1);
if (EXPECT_SUCCESS) {
    for (const change of [
        () => {state.response.videoDetails.videoId = 'Example0002';},
        () => {state.response.captions.playerCaptionsTracklistRenderer.captionTracks[0].vssId = 'a.zh';},
        () => {state.selected = {languageCode: 'en'};},
        () => {state.response.captions = undefined;},
        ...[
            'https://www.youtube.com/api/timedtext?v=Example0001suffix',
            'https://www.youtube.com/watch?v=Example0001',
            'https://example.org/api/timedtext?v=Example0001',
        ].map(url => () => {state.response.captions.playerCaptionsTracklistRenderer.captionTracks[0].baseUrl = url;}),
    ]) {
        reset(); change();
        assert.equal(await extract(), null);
        assert.equal(state.requests.length, 0);
        assert.equal(state.captureCalls, 1);
        assert.equal(state.cleanupCalls, 1);
    }
    for (const change of [
        () => {state.body = '';},
        () => {state.body = 'malformed';},
        () => {state.body = '{"events":[]}';},
        () => {state.ok = false;},
        () => {state.failure = 'TimeoutError';},
        () => {state.failure = 'NetworkError';},
    ]) {
        reset(); change();
        assert.equal(await extract(), null);
        assert.equal(state.requests.length, 1);
        assert.equal(state.captureCalls, 1);
        assert.equal(state.cleanupCalls, 1);
    }
}
"""
    )
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    script = tmp_path / "live.mjs"
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text().replace("EXPECT_SUCCESS", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    original = path.read_bytes()
    apply_managed_fixes(tmp_path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("count", [0, 2])
def test_live_track_patch_skips_changed_or_ambiguous_upstream(tmp_path, count):
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    source = YOUTUBE_LIVE_TRACK_ANCHOR * count
    path.write_text(source)
    apply_managed_fixes(tmp_path)
    assert path.read_text() == source
    assert not (tmp_path / "soota-compatibility.json").exists()


def test_live_track_upgrade_keeps_existing_patch_and_one_file_hash(tmp_path):
    path = write_fixture(tmp_path)
    apply_managed_fixes(tmp_path)
    path.write_text(path.read_text() + YOUTUBE_LIVE_TRACK_ANCHOR)
    apply_managed_fixes(tmp_path)
    assert YOUTUBE_LIVE_TRACK in path.read_text()
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["patches"] == ["youtube-timedtext-optional-pot", "youtube-live-player-caption-url"]
    assert len(manifest["files"]) == 1


def test_playback_mute_patch_mutes_player_and_media_elements_before_play(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    source = (
        """
import assert from 'node:assert/strict';
const events = [];
const mediaEl = { muted: false };
const document = { querySelectorAll: () => [mediaEl] };
const track = { languageCode: 'zh' };
const player = {
    setOption: () => events.push('setOption'),
    mute: () => events.push('mute'),
    playVideo: () => events.push(mediaEl.muted ? 'playVideo:muted-dom' : 'playVideo:unmuted-dom'),
};
"""
        + YOUTUBE_PLAYBACK_MUTE_ANCHOR
        + """
assert.deepEqual(
    events,
    EXPECT_MUTED ? ['setOption', 'mute', 'playVideo:muted-dom', 'mute'] : ['setOption', 'playVideo:unmuted-dom']
);
"""
    )
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    script = tmp_path / "mute.mjs"
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text().replace("EXPECT_MUTED", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    assert YOUTUBE_PLAYBACK_MUTE in path.read_text()
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["patches"] == ["youtube-mute-playback"]
    before = path.read_bytes()
    apply_managed_fixes(tmp_path)
    assert path.read_bytes() == before


def test_silent_watch_bootstrap_locks_media_mute_before_spa_navigation(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    source = (
        """
import assert from 'node:assert/strict';
const visits = [];
const navEvents = [];
const realStorage = { 'yt-player-volume': '{"data":"{\\"volume\\":90,\\"muted\\":false}"}' };
class FakeStorage {
    getItem(k) { return Object.hasOwn(realStorage, k) ? realStorage[k] : null; }
    setItem(k, v) { realStorage[k] = v; }
}
globalThis.Storage = FakeStorage;
globalThis.localStorage = new FakeStorage();
class FakeMedia {
    constructor() { this._m = false; this._v = 1; }
    get muted() { return this._m; }
    set muted(val) { this._m = val; }
    get volume() { return this._v; }
    set volume(val) { this._v = val; }
    play() { return { muted: this._m, volume: this._v }; }
}
globalThis.HTMLMediaElement = FakeMedia;
const media = new FakeMedia();
const player = {
    getOption: () => true,
    setOption: () => {},
    mute: () => { media.muted = true; },
    getPlayerResponse: () => ({ videoDetails: { videoId: 'oPcMPWpdrlA' } }),
};
const app = { fire: (ev, detail) => navEvents.push({ ev, detail }) };
globalThis.window = globalThis;
globalThis.document = {
    querySelectorAll: () => [media],
    querySelector: (sel) => (sel === 'ytd-app' ? app : null),
    getElementById: (id) => (id === 'movie_player' ? player : null),
};
const unwrapBrowserResult = (v) => v;
const videoId = 'oPcMPWpdrlA';
const watchUrl = 'https://www.youtube.com/watch?v=' + videoId;
const page = {
    goto: async (u) => visits.push(u),
    wait: async () => {},
    evaluate: async (code) => eval(code),
};
async function openWatch() {
"""
        + YOUTUBE_SILENT_WATCH_ANCHOR
        + """
}
await openWatch();
if (EXPECT_SILENT) {
    assert.deepEqual(visits, ['https://www.youtube.com/results?search_query=']);
    assert.equal(navEvents.length, 1);
    assert.equal(navEvents[0].ev, 'yt-navigate');
    assert.equal(navEvents[0].detail.endpoint.watchEndpoint.videoId, 'oPcMPWpdrlA');
    assert.equal(JSON.parse(JSON.parse(localStorage.getItem('yt-player-volume')).data).muted, true);
    localStorage.setItem('yt-player-volume', 'overwrite');
    assert.ok(realStorage['yt-player-volume'].includes('"volume":90'));
    media.muted = false;
    media.volume = 0.85;
    assert.deepEqual(media.play(), { muted: true, volume: 0 });
} else {
    assert.deepEqual(visits, [watchUrl]);
}
clearInterval(window.__sootaMuteTimer);
"""
    )
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    script = tmp_path / "silent_watch.mjs"
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text().replace("EXPECT_SILENT", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    assert YOUTUBE_SILENT_WATCH in path.read_text()
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["patches"] == ["youtube-silent-watch-bootstrap"]


def test_track_fallback_matches_player_and_watch_paths(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    pick_anchor, watch_anchor = [old for old, _ in YOUTUBE_TRACK_FALLBACK_FILTERS]
    source = (
        """
import assert from 'node:assert/strict';
function makePicker(langPref) {
"""
        + pick_anchor
        + """
    return pickTrack;
}
function pickWatch(tracks, langPref) {
    let track = null;
    if (langPref) {
        track = tracks.find(t => t.languageCode === langPref)
            || tracks.find(t => t.languageCode.startsWith(langPref));
    }
"""
        + watch_anchor
        + """
    return track;
}
const enOnly = [{ languageCode: 'en', kind: 'asr' }];
const multi = [{ languageCode: 'ar', kind: 'asr' }, { languageCode: 'en', kind: 'asr' }];
const zhMix = [{ languageCode: 'zh-TW', kind: 'asr' }, { languageCode: 'zh-Hans', kind: '' }];
assert.equal(makePicker('zh')(enOnly)?.languageCode, EXPECT_FALLBACK ? 'en' : undefined);
assert.equal(makePicker('zh')(multi)?.languageCode, EXPECT_FALLBACK ? 'en' : undefined);
assert.equal(makePicker('zh')(zhMix)?.languageCode, EXPECT_FALLBACK ? 'zh-Hans' : 'zh-TW');
assert.equal(pickWatch(multi, 'zh')?.languageCode, EXPECT_FALLBACK ? 'en' : 'ar');
"""
    )
    path = tmp_path / RELATIVE
    path.parent.mkdir(parents=True)
    path.write_text(source)
    script = tmp_path / "track_fallback.mjs"
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text().replace("EXPECT_FALLBACK", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["patches"] == ["youtube-player-track-fallback"]
    altered = tmp_path / "altered" / RELATIVE
    altered.parent.mkdir(parents=True)
    altered.write_text(pick_anchor)
    apply_managed_fixes(tmp_path / "altered")
    assert altered.read_text() == pick_anchor
    assert not (tmp_path / "altered" / "soota-compatibility.json").exists()


def test_daemon_duplicate_context_isolates_open_peer_sockets(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for the managed JavaScript runtime regression")
    daemon_rel = "node_modules/@jackwener/opencli/dist/src/daemon.js"
    source = (
        """
import assert from 'node:assert/strict';
const DEFAULT_CONTEXT_ID = 'default';
const WebSocket = { OPEN: 1, CLOSED: 3 };
const extensionProfiles = new Map();
const pending = new Map();
let commandResultUnknownCount = 0;
const log = { warn: () => {} };
class DaemonCommandFailure extends Error {}
const buildExtensionDisconnectFailure = () => ({
    message: 'dc', errorCode: 'dc', errorHint: '', status: 503, countAsCommandResultUnknown: false,
});
const settlePending = () => {};
"""
        + DAEMON_DUPLICATE_CONTEXT_ANCHOR
        + """
const ws1 = { readyState: 1, closed: false, close() { this.closed = true; this.readyState = 3; } };
const ws2 = { readyState: 1, closed: false, close() { this.closed = true; this.readyState = 3; } };
const c1 = registerExtensionConnection(ws1, '997v7yqw');
const c2 = registerExtensionConnection(ws2, '997v7yqw');
if (EXPECT_ISOLATED) {
    assert.equal(c1.contextId, '997v7yqw');
    assert.equal(c2.contextId, '997v7yqw-dup2');
    assert.equal(ws1.closed, false);
    assert.equal(ws2.closed, false);
    unregisterExtensionConnection(ws1);
    assert.equal(extensionProfiles.get('997v7yqw')?.ws, ws2);
    assert.equal(extensionProfiles.has('997v7yqw-dup2'), false);
} else {
    assert.equal(ws1.closed, true);
}
"""
    )
    path = tmp_path / daemon_rel
    path.parent.mkdir(parents=True)
    path.write_text(source)
    script = tmp_path / "daemon_dup.mjs"
    for patched in (False, True):
        if patched:
            apply_managed_fixes(tmp_path)
        script.write_text(path.read_text().replace("EXPECT_ISOLATED", str(patched).lower()))
        result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
    assert DAEMON_DUPLICATE_CONTEXT in path.read_text()
    manifest = json.loads((tmp_path / "soota-compatibility.json").read_text())
    assert manifest["patches"] == ["daemon-duplicate-context-isolation"]
