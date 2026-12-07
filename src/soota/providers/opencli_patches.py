from __future__ import annotations

import hashlib
import json
from pathlib import Path

from soota.storage.atomic import atomic_write

# Upstream match fragments: Apache-2.0, copyright 2025 jackwener/OpenCLI.
# Soota-authored patch code/additions: Copyright 2026 Soota contributors; GPL-3.0-only.
# Only managed installations are modified; retain their upstream license and notices.
# https://github.com/jackwener/OpenCLI/issues/2487
NAVIGATION = """            result = await sendCommandFull('navigate', {
                url,
                ...this._cmdOpts(),
            });"""
REPLACEMENT = r"""            // Copyright 2026 Soota contributors; GPL-3.0-only.
            // Modified by Soota: supported media adapters use a verified owned tab.
            if (this.surface === 'adapter' && /^https:\/\/(www\.)?(bilibili\.com|youtube\.com)(\/|$)/.test(url)) {
                result = { page: await sootaNavigate(this, url) };
            } else {
                result = await sendCommandFull('navigate', {
                    url,
                    ...this._cmdOpts(),
                });
            }"""
NAVIGATION_HELPER = """// Copyright 2026 Soota contributors; GPL-3.0-only.
// Modified by Soota: avoid Browser Bridge detach/update race for supported media sites.
async function sootaNavigate(page, url) {
    const expected = new URL(url);
    const actual = await page.evaluate('location.href');
    if (actual !== url) {
        const previous = page.getActivePage();
        const target = await page.newTab(url);
        if (!target) throw new Error('Navigation returned no page');
        page.setActivePage(target);
        // Only release the page owned by this adapter session, never user tabs.
        if (previous && previous !== target) await page.closeTab(previous);
    }
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
        const state = await page.evaluate('({ href: location.href, ready: document.readyState })');
        const arrived = new URL(state.href);
        const correctPath = expected.pathname === '/' || arrived.pathname === expected.pathname;
        if (arrived.origin === expected.origin && correctPath && state.ready !== 'loading') {
            return page.getActivePage();
        }
        await new Promise(resolve => setTimeout(resolve, 250));
    }
    throw new Error('Navigation did not reach the requested page');
}
"""


YOUTUBE_TIMEDTEXT_FILTERS = (
    (
        "        if (!url.includes('fmt=json3') || !url.includes('pot='))\n            return false;",
        "        // Copyright 2026 Soota contributors; GPL-3.0-only.\n"
        "        // Modified by Soota: valid JSON3 captions may omit pot.\n"
        "        if (!url.includes('fmt=json3'))\n            return false;",
    ),
    (
        "                        && url.includes('fmt=json3')\n"
        "                        && url.includes('pot=')\n"
        "                        && timedtextUrlMatchesVideo(url));",
        "                        && url.includes('fmt=json3')\n"
        "                        // Copyright 2026 Soota contributors; GPL-3.0-only.\n"
        "                        // Modified by Soota: pot is not required for every caption track.\n"
        "                        && timedtextUrlMatchesVideo(url));",
    ),
    (
        "          if (!url.includes('pot=')) return false;\n"
        "          if (!timedtextUrlMatchesVideo(url)) return false;",
        "          // Copyright 2026 Soota contributors; GPL-3.0-only.\n"
        "          // Modified by Soota: accept captured JSON3 without pot; keep video identity checks.\n"
        "          if (!timedtextUrlMatchesVideo(url)) return false;",
    ),
)

YOUTUBE_LIVE_TRACK_ANCHOR = """        try {
          if (boundOriginalFetch) {"""
YOUTUBE_LIVE_TRACK = """        try {
          // Copyright 2026 Soota contributors; GPL-3.0-only.
          // Modified by Soota: use the loaded player's signed URL before waiting
          // for caption traffic. A separately fetched watch HTML URL may be empty.
          try {
            const response = player.getPlayerResponse?.();
            const tracks = response?.captions?.playerCaptionsTracklistRenderer?.captionTracks;
            const liveTrack = response?.videoDetails?.videoId === targetVideoId
              && Array.isArray(tracks) && tracks.find(candidate => track.vss_id
                ? candidate.vssId === track.vss_id
                : candidate.languageCode === track.languageCode
                  && (candidate.kind || '') === (track.kind || ''));
            if (liveTrack?.baseUrl && boundOriginalFetch) {
              const url = new URL(liveTrack.baseUrl, location.origin);
              if (url.origin === location.origin && url.pathname === '/api/timedtext'
                  && timedtextUrlMatchesVideo(url.href)) {
                url.searchParams.set('fmt', 'json3');
                const resp = await boundOriginalFetch(url.href, {
                  credentials: 'include', signal: AbortSignal.timeout(5000),
                });
                if (resp.ok) {
                  const parsed = parseJson3(await resp.text());
                  if (parsed.rows?.length) return parsed.rows;
                }
              }
            }
          } catch {
            // Token-required tracks and transient failures retain upstream capture.
          }
          if (boundOriginalFetch) {"""

YOUTUBE_PLAYBACK_MUTE_ANCHOR = """          try { player.setOption('captions', 'track', track); } catch {}
          try { player.playVideo?.(); } catch {}"""
YOUTUBE_PLAYBACK_MUTE = """          try { player.setOption('captions', 'track', track); } catch {}
          // Copyright 2026 Soota contributors; GPL-3.0-only.
          // Modified by Soota: mute automation playback before triggering caption traffic.
          try { player.mute?.(); } catch {}
          try {
            document.querySelectorAll?.('video,audio').forEach((media) => { media.muted = true; });
          } catch {}
          try { player.playVideo?.(); } catch {}
          try { player.mute?.(); } catch {}"""

YOUTUBE_SILENT_WATCH_ANCHOR = """        await page.goto(watchUrl, { waitUntil: 'none' });
        await page.wait(3);"""
YOUTUBE_SILENT_WATCH = """        // Copyright 2026 Soota contributors; GPL-3.0-only.
        // Modified by Soota: lock tab media mute before SPA-navigating to watch pages.
        await page.goto('https://www.youtube.com/results?search_query=', { waitUntil: 'none' });
        const sootaSilentNav = unwrapBrowserResult(await page.evaluate(`
      (async () => {
        const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
        const vid = ${JSON.stringify(videoId)};
        const mutedDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'muted');
        const volumeDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'volume');
        const origPlay = HTMLMediaElement.prototype.play;
        const lockMedia = (media) => {
          try { mutedDesc?.set?.call(media, true); } catch {}
          try { volumeDesc?.set?.call(media, 0); } catch {}
        };
        if (!window.__sootaMuteLocked) {
          window.__sootaMuteLocked = true;
          document.querySelectorAll('video,audio').forEach(lockMedia);
          if (mutedDesc?.configurable) {
            Object.defineProperty(HTMLMediaElement.prototype, 'muted', {
              configurable: true,
              get() { return mutedDesc.get.call(this); },
              set() { return mutedDesc.set.call(this, true); },
            });
          }
          if (volumeDesc?.configurable) {
            Object.defineProperty(HTMLMediaElement.prototype, 'volume', {
              configurable: true,
              get() { return volumeDesc.get.call(this); },
              set() { return volumeDesc.set.call(this, 0); },
            });
          }
          HTMLMediaElement.prototype.play = function(...args) {
            lockMedia(this);
            return origPlay.apply(this, args);
          };
          let ytLocalStorage = null;
          try { ytLocalStorage = window.localStorage; } catch {}
          if (ytLocalStorage) {
            const origGetItem = Storage.prototype.getItem;
            const origSetItem = Storage.prototype.setItem;
            Storage.prototype.getItem = function(key) {
              if (this === ytLocalStorage && key === 'yt-player-volume') {
                return JSON.stringify({
                  data: JSON.stringify({ volume: 0, muted: true }),
                  expiration: Date.now() + 2592000000,
                  creation: Date.now(),
                });
              }
              return origGetItem.apply(this, arguments);
            };
            Storage.prototype.setItem = function(key, val) {
              if (this === ytLocalStorage && key === 'yt-player-volume') return;
              return origSetItem.apply(this, arguments);
            };
          }
          window.__sootaMuteTimer = setInterval(() => {
            try {
              document.querySelectorAll('video,audio').forEach(lockMedia);
              document.getElementById('movie_player')?.mute?.();
            } catch {}
          }, 250);
        }
        let app = null;
        for (let i = 0; i < 32; i++) {
          app = document.querySelector('ytd-app');
          if (app) break;
          await sleep(250);
        }
        if (!app) return { spa: false, ready: false };
        const watchPath = '/watch?v=' + encodeURIComponent(vid);
        const endpoint = {
          commandMetadata: {
            webCommandMetadata: { url: watchPath, webPageType: 'WEB_PAGE_TYPE_WATCH', rootVe: 3832 },
          },
          watchEndpoint: { videoId: vid },
        };
        try {
          if (typeof document.createElement === 'function' && typeof app.appendChild === 'function') {
            const link = document.createElement('a');
            link.href = watchPath;
            link.className = 'yt-simple-endpoint';
            link.data = endpoint;
            app.appendChild(link);
            link.click?.();
            link.remove?.();
          }
        } catch {}
        try { app.fire?.('yt-navigate', { endpoint }); } catch {}
        for (let i = 0; i < 32; i++) {
          await sleep(250);
          document.querySelectorAll('video,audio').forEach(lockMedia);
          const playerEl = document.getElementById('movie_player');
          try { playerEl?.mute?.(); } catch {}
          if (playerEl?.getOption && playerEl?.setOption
              && playerEl?.getPlayerResponse?.()?.videoDetails?.videoId === vid) {
            return { spa: true, ready: true };
          }
        }
        return { spa: true, ready: false };
      })()
    `));
        if (!sootaSilentNav?.ready) {
            await page.goto(watchUrl, { waitUntil: 'none' });
            await page.evaluate(`(() => {
              document.querySelectorAll('video,audio').forEach(m => {
                try { m.muted = true; m.volume = 0; m.pause?.(); } catch {}
              });
              try { const p = document.getElementById('movie_player'); p?.mute?.(); p?.pauseVideo?.(); } catch {}
            })()`);
            await page.wait(2);
        }"""

YOUTUBE_TRACK_FALLBACK_FILTERS = (
    (
        """        function pickTrack(tracklist) {
          if (!Array.isArray(tracklist) || tracklist.length === 0) return null;
          if (langPref) {
            return tracklist.find(t => t.languageCode === langPref)
              || tracklist.find(t => t.languageCode?.startsWith(langPref));
          }
          return tracklist.find(t => t.languageCode === 'en' && t.kind !== 'asr')
            || tracklist.find(t => t.languageCode === 'en')
            || tracklist.find(t => t.kind !== 'asr')
            || tracklist[0];
        }""",
        """        // Copyright 2026 Soota contributors; GPL-3.0-only.
        // Modified by Soota: fall back to available tracks when requested language is absent.
        function pickTrack(tracklist) {
          if (!Array.isArray(tracklist) || tracklist.length === 0) return null;
          if (langPref) {
            const matched = tracklist.find(t => t.languageCode === langPref && t.kind !== 'asr')
              || tracklist.find(t => t.languageCode === langPref)
              || tracklist.find(t => t.languageCode?.startsWith(langPref) && t.kind !== 'asr')
              || tracklist.find(t => t.languageCode?.startsWith(langPref));
            if (matched) return matched;
          }
          return tracklist.find(t => t.languageCode === 'en' && t.kind !== 'asr')
            || tracklist.find(t => t.languageCode === 'en')
            || tracklist.find(t => t.kind !== 'asr')
            || tracklist[0];
        }""",
    ),
    (
        """        if (!track) {
          track = tracks.find(t => t.kind !== 'asr') || tracks[0];
        }""",
        """        if (!track) {
          // Copyright 2026 Soota contributors; GPL-3.0-only.
          // Modified by Soota: prefer English fallback before first auto track.
          track = tracks.find(t => t.languageCode === 'en' && t.kind !== 'asr')
            || tracks.find(t => t.languageCode === 'en')
            || tracks.find(t => t.kind !== 'asr')
            || tracks[0];
        }""",
    ),
)

DAEMON_DUPLICATE_CONTEXT_ANCHOR = """function registerExtensionConnection(ws, rawContextId) {
    const contextId = typeof rawContextId === 'string' && rawContextId.trim()
        ? rawContextId.trim()
        : DEFAULT_CONTEXT_ID;
    const previous = extensionProfiles.get(contextId);
    if (previous && previous.ws !== ws) {
        previous.ws.close();
    }
    const existing = [...extensionProfiles.entries()].find(([, entry]) => entry.ws === ws);
    if (existing && existing[0] !== contextId)
        extensionProfiles.delete(existing[0]);
    const current = extensionProfiles.get(contextId);
    const connection = {
        contextId,
        ws,
        extensionVersion: current?.ws === ws ? current.extensionVersion : null,
        extensionCompatRange: current?.ws === ws ? current.extensionCompatRange : null,
        lastSeenAt: Date.now(),
    };
    extensionProfiles.set(contextId, connection);
    return connection;
}
function unregisterExtensionConnection(ws) {
    for (const [contextId, connection] of extensionProfiles.entries()) {
        if (connection.ws !== ws)
            continue;
        extensionProfiles.delete(contextId);
        for (const [id, p] of pending) {
            if (p.contextId !== contextId)
                continue;
            const failure = buildExtensionDisconnectFailure({
                contextId,
                action: p.action,
                dispatched: p.dispatched,
            });
            if (failure.countAsCommandResultUnknown) {
                commandResultUnknownCount++;
                log.warn(`[daemon] Command result unknown after \
extension disconnect (id=${id}, action=${p.action}, context=${contextId})`);
            }
            settlePending(id, p, { error: new DaemonCommandFailure(\
failure.message, failure.errorCode, failure.errorHint, failure.status) });
        }
    }
}"""

DAEMON_DUPLICATE_CONTEXT = """function registerExtensionConnection(ws, rawContextId) {
    // Copyright 2026 Soota contributors; GPL-3.0-only.
    // Modified by Soota: isolate concurrent browsers sharing a cloned contextId
    // instead of closing the active peer socket and causing a reconnect storm.
    const baseContextId = typeof rawContextId === 'string' && rawContextId.trim()
        ? rawContextId.trim()
        : DEFAULT_CONTEXT_ID;
    const existing = [...extensionProfiles.entries()].find(([, entry]) => entry.ws === ws);
    let contextId = existing && (existing[0] === baseContextId || existing[0].startsWith(`${baseContextId}-dup`))
        ? existing[0]
        : baseContextId;
    const previous = extensionProfiles.get(contextId);
    if (previous && previous.ws !== ws) {
        if (previous.ws.readyState === WebSocket.OPEN) {
            let dup = 2;
            while (true) {
                const candidate = `${baseContextId}-dup${dup}`;
                const holder = extensionProfiles.get(candidate);
                if (!holder || holder.ws === ws || holder.ws.readyState !== WebSocket.OPEN) {
                    if (holder && holder.ws !== ws)
                        holder.ws.close();
                    contextId = candidate;
                    break;
                }
                dup++;
            }
        }
        else {
            previous.ws.close();
        }
    }
    if (existing && existing[0] !== contextId)
        extensionProfiles.delete(existing[0]);
    const current = extensionProfiles.get(contextId);
    const connection = {
        contextId,
        ws,
        extensionVersion: current?.ws === ws ? current.extensionVersion : null,
        extensionCompatRange: current?.ws === ws ? current.extensionCompatRange : null,
        lastSeenAt: Date.now(),
    };
    extensionProfiles.set(contextId, connection);
    return connection;
}
function unregisterExtensionConnection(ws) {
    for (const [contextId, connection] of extensionProfiles.entries()) {
        if (connection.ws !== ws)
            continue;
        extensionProfiles.delete(contextId);
        for (const [id, p] of pending) {
            if (p.contextId !== contextId)
                continue;
            const failure = buildExtensionDisconnectFailure({
                contextId,
                action: p.action,
                dispatched: p.dispatched,
            });
            if (failure.countAsCommandResultUnknown) {
                commandResultUnknownCount++;
                log.warn(`[daemon] Command result unknown after \
extension disconnect (id=${id}, action=${p.action}, context=${contextId})`);
            }
            settlePending(id, p, { error: new DaemonCommandFailure(\
failure.message, failure.errorCode, failure.errorHint, failure.status) });
        }
        if (!contextId.includes('-dup')) {
            const standby = [...extensionProfiles.entries()].find(
                ([k, v]) => k.startsWith(`${contextId}-dup`) && v.ws.readyState === WebSocket.OPEN,
            );
            if (standby) {
                extensionProfiles.delete(standby[0]);
                standby[1].contextId = contextId;
                extensionProfiles.set(contextId, standby[1]);
            }
        }
    }
}"""

# Adapted from OpenCLI PRs #2446 and #2563 (Apache-2.0).
# Keep filter application/settling intact; only disambiguate the same logical chip.
XIAOHONGSHU_FILTER_SOURCES = [
    "https://github.com/jackwener/OpenCLI/issues/2445",
    "https://github.com/jackwener/OpenCLI/pull/2446",
    "https://github.com/jackwener/OpenCLI/pull/2563",
]
XIAOHONGSHU_FILTERS = (
    (
        """        const visible = (element) => {
          if (!element) return false;
          const rect = element.getBoundingClientRect();
          const style = getComputedStyle(element);
          return rect.width > 0 && rect.height > 0 &&
            style.display !== 'none' && style.visibility !== 'hidden';
        };""",
        """        // Copyright 2026 Soota contributors; GPL-3.0-only.
        // Modified by Soota; adapted from OpenCLI #2563 (Apache-2.0).
        const visible = (element) => {
          if (!element) return false;
          const rect = element.getBoundingClientRect();
          const style = getComputedStyle(element);
          if (element.closest('[data-hp-kind], [aria-hidden="true"]')) return false;
          return rect.width > 0 && rect.height > 0 &&
            style.display !== 'none' && style.visibility !== 'hidden' &&
            Number(style.opacity) > 0.01 && style.pointerEvents !== 'none';
        };""",
    ),
    (
        """          if (options.length !== 1) {
            return { status: 'layout', detail: options.length ? 'ambiguous_option' : 'option_not_found' };
          }
          return { status: 'ok', option: options[0] };""",
        """          // Copyright 2026 Soota contributors; GPL-3.0-only.
          // Modified by Soota; adapted from OpenCLI #2446 (Apache-2.0).
          if (options.length !== 1) {
            const first = options[0];
            const rect = first?.getBoundingClientRect();
            const keys = ['left', 'top', 'width', 'height'];
            const sameOption = rect && keys.every(key => Number.isFinite(rect[key])) &&
              options.every(option => {
                const other = option.getBoundingClientRect();
                return keys.every(key => other[key] === rect[key]) &&
                  option.classList.contains('active') === first.classList.contains('active');
              });
            if (!sameOption) {
              return { status: 'layout', detail: options.length ? 'ambiguous_option' : 'option_not_found' };
            }
          }
          return { status: 'ok', option: options[0] };""",
    ),
)


def _patch_xiaohongshu_filters(install: Path) -> str | None:
    relative = "node_modules/@jackwener/opencli/clis/xiaohongshu/search.js"
    path = install / relative
    if not path.is_file():
        return None
    original = path.read_text(encoding="utf-8")
    if original.count("function buildApplySearchFiltersJs(requestedFilters) {") != 1:
        return None
    if all(original.count(new) == 1 and old not in original for old, new in XIAOHONGSHU_FILTERS):
        return relative
    if not all(original.count(old) == 1 and new not in original for old, new in XIAOHONGSHU_FILTERS):
        return None
    for old, new in XIAOHONGSHU_FILTERS:
        original = original.replace(old, new, 1)
    atomic_write(path, original)
    return relative


def _patch_fragments(install: Path, relative: str, pairs: tuple[tuple[str, str], ...]) -> str | None:
    path = install / relative
    if not path.is_file():
        return None
    original = path.read_text(encoding="utf-8")
    if all(original.count(new) == 1 for _, new in pairs):
        return relative
    if not all(original.count(old) == 1 and new not in original for old, new in pairs):
        return None
    for old, new in pairs:
        original = original.replace(old, new, 1)
    atomic_write(path, original)
    return relative


def _patch_youtube_live_track(install: Path) -> str | None:
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/clis/youtube/transcript.js",
        ((YOUTUBE_LIVE_TRACK_ANCHOR, YOUTUBE_LIVE_TRACK),),
    )


def _patch_youtube_mute(install: Path) -> str | None:
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/clis/youtube/transcript.js",
        ((YOUTUBE_PLAYBACK_MUTE_ANCHOR, YOUTUBE_PLAYBACK_MUTE),),
    )


def _patch_youtube_silent_watch(install: Path) -> str | None:
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/clis/youtube/transcript.js",
        ((YOUTUBE_SILENT_WATCH_ANCHOR, YOUTUBE_SILENT_WATCH),),
    )


def _patch_youtube_track_fallback(install: Path) -> str | None:
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/clis/youtube/transcript.js",
        YOUTUBE_TRACK_FALLBACK_FILTERS,
    )


def _patch_daemon_duplicate_context(install: Path) -> str | None:
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/dist/src/daemon.js",
        ((DAEMON_DUPLICATE_CONTEXT_ANCHOR, DAEMON_DUPLICATE_CONTEXT),),
    )


def _patch_youtube(install: Path) -> str | None:
    # Patch the three known capture paths together. Do not guess when upstream drifts.
    return _patch_fragments(
        install,
        "node_modules/@jackwener/opencli/clis/youtube/transcript.js",
        YOUTUBE_TIMEDTEXT_FILTERS,
    )


def _patch_navigation(install: Path) -> str | None:
    relative = "node_modules/@jackwener/opencli/dist/src/browser/page.js"
    path = install / relative
    if not path.is_file():
        return None
    original = path.read_text(encoding="utf-8")
    if REPLACEMENT not in original:
        # Two matching calls exist: first navigation and stale-target recovery.
        # Replace only the first, scoped to the known Page.goto implementation.
        if "    async goto(url, options) {\n        let result;\n        try {\n" + NAVIGATION not in original:
            return None
        original = original.replace(NAVIGATION, REPLACEMENT, 1)
    if NAVIGATION_HELPER not in original:
        original += "\n" + NAVIGATION_HELPER
    atomic_write(path, original)
    return relative


def apply_managed_fixes(install: Path) -> None:
    applied = {
        name: relative
        for name, relative in (
            ("media-owned-tab-navigation", _patch_navigation(install)),
            ("youtube-timedtext-optional-pot", _patch_youtube(install)),
            ("youtube-live-player-caption-url", _patch_youtube_live_track(install)),
            ("youtube-mute-playback", _patch_youtube_mute(install)),
            ("youtube-silent-watch-bootstrap", _patch_youtube_silent_watch(install)),
            ("youtube-player-track-fallback", _patch_youtube_track_fallback(install)),
            ("daemon-duplicate-context-isolation", _patch_daemon_duplicate_context(install)),
            ("xiaohongshu-search-filter-options", _patch_xiaohongshu_filters(install)),
        )
        if relative is not None
    }
    if not applied:
        return
    atomic_write(
        install / "soota-compatibility.json",
        json.dumps(
            {
                "patch": next(iter(applied)),
                "patches": list(applied),
                "modified_by": "Soota",
                "soota_modification_license": "GPL-3.0-only",
                "upstream_sources": {"xiaohongshu-search-filter-options": XIAOHONGSHU_FILTER_SOURCES}
                if "xiaohongshu-search-filter-options" in applied
                else {},
                "files": [
                    {"file": relative, "sha256": hashlib.sha256((install / relative).read_bytes()).hexdigest()}
                    for relative in dict.fromkeys(applied.values())
                ],
            },
            indent=2,
        )
        + "\n",
    )
