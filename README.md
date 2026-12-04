# PyMonitor Tech

科技风轻量网站监控面板，适合 Pxxl Python Web Service。

## 功能
- HTTP / HTTPS / TCP / Ping 检测
- 默认每 60 秒检测一次
- 每次离线、恢复上线均写入 incidents 事件表
- 记录离线开始时间、恢复时间、故障持续秒数和故障原因
- 检测历史、响应时间、Telegram 状态告警
- 管理员登录、修改密码、公开状态页
- SQLite 持久化

## Pxxl 部署建议
- Runtime: Python
- Install command: `pip install -r requirements.txt`
- Start command: `gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT app:app`
- Port: 使用平台提供的 `$PORT`
- 建议创建 Volume 并挂载到 `/data`
- 环境变量 `DATA_DIR=/data`
- 建议设置 `SECRET_KEY`、`ADMIN_USER`、`ADMIN_PASSWORD`
- 可选 Telegram: `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`

## 注意
1. 必须使用单 worker，避免多个进程重复执行监控任务。
2. SQLite 文件默认位于 `./data/pymonitor.db`；生产环境建议把 `DATA_DIR` 指向 Pxxl Volume 挂载目录。
3. 首次管理员默认账号 `admin`，密码 `ChangeMe123!`。首次启动后请立即在设置页修改。
4. 监控周期最低 30 秒，默认 60 秒。Ping 检测要求运行环境提供 ping 命令和 ICMP 权限。
5. 离线事件在首次检测到故障时创建；恢复检测成功时写入恢复时间和持续时长。检测间隔意味着记录时间是发现故障的时间，不一定是故障真实发生的精确时刻。
