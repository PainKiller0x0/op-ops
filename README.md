# op-ops

PainKiller 自用的 OpenList / SmartStrm 运维工具集。

这个仓库保存的是围绕上游服务编写的自动化运维代码，不包含任何真实账号密码、Cookie、OAuth token、API key 或通知机器人密钥。

## 当前组件

| 组件 | 作用 |
| --- | --- |
| `xunlei-auth-relay.py` | 将本机回环 OAuth 回调安全转发到 VPS 上的 SmartStrm |
| `xunlei-auto-auth.py` | 检查迅雷授权状态，在确认失效时触发授权恢复流程 |
| `xunlei-token-bridge.py` | 在 OpenList 与 SmartStrm 之间同步会轮换的迅雷令牌，并在空闲时刷新服务 |
| `smartstrm-trigger.py` | 接收 OpenList-Ani 下载完成/令牌恢复事件，合并短时间内的重复通知并触发 SmartStrm 扫描 |
| `smartstrm-playback-health.py` | 定期抽样检查 STRM 播放链路，识别异常文件并尝试恢复 |

配套的 systemd service/timer 文件位于 `systemd/`，非敏感配置模板位于 `config/`。

## 运行关系

```text
OpenList 迅雷驱动 ──┐
                   ├─ xunlei-token-bridge ── SmartStrm
SmartStrm OAuth ───┘
        │
        └─ smartstrm-playback-health（定期抽样检查）
```

OpenList 的持久化令牌是同步链路的主要存储来源。令牌文件只应放在 VPS 的 `/etc/` 下，不要提交到 Git。

下载完成后的即时刷新链路为：

```text
OpenList-Ani ── download.completed ──> smartstrm-trigger ── webhook ──> SmartStrm
```

`smartstrm-trigger` 只监听本机回环地址，Webhook 地址和令牌放在 VPS 的
`/etc/smartstrm-trigger.env`，不会写入仓库。迅雷令牌恢复后，令牌桥还会发送一次
`reconcile` 事件，补扫迅雷番和电视剧目录；定时扫描仍作为兜底。

## 部署

首次部署前准备：

1. VPS 已安装 Python 3、PyYAML、Playwright（自动授权守护需要）。
2. VPS 已运行 OpenList、SmartStrm，且服务名称与 `systemd/` 中一致。
3. 根据模板在 VPS 创建：
   - `/etc/xunlei-token-bridge.env`
   - `/etc/xunlei-auto-auth.env`
   - `/etc/smartstrm-playback-health.env`
   - `/etc/smartstrm-trigger.env`
4. 将 `scripts/` 下脚本复制到 `/usr/local/sbin/`，权限设为 `0755`。
5. 将 `systemd/` 下 unit 文件复制到 `/etc/systemd/system/`，执行 daemon-reload 后启用需要的 timer/service。

示例配置只包含路径、扫描范围和超时，不包含真实凭据。部署时请从 `.example` 复制后在服务器上填写。

## 安全边界

- 不提交真实的 `access_token`、`refresh_token`、Cookie、OpenList 管理令牌、QQ 机器人密钥、TMDB key 或密码。
- 不把运行状态文件、日志、授权回调 URL 或带查询参数的链接提交到仓库。
- 授权回调中的查询字符串不得写入日志。
- 修改令牌同步逻辑后，先在空闲播放状态下验证，再观察 OpenList、SmartStrm 和健康检查日志。

## 维护原则

上游 SmartStrm、OpenList 和 Jellyfin-rs 的代码不放在这里；本仓库只维护部署胶水和故障自愈逻辑。涉及上游行为变化时，应先更新兼容性检查，再修改恢复动作。
