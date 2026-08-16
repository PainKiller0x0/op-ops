# VPS 部署提示

仓库中的脚本和 unit 文件可以安全同步到 VPS；`config/*.env.example` 只作模板。

建议流程：

1. 先备份 VPS 上 `/etc/xunlei-*.env` 和 `/etc/smartstrm-playback-health.env`，不要把备份放进 Git。
2. 上传 `scripts/` 到 `/usr/local/sbin/`。
3. 上传 `systemd/` 到 `/etc/systemd/system/`。
4. 对 Python 脚本设置 `0755`，执行 `systemctl daemon-reload`。
5. 先手动运行 token bridge 和 playback health，确认无错误后再重启 timer。

不要用仓库里的空模板覆盖 VPS 上现有的真实环境文件。
