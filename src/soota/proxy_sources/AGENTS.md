# proxy_sources/

> L2 | 父级: ../../../AGENTS.md

- `__init__.py`：只读节点目录与选中节点引用，供 CLI 和 GUI 共用。
- `shadowrocket.py`：有界 NSKeyedArchiver 解析与 macOS 节点目录读取，不写原应用。
- `formats.py`：节点协议与前置链转换，不猜测未支持的传输参数。
- `network.py`：macOS 物理接口和 DHCP DNS 定位，拒绝 TUN 与 Fake-IP 回退。
- `singbox.py`：任务内独立内核和认证回环入口，配置只经 stdin，退出时清理进程。

不切换系统代理、TUN、原应用选中节点或配置。不将密码、订阅 URL、完整节点或内核原始日志返回 GUI/回执；个人数据不进入仓库。无法独立连接时停止，不降级到共享入口。

[PROTOCOL]: 变更时更新此头部，然后检查 AGENTS.md
