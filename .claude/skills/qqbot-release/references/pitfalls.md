# 踩过的坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 构建时 `failed to fetch oauth token: Post "https://auth.docker.io/token": EOF`，`[release] ERROR: test 阶段失败` | 本机走代理，buildx 拿 Docker Hub token 失败；`docker pull` 走 Docker Desktop 代理却能通 | `S/prefetch_base.sh` 按 digest 预拉基础镜像，再重跑 `scripts/deploy.sh`。这时服务器没被改动 |
| `deploy.sh` 报「发布成功」，但线上还是旧镜像 | 旧版 `deploy.sh` 的远端脚本被 `docker compose exec` 吞了 stdin（#33，PR #35 已修） | 用最新 main 的脚本；`S/verify.sh` 会核对运行中的镜像 |
| 清单里的 `docker compose logs \| grep 'Using user plugin adapter\|…'` 什么都搜不到 | 这几行只写进 `data/logs/agent.log`，不在容器标准输出 | 用 `S/verify.sh` |
| 新群里 @ 机器人没反应，日志 `Group @-message dropped by group ACL ... group_openid=…` | 这个群没写进 `QQBOT_GROUP_OPENIDS` | 用日志里的 `group_openid` 加进去（`S/set_env.sh`），发布或 `docker compose up -d` |
| `Join request sync failed ... [400] 机器人不是群管理员` | 群主还没把机器人设成管理员，或刚设还没生效 | 群主在群里设置；`S/group_state.sh` 看「入群申请接口」变成正常 |
| 欢迎语 / 公告 `[400] 主动消息失败, 无权限` | 这个群没开「机器人主动在群聊内发言」（**每个群单独设**，不在 q.qq.com） | 群管理员：群管理 → 群成员中点机器人头像进入资料页 → 右上角设置。错过的欢迎语不会补发 |
| 群主点审批按钮提示无权限 / 没反应，日志 `Review button click refused ... operator=XXXX` | `QQBOT_OWNER_OPENID` 不是这个机器人看到的群主 openid | 改成日志里的 `operator=` 值 |
| 售前群申请没有自动通过 | `QQBOT_OPEN_GROUP_OPENIDS` 没配；或群在 QQ 里设成了「允许任何人加入」（申请不经过机器人） | 配上开放审批的群；群的加群方式保持「需要审核」 |
| 容器反复 `Restarting`，日志 `[lingmou-render] 错误：…`，退出码 78 | `.env` 缺必填项或填错（开放审批的群不在群列表里、`LMU_KB_*` 只填了一部分等） | 按日志里的中文提示改 `.env`，`docker compose up -d` |
| 改了 `.env` 不生效 | 用了 `docker compose restart`；或 `data/.env` 里有同名变量（优先级更高） | 用 `docker compose up -d`；不要在 `data/.env` 里写这些变量 |
| 日志里不时有 `WebSocket closed: code=4009 reason=Session timed out` | QQ 定期断开会话，适配器会自动 Resume | 正常，不用处理 |
| macOS 上自己写的 bash 脚本报 `xxx: unbound variable`，变量名后面跟着乱码 | 系统自带 bash 3.2 会把紧跟在变量名后的中文字符当成变量名的一部分 | 写成 `${VAR}（…）`；也不要用 `declare -A` |
| `qqbot@…: Permission denied (publickey)` | 2026-12-09 起机器人改在独立用户 `qqbot` 的 rootless Docker 里跑，要用 `qqbot` 登录，你的公钥还没加 | 找负责人把公钥加到 `qqbot` 的 `~/.ssh/authorized_keys`；`.deploy.env` 改成 `DEPLOY_HOST=qqbot@<服务器>`、`DEPLOY_DIR=/home/qqbot/qqbot-agent` |
| 用 `work` 登录后 `.env` 读不了（Permission denied）、`docker ps` 里没有 `lingmou-qqbot` | 同上：部署目录归 `qqbot`，容器在 `qqbot` 的 rootless Docker 里，系统 Docker 看不到。`/home/work/qqbot-agent` 现在只是指向 `/home/qqbot/qqbot-agent` 的链接 | 改用 `qqbot` 登录，不要用系统 Docker 或 sudo 去动它 |
| 以 `qqbot` 手工 SSH 上去，`docker` 报 `permission denied ... /var/run/docker.sock` | 非交互 SSH 不读 `~/.bashrc` 里的 `DOCKER_HOST`，连到了系统 Docker | `export DOCKER_HOST=unix:///run/user/$(id -u)/docker.sock`（skill 脚本和 `deploy.sh` 会自动设） |
| 宿主机上 `data/` 属于 175535 | rootless Docker 把容器里的 UID 10000 映射成宿主机 165536+9999 | 正常；看里面的文件用 `docker compose exec`，不要 chown |
| 启动日志提醒 `QQBOT_APPROVE_KEYWORDS 已经不用了` | #64 起售后群按订单号日期审批 | 先别删：回滚到 #64 之前的版本还要它。稳定后再删 |
| 售后群的申请都转给群主了 | 订单号超过 30 天、前缀不是 `QQBOT_ORDER_PREFIX`（默认 `sub2_`），或格式不对（前缀 + 8 位日期 + 8 位字母数字） | 正常的话由群主审批；前缀不对就改 `.env` |
| 面板同步中途失败，群里输入框 @机器人 没有面板 | `sync_qq_menus.py` 先删旧面板再建新的 | 再跑一次 `S/sync_menus.sh --apply` |
| `verify.sh` 里自检有 `!` | 群里机器人不是管理员（`not_admin`）、没开主动发言（`no_proactive`）或查不到状态（`lookup_failed`） | 交给群主在群里改：群成员里点机器人头像 → 资料页右上角设置；改完群主私聊发「自检」 |
