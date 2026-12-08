---
name: qqbot-release
description: 灵眸 QQ 群机器人（本仓库 qqbot-agent）打包发布上线的标准流程：盘点线上版本和待发布内容，（按需）审查合并 PR，落实各 PR 的「发布时要做的事」（.env、群内设置、面板菜单），用 scripts/deploy.sh 出包发布，日志验收、群内人工验收、回滚和汇报。用户说「发布 / 上线 / 部署 / 发版 / 合并 PR 后上线 / 回滚 / 改线上 .env / 同步面板菜单 / 线上跑的是哪个版本」时使用。
---

# 灵眸 QQ 机器人：发布上线

机器人的效果由四样东西决定，**只有代码跟着镜像走**；`.env`、QQ 平台和群内设置、指令面板要按这次发布的内容逐项落实，漏了就是「代码合了、功能没上线」（见 `AGENTS.md` 第一节、`deploy/发布检查清单.md`）。

脚本都在 `.claude/skills/qqbot-release/scripts/`，下文简写 `S/`。服务器地址、端口、部署目录、私钥都从仓库根目录的 `.deploy.env` 读（不进仓库），密钥只在服务器上用、不经过本机。

## 红线（每一步都适用）

- **不在输出、提交、PR、issue 里写密钥**（AppSecret、API key）、真实 openid、关键词、服务器地址。仓库是公开的。
- **这些先问人，再动手**：合并 PR（用户只说「发布」时不要顺手合）、改线上 `.env`、回滚、同步面板菜单。用户已经明确说了的，照做并汇报。
- **openid 只从这台服务器的日志取**，每个机器人看到的 openid 都不一样，不能抄别处、不能猜（第 3 步）。拿不准该填哪个，停下来问。
- **一键公告不在生产环境确认发送**：它会发到所有正式群（#44）。生产环境只验证到预览和「取消」。
- 同一个 AppID 同一时间只能跑一份；不要在服务器上改 `data/` 里的受管文件；让 `.env` 生效用 `docker compose up -d`，`restart` 不会重读 `.env`。
- 远端命令不要读本地 stdin（`ssh ... </dev/null`，#33）。

## 前提（第一次用要准备）

| 项 | 怎么确认 |
|---|---|
| 服务器 SSH 公钥已授权 | `S/status.sh` 能打印线上版本；不行就找负责人把你的公钥加到服务器 |
| `.deploy.env` | 仓库根目录，照 `deploy/.deploy.env.example` 填 `DEPLOY_HOST`、`DEPLOY_DIR` 等，向负责人要 |
| `gh` 已登录 | `gh auth status` |
| Docker Desktop + buildx，能构建 linux/arm64 | `docker buildx ls` 有 linux/arm64；磁盘留 15 GB |
| 本机走代理时 | 先跑一次 `S/prefetch_base.sh`，避免构建时拉 Docker Hub token 报 EOF |

本机通常没有 Hermes，跑不了插件测试：测试一律用 `S/test_in_image.sh` 在镜像里跑。

## 流程

| # | 步骤 | 命令 | 判据 |
|---|---|---|---|
| 1 | 盘点 | `S/status.sh` | 知道线上版本、待合并 PR、待发布提交和它们的「发布时要做的事」 |
| 2 | 审查合并 PR（按需） | 见 [references/merge-prs.md](references/merge-prs.md) | PR 都合进 main，镜像里测试全过 |
| 3 | 落实发布事项 | `S/set_env.sh`、`S/sync_menus.sh` | 每条「发布时要做的事」都有着落 |
| 4 | 群内设置 | `S/group_state.sh` | 每个群：管理员、主动发言 True、入群接口正常 |
| 5 | 出包发布 | `scripts/deploy.sh --dry-run` → `scripts/deploy.sh` | 打印 `synced=1 adapter=1 ready=1`、`发布成功` |
| 6 | 日志验收 | `S/verify.sh` | 没有 ✗ |
| 7 | 群内人工验收 | 列给人测 | 人回报结果 |
| 8 | 汇报 | 见下文模板 | |

### 1. 盘点

`S/status.sh`（只读）。线上已经是 `origin/main` 且没有待合并 PR 时，**不要重新发布**（只会重启机器人），直接告诉用户没有新内容。

### 2. 审查合并 PR

只在用户要求时做。步骤、冲突处理、并行审查见 [references/merge-prs.md](references/merge-prs.md)。

### 3. 落实「发布时要做的事」

`status.sh` 末尾列出了线上版本之后每个 PR 的这一节，逐条归类处理：

- **`.env` 变量**：值向负责人要（openid 按下面的方法取）。改之前把要改的 key 和值的来源告诉用户，确认后用 `S/set_env.sh KEY VALUE`（密钥用 `S/set_env.sh KEY -` 从标准输入读）。脚本会先备份、再改、打印打码后的 diff；开放审批的群不在 `QQBOT_GROUP_OPENIDS` 里会告警（容器会拒绝启动）。不用单独重启，第 5 步发布会重建容器。
- **取 openid**（让人先在群里 @ 机器人一次、群主私聊机器人一句）：在服务器部署目录
  `docker compose exec -T lingmou-qqbot grep -hE "dropped by group ACL|Bot added to group|inbound message: platform=qqbot|Review button click refused" /opt/data/logs/agent.log | tail -20`
  群 openid 看 `group_openid=`；群主 openid 看 `Review button click refused ... operator=` 或群主私聊那条 `inbound message: user=`。
- **QQ 平台设置**：agent 做不了，列给人做，等人确认。分清两处：
  - q.qq.com 上（按机器人）：IP 白名单、私聊开关、「移除群成员」开关。
  - **每个群里**（群管理员：群管理 → 群成员中点机器人头像进入资料页 → 右上角设置）：机器人主动在群聊内发言、可获取的群聊消息范围。机器人设成群管理员也在群里做。
- **面板菜单**：`config/qq_menus.yaml` 或面板相关代码变了才要。先切到最新 `origin/main`，`S/sync_menus.sh` 看差异，问过人后 `S/sync_menus.sh --apply`，最后一行应是「和线上一致，不用改」。PUT 菜单每分钟限 5 次，别连着跑。
- **人工验收项**：记下来，第 7 步用。

### 4. 群内设置

`S/group_state.sh`（只读）。有「不是群管理员」「没开主动发言」「入群申请接口不可用」时，交给人在群里改，改完再跑一次。「消息范围不是全部消息」只是提示（没有连续对话）。

### 5. 出包发布

```bash
git switch main && git pull --ff-only        # deploy.sh 只发布已提交的干净 HEAD
scripts/deploy.sh --dry-run                  # SSH、架构、本地状态预检，不改任何东西
scripts/deploy.sh                            # 构建 → 镜像里测试 + 冒烟 → 上传约 1 GB → 远端备份 data/、改 IMAGE_TAG、重建容器 → 验收
```

成功时依次能看到 `[remote] 停机并备份 data/`、`[remote] 更新 .env 中的 IMAGE_TAG=...`、`[remote] 检查结果：synced=1 adapter=1 ready=1`、`[deploy] 发布成功`，以及上一版本、数据备份路径和回滚命令（记下来写进汇报）。失败了先看 [references/pitfalls.md](references/pitfalls.md)；构建或测试阶段失败时服务器没被改动。

### 6. 日志验收

`S/verify.sh`（只读）。核对 `.env` 的 `IMAGE_TAG` 和运行中的镜像都是目标版本，启动钩子行、`Using user plugin adapter`、`config loaded (active=True, groups=N …)`、`Ready, session_id=`，并汇总本次启动后的告警。注意：清单里那条 `docker compose logs | grep` 搜不到插件日志，这几行只在 `agent.log` 里，以 `verify.sh` 为准。

### 7. 群内人工验收

把 `deploy/发布检查清单.md` 第四节里**和这次发布相关的条目**，加上第 3 步记下的 PR 验收项，列给人测，收回结果。agent 能做的是在人测的同时看日志核对（例如 `approved by open group`、`Owner review button`、`Welcome with buttons sent`）。

### 8. 汇报

```
线上：<IMAGE_TAG>（commit <短 hash>），上一版本 <tag>
本次包含：#PR 标题（每行一个）
.env 改动：<key>（备份 backups/.env.bak.<时间>）/ 无
平台与群内设置：已由 <谁> 确认 / 待做：…
面板菜单：已同步 / 不需要
验收：verify.sh 通过；日志关键行 …；人工验收 <结果或待测项>
数据备份：<路径>；回滚：scripts/deploy.sh --rollback <上一版本>
```

## 回滚

先问人。`scripts/deploy.sh --rollback <上一版本 IMAGE_TAG>`（服务器上 `docker image ls lingmou-qqbot` 能看到可用版本），然后 `S/verify.sh <上一版本>`。只有 `qq-<commit>` 不同的版本之间可以直接回滚；Hermes 版本号（前半段）不同时，先停机用发布前的 `backups/data-*.tar.gz` 恢复 `data/`，见 `deploy/部署说明.md`「回滚」。

## 脚本

| 脚本 | 作用 | 改东西吗 |
|---|---|---|
| `status.sh` | 本地、待合并 PR、线上版本、待发布提交和发布事项 | 否 |
| `pr_conflicts.sh [PR...]` | PR 单独和两两合并是否冲突（临时 worktree） | 否 |
| `test_in_image.sh [REF\|--worktree]` | 镜像 test 阶段跑全部单测 | 否 |
| `prefetch_base.sh` | 按 digest 预拉基础镜像（代理环境） | 本地镜像 |
| `set_env.sh KEY VALUE\|-` / `--unset KEY` | 改线上 `.env`，先备份 | **线上 .env** |
| `group_state.sh` | 各群机器人身份和群内设置 | 否 |
| `sync_menus.sh [--apply]` | 同步指令面板和私聊菜单 | `--apply` 改 QQ 平台 |
| `verify.sh [TAG]` | 发布后日志验收 | 否 |
