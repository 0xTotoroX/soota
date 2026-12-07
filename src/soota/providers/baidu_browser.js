/*
[INPUT]: 目标播放页、读取阶段与大小上限；使用页面现有登录态。
[OUTPUT]: 文件身份或原始字幕清单；不创建字幕任务、不改会员信息。
[POS]: BaiduProvider 的只读浏览器采集脚本，原始正文转换留给共享层。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
*/
(async () => {
  const input = __SOOTA_REQUEST__;
  const expected = new URL(input.url);
  const path = expected.searchParams.get("path");
  const here = new URL(location.href);
  if (here.hostname !== "pan.baidu.com" || here.pathname !== "/pfile/video" ||
      here.searchParams.get("path") !== path) {
    return { status: "unknown", reason: "playback_page_mismatch" };
  }
  // 只暂停本次新建的采集标签页，避免后台持续播放。
  for (const video of document.querySelectorAll("video")) video.pause();
  const read = async (url) => {
    const response = await fetch(url, { credentials: "same-origin", signal: AbortSignal.timeout(10000) });
    if (!response.ok) return { error: "http_" + response.status };
    const reader = response.body?.getReader();
    if (!reader) return { error: "empty_response" };
    const parts = [];
    let size = 0;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > input.max_bytes) { await reader.cancel(); return { error: "response_limit" }; }
      parts.push(value);
    }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const part of parts) { bytes.set(part, offset); offset += part.byteLength; }
    return { body: new TextDecoder("utf-8", { fatal: true }).decode(bytes) };
  };
  const local = (name) => {
    try { return typeof window.locals?.get === "function" ? window.locals.get(name) : window.locals?.[name]; }
    catch { return undefined; }
  };
  // 新播放页的登录上下文可能晚于 load 事件初始化。
  const accountDeadline = Date.now() + 5000;
  while (local("uk") == null && Date.now() < accountDeadline) {
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  const query = new URLSearchParams({ target: JSON.stringify([path]), dlink: "0", extra: "1" });
  const token = local("bdstoken");
  if (typeof token === "string" && token) query.set("bdstoken", token);
  const metadata = await read("/api/filemetas?" + query);
  if (metadata.error) return { status: "unknown", reason: metadata.error };
  let parsed;
  try { parsed = JSON.parse(metadata.body); }
  catch { return { status: "unknown", reason: "metadata_not_json" }; }
  if (parsed.errno === -6 || parsed.errno === -9) return { status: "auth", reason: "login_or_access_required" };
  if (parsed.errno !== 0 || !Array.isArray(parsed.info) || parsed.info.length !== 1) {
    return { status: "unknown", reason: "file_metadata_unavailable" };
  }
  const file = parsed.info[0];
  if (file.isdir || !file.fs_id || (file.path && file.path !== path)) {
    return { status: "unknown", reason: "file_identity_mismatch" };
  }
  const account = local("uk");
  const video = document.querySelector("video");
  const result = {
    status: "ready", path, fsid: String(file.fs_id), md5: file.md5 || null, size: file.size,
    account: account == null ? null : String(account), title: file.server_filename,
    duration: Number.isFinite(video?.duration) ? video.duration : null,
  };
  if (input.mode === "inspect") return result;
  let stream;
  const deadline = Date.now() + 12000;
  while (!stream && Date.now() < deadline) {
    for (const entry of performance.getEntriesByType("resource")) {
      let url;
      try { url = new URL(entry.name, location.href); } catch { continue; }
      if (url.origin === location.origin && url.pathname === "/api/streaming" &&
          url.searchParams.get("path") === path) stream = url;
    }
    if (!stream) await new Promise(resolve => setTimeout(resolve, 250));
  }
  if (!stream) {
    return { ...result, status: "unknown", reason: "subtitle_request_not_observed" };
  }
  // 保留真实播放器的账号参数，只将正常读取请求的类型切换为字幕清单。
  stream.searchParams.set("type", "M3U8_SUBTITLE_SRT");
  const manifest = await read(stream.href);
  if (manifest.error) return { ...result, status: "unknown", reason: manifest.error };
  if (!manifest.body.trimStart().startsWith("#EXTM3U")) {
    return { ...result, status: "unknown", reason: "subtitle_manifest_unavailable" };
  }
  return { ...result, manifest: manifest.body };
})()
