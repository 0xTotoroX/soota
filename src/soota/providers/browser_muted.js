/*
[INPUT]: 本地 OpenCLI SDK、选定上下文和只读字幕脚本。
[OUTPUT]: 导航前已确认原生静音的读取结果；只清理本次创建的标签。
[POS]: 在获取页面租约前静音，覆盖跨域播放器和 WebAudio；不重试换页。
[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
*/
void (async () => {
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const { Page } = await import(request.page_module);
const { sendCommand, sendCommandFull, bindTab } = await import(request.client_module);
const route = { surface: "browser", contextId: request.profile };
const native = (method, args) => sendCommand("chrome-call", {
  ...route, chromeMethod: method, chromeArgs: args,
});
const page = new Page(request.session, undefined, request.profile, "background");
let ownedTab;
let phase = "create_blank";
try {
  const active = await native("tabs.query", [{ active: true, lastFocusedWindow: true }]);
  if (active.length !== 1) throw new Error("tab_window_unconfirmed");
  const blankUrl = "data:text/html,<title>" + request.session + "</title>";
  const blank = await native("tabs.create", [{ windowId: active[0].windowId, url: blankUrl, active: true }]);
  if (!Number.isInteger(blank?.id)) throw new Error("tab_creation_unconfirmed");
  ownedTab = blank.id;
  phase = "mute_blank";
  const muted = await native("tabs.update", [ownedTab, { muted: true }]);
  if (muted?.mutedInfo?.muted !== true) throw new Error("tab_mute_unconfirmed");
  const target = new URL(request.url);
  if (!/^https?:$/.test(target.protocol)) throw new Error("tab_url_invalid");
  let expectedBlank;
  for (let i = 0; i < 30; i++) {
    const current = await native("tabs.get", [ownedTab]);
    if (current.mutedInfo?.muted !== true) throw new Error("tab_mute_changed");
    if (current.url?.startsWith("data:text/html,") && current.url.includes(request.session)) { expectedBlank = current.url; break; }
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  if (!expectedBlank) throw new Error("tab_identity_mismatch");
  phase = "bind_owned";
  await bindTab(request.session, { contextId: request.profile });
  if (await page.evaluate("location.href") !== expectedBlank) throw new Error("tab_identity_mismatch");
  phase = "navigate_muted";
  if (request.capture_pattern && !await page.startNetworkCapture(request.capture_pattern)) throw new Error("tab_capture_unavailable");
  const navigation = await sendCommandFull("navigate", { ...route, session: request.session, url: target.href, timeout: 25 });
  if (navigation.page) page.setActivePage(navigation.page);
  phase = "read";
  let value = await page.evaluate(request.script);
  if (request.capture_pattern) {
    const patterns = request.capture_pattern.split("|").filter(Boolean);
    const responses = (await page.readNetworkCapture()).filter(entry =>
      typeof entry.url === "string" && patterns.some(pattern => entry.url.includes(pattern))
    ).map(entry => {
      const url = new URL(entry.url);
      return {host: url.hostname, path: url.pathname, request_id: url.searchParams.get("tvid"),
        status: entry.responseStatus, body: entry.responsePreview,
        complete: entry.captureComplete === true && entry.responseBodyTruncated !== true};
    });
    value = {page: value, responses};
  }
  if ((await native("tabs.get", [ownedTab]))?.mutedInfo?.muted !== true) throw new Error("tab_mute_changed");
  const output = JSON.stringify({ value, browser_muted: true });
  if (Buffer.byteLength(output) > request.max_bytes) throw new Error("response_limit");
  console.log(output);
} catch (error) {
  console.log(JSON.stringify({ error: {
    code: typeof error?.code === "string" && /^[a-z_]{1,80}$/.test(error.code) ? error.code : "browser_read_failed",
    reason: new Set(["tab_window_unconfirmed", "tab_creation_unconfirmed", "tab_mute_unconfirmed",
      "tab_mute_changed", "tab_url_invalid", "tab_identity_mismatch", "tab_capture_unavailable",
      "response_limit"]).has(error?.message) ? error.message : "read_incomplete",
    phase,
  } }));
  process.exitCode = 1;
} finally {
  await page.closeWindow();
  if (ownedTab !== undefined) {
    try { await native("tabs.remove", [ownedTab]); }
    catch { /* 用户可能已关闭本次临时标签；不操作其他标签。 */ }
  }
}

})();
