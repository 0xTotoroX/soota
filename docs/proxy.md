# 本机采集的代理出口

`soota proxy` 为 yt-dlp 的元数据、字幕、音频和页面媒体下载选择出口，也覆盖经该 Provider 执行的目录与账号证据。支持带端口的 HTTP、HTTPS、SOCKS5/SOCKS5h URL 及 URL 内认证，特殊字符须做 URL 编码。

节点由用户提供。OpenCLI 沿用浏览器网络设置，第三方 API 的远端出口由服务商控制，直接 HTTP 正文、图片和媒体直链仍沿用现有网络设置。

## 手动选择

与 LoreLab 配套使用时，可在 GUI 的“采集与费用 → 代理出口”添加、编辑、启停节点，选择默认/平台节点和手动/自动方式，统一点击“保存配置”。已保存认证不回显；留空保留原认证，清除认证须显式选择。GUI 与 CLI 读取同一私有配置，保留请求间隔、冷却和尝试上限；环境覆盖时配置只读。

通过私有方式将代理 URL 放入环境变量，再运行：

```sh
soota proxy add node-a --url-env PROXY_A_URL --json
soota proxy use node-a --json
soota proxy list --json
soota proxy use node-a --platform youtube --json
soota proxy use direct --platform bilibili --json
```

节点名使用字母、数字、下划线或连字符。同名 `add` 更新原节点，不同名称不能登记相同 URL。平台未单独选择时沿用默认节点。

`system` 沿用 yt-dlp 的环境/系统代理；`direct` 显式传入空代理。VPN/TUN 接管流量时，应用层 `direct` 仍可能经隧道出站。

## 从本机代理软件读取独立节点

macOS 可在 GUI 点击“读取本机代理软件节点”，搜索并勾选 Shadowrocket 节点，点击“加入所选节点”。再将其设为默认或平台节点，选择手动/自动方式并保存。自动切换需要至少两个已启用的独立节点；只添加到列表不会替换当前默认节点。

这与 `127.0.0.1:1082` 等共享监听入口不同：Soota 只读本机节点归档，用已安装的 sing-box 创建本次调用专用的认证回环代理，绑定物理网卡和 DHCP DNS，不改系统代理、TUN、原应用的选中节点或路由模式。原应用仍控制其他应用的节点。自动切换从独立节点开始时，只尝试其他独立节点，不退回共享入口。

Soota 设置只保存节点 ID、显示名称及启用状态，运行时重新读取最新参数，认证配置仅经 stdin 传给内核，不落盘、不回显。节点被移除或归档格式改变时会明确报错。当前支持可转换的 Trojan、Shadowsocks、Hysteria2、VLESS Reality/Vision 和 TUIC 参数，以及可核实的前置链；不支持的传输会禁用，不能把“参数受支持”当作连通测试通过。

CLI 使用相同目录与配置：

```sh
soota proxy discover --json
soota proxy import NODE_ID --json
soota proxy use sr-NODE_ID --json
```

需要本机 sing-box（实测版本 1.14）；可用 `SOOTA_SING_BOX_BINARY` 指定位置。macOS 会检查常用 Homebrew 安装路径。未找到物理网络/DNS 时停止，不改走 TUN；非 DHCP 网络可用 `SOOTA_PROXY_INTERFACE`（物理 `enN`）和 `SOOTA_PROXY_DNS`（真实 IPv4）显式指定。`SOOTA_SHADOWROCKET_ARCHIVE` 可指定已有节点归档路径，默认只读原应用组目录。

## 自动切换与节流

至少添加两个确有不同出口的节点，再显式启用：

```sh
soota proxy add node-b --url-env PROXY_B_URL --json
soota proxy policy --auto-failover --attempts 3 --cooldown 600 --interval 2 --json
```

- 默认手动模式。自动模式只选择已登记节点，不自动回退到未选中的 `direct` 或 `system`。
- 同平台 yt-dlp 调用跨 worker/进程串行，前次完成至下次开始默认间隔 2 秒；下载器另设 `--sleep-requests 0.75`、`--sleep-subtitles 5`。YouTube/B 站状态隔离。
- 明确的 HTTP 429、B 站 HTTP 412/已识别风险代码，以及已识别的代理连接失败触发冷却。默认 600 秒，每次最多尝试 3 个不同节点；这些是可调策略，不代表平台限额。
- 成功的备用节点保持使用。手动选择或修改策略后重新按当前选择开始，已有冷却保留。
- 登录、验证码、会员/私有内容、普通 401/403、无字幕、普通超时和未知错误不自动换节点。独立节点额外将连接中断、拒绝及已识别连接超时作为代理不可用处理，证书验证失败仍停止。绑定的签名媒体清单不在其他 IP 自动重放。
- 全部节点冷却时立即停止，返回 `proxy_attempts`、`retry_after_seconds`，稍后续跑原任务；成功产物与预算保留。

`soota proxy policy --manual --json` 关闭自动切换。环境覆盖 `SOOTA_PROXY_URL` 独占节点选择、禁用自动切换，不回退文件节点。空值/无效值报错；覆盖生效时禁止修改文件配置，移除变量后恢复原配置。

## 本机代理软件

可以登记软件已提供的本地监听地址。若一个端口只转发到软件当前选中节点，Soota 仍只有一个候选出口；在软件内手动换节点后，后续请求使用新出口。多个 URL 是否对应不同 IP，仍需核实。

自动换到不同出口需要分别绑定节点的独立监听地址或多个独立代理 URL。本实现不调用软件控制接口、不修改其全局节点、不导入订阅或部署代理内核。

## 状态与验证

配置在实际 `SOOTA_CONFIG_DIR` 下的 `credentials/proxies.json`，原子写入使用私有文件权限；锁与持久冷却在实际 `SOOTA_DATA_DIR` 下的 `proxy/`。文件损坏时停止，不重置或静默直连。

`proxy list` 只显示别名、协议、选择和冷却，不输出地址或凭据。请求回执 `note` 只记录 `proxy:节点别名`。URL 经 stdin 传给 yt-dlp，不进入进程参数或共享产物。

本机 HTTP 代理集成测试覆盖真实 yt-dlp、认证和 429 后切换；单元测试覆盖冷却、平台隔离、有界重试、手动模式、非网络错误与线程互斥。独立节点测试覆盖真实 sing-box 的认证回环连接、取消后的进程清理，以及合成归档、TLS/前置链保全、物理网络隔离和独立候选池切换。尚未据此验证所有外部协议组合或平台长期稳定性。单个视频/出口查询成功只证明当次请求可用，不能保证消除账号、Cookie 或行为限制。
