# 给 AI agent 的说明

这个仓库是灵眸 QQ 群机器人「灵眸小助手」（Hermes Agent + 群管理插件 + Docker 发布包）。你可能是来**打包部署**的，也可能是来**改代码**的，两种情况都先读完这份。

## 一、打包部署：让服务器上的效果和负责人验收过的一样

机器人的效果由四样东西决定，**只有第 1 样跟着代码走**：

| | 内容 | 在哪 | 谁来做 |
|---|---|---|---|
| 1 | 插件代码、人设、欢迎语和按钮、追问规则、面板指令对照 | 镜像（仓库） | 出包就带上 |
| 2 | AppID 和密钥、群 openid、开放审批的群、负责人群（选填）、群主 openid、订单号规则（选填）、拒绝名单、`LLM_*`、`LMU_KB_*`（知识库，选填） | 服务器部署目录的 `.env` | 部署方 |
| 3 | IP 白名单、私聊开关、「移除群成员」 | QQ 开放平台网页（q.qq.com） | 有后台权限的人，**agent 做不了** |
| 3′ | 机器人是群管理员、主动在群聊内发言、消息范围、群里的「移除群成员」 | **每个群里单独设**（群成员里点机器人头像 → 资料页右上角设置），不在 q.qq.com | 群主或群管理员，**agent 做不了**；机器人启动时会自检并私聊提醒群主（#42） |
| 4 | 指令面板、私聊底部菜单 | QQ 平台上，按机器人存 | 用这个机器人的凭据跑 `scripts/sync_qq_menus.py` |

2、3、3′、4 漏了，就会「代码合了、功能没上线」。逐项核对的依据是 **[deploy/发布检查清单.md](deploy/发布检查清单.md)**。

### 按顺序做，每步把结果贴回给人

用 Claude Code 的话，直接说「发布上线」：项目 skill [`.claude/skills/qqbot-release/`](.claude/skills/qqbot-release/SKILL.md) 按下面的流程走，并提供只读盘点、改线上 `.env`（先备份）、群内设置检查、面板同步、日志验收的脚本。不用 Claude Code 的，照 skill 的 SKILL.md 手工做也一样。

1. **读文档**：`README.md`、`deploy/发布检查清单.md`。
2. **出包发布**：拉取最新的 `main`，用 `scripts/deploy.sh`（或 `scripts/release.sh` 加部署说明里的步骤）发布。发布后确认 `.env` 里的 `IMAGE_TAG` 对应这次的提交。
3. **核对 `.env`**（清单第二节）：
   - `QQBOT_OWNER_OPENID`、`QQBOT_GROUP_OPENIDS`、`QQ_ALLOWED_USERS`、`QQBOT_HOME_CHANNEL` 必须是**这台服务器上这个机器人**看到的 openid。QQ 给每个机器人分配的 openid 都不一样，不能抄别的机器人的值，也不能抄负责人本机的值。
   - 群主收不到审批通知，或者点审批按钮后提示无权限、没有审批，就是群主 openid 不对。审批按钮本身谁都能点（`permission.type = 2`，见 #31），由插件核对点按钮的人是不是 `QQBOT_OWNER_OPENID`，不是就拒绝并记日志。查：
     ```bash
     docker compose logs --since 24h | grep -E "Review button click refused|Owner review button|inbound message"
     ```
     有 `Review button click refused: ... operator=XXXX` 的，把 `QQBOT_OWNER_OPENID` 改成 `XXXX`；没有的，从群主私聊或 @ 机器人那条 `inbound message: user=...` 里取。改完 `docker compose up -d`。
   - 服务器走代理（设了 `HTTP_PROXY` / `HTTPS_PROXY`）时加 `NO_PROXY=.qq.com`。
4. **QQ 上的设置**（清单第一节，分 q.qq.com 和每个群里两部分）：你做不了，把要设的几项列出来交给人，等人确认设好了再往下。发布后看启动日志的 `Self-check` 一行，确认每个群都正常。
5. **同步指令面板和私聊菜单**（清单第三节），用这个机器人的凭据：
   ```bash
   python3 scripts/sync_qq_menus.py --env <服务器上的 .env> --dry-run
   python3 scripts/sync_qq_menus.py --env <服务器上的 .env>
   python3 scripts/sync_qq_menus.py --env <服务器上的 .env> --dry-run   # 应该显示「和线上一致，不用改」
   ```
6. **发布后验收**（清单第四节）：贴出下面这条命令的输出，再把清单里的群内测试列给人测，收回结果。
   ```bash
   docker compose exec -T lingmou-qqbot grep -E 'Using user plugin adapter|QQ group admin: config loaded|Ready, session_id|message setting|Self-check' /opt/data/logs/agent.log | tail -20
   ```
   这几行只写在 `data/logs/agent.log`，`docker compose logs` 里搜不到。用 skill 的话跑 `.claude/skills/qqbot-release/scripts/verify.sh`。

### 负责人本地验收时的配置（照这个对齐）

| 项 | 本地的值 |
|---|---|
| QQ 消息范围 | **获取群内全部消息**（开启连续对话和群聊上下文；设成「仅@机器人的消息」也能用，只是每次都要 @） |
| 机器人在群里 | 群管理员；「主动在群聊内发言」打开 |
| IP 白名单 | 关闭 |
| 「移除群成员」 | q.qq.com 上机器人的开关、群主在群设置 → 机器人里的开关，两处都打开（#7 的踢人按钮要用） |
| 按钮 / Markdown | 能发（发不了按钮时，插件会去掉按钮重发同一条消息，仍是 Markdown，日志里有 `sending without buttons`；Markdown 本身发不出去时没有兜底） |
| `QQ_ALLOW_ALL_USERS` | `true` |
| `NO_PROXY` | `.qq.com`（本机走代理） |
| 指令面板 / 私聊菜单 | 已同步：群面板按群分（#45），售前群 `group-presale`、售后群 `group-aftersale` 各 6 项；私聊菜单 3 项（官方文档 / 官方网址 / 官方社区） |
| 负责人群 `QQBOT_ADMIN_GROUP_OPENID`（#62） | 选填；本机验收时用测试 2 群当负责人群，线上要不要配、配哪个群由负责人定 |
| 订单号规则、拒绝名单、开放审批的群 | 拒绝名单和开放审批的群向机器人负责人要，不在仓库里（开放审批的群填 `QQBOT_OPEN_GROUP_OPENIDS`，见 #37）；订单号规则（#64）本机用默认值（`sub2_`、30 天），`QQBOT_APPROVE_KEYWORDS` 已废弃 |
| 高频问题周报 `question_digest`（#89） | 打开，打码后保留 30 天。本机验收时可临时把 `min_count` 调成 1，验完恢复 3 |
| 私聊回访 `wakeup_followup`（#48） | 仓库模板里默认关；负责人本机验收时打开过（`delay_hours` 调小测完即关），要不要在线上打开由负责人定 |
| 知识库检索 `LMU_KB_*` | 负责人本机已开启（`search_test`，1 个知识库）；apikey 和知识库 ID 向负责人要，不在仓库里 |

**本地还有、`main` 里没有的功能**：目前没有，负责人本机跑的就是 `main`。以后再有，写在这里。

### 规则

- 不在输出、日志、提交、PR 里写 AppSecret、API key 等密钥。`.env` 不进仓库。
- 拿不准的（比如该填哪个 openid、某项设置要不要改）停下来问人，不要猜。
- 同一个机器人（同一个 AppID）同一时间只能跑一份，启动前确认没有别的实例在跑。

## 二、改代码

- 开工前先 `git fetch`，从最新的 `origin/main` 切分支（一个 issue 一个分支），提 PR 到 `main`，不直接推 `main`。
- PR 正文按 `.github/pull_request_template.md` 写，尤其是「发布时要做的事」：有没有新的 `.env` 变量、要不要改 QQ 开放平台、要不要重新同步面板菜单、要人工验收什么。新增了这类事项，同时更新 `deploy/发布检查清单.md` 和本文的「本地验收时的配置」。
- 推送、提 PR 之前，先把 `origin/main` 的最新提交合进自己的功能分支，冲突在功能分支上解决，解决完重跑测试。不要把功能分支合进本地 `main`：本地 `main` 只用 `git merge --ff-only origin/main` 跟远端，自己不在上面提交，这样它永远不会和远端分叉。几个 PR 改同一批文件时先定合并顺序，前一个合进 `main` 后，后一个再更新一次分支。
- PR 合并后：本地 `main` 快进到 `origin/main`，跑一遍测试，删掉已合并的本地分支。负责人本机的插件（`~/.hermes/plugins/platforms/qqbot/`）也重新装成 `main` 的 `plugin/` 再重启，因为审查的人可能在 GitHub 上加了提交、解决了冲突，不重装的话本机跑的就和 `main` 对不上（12-08 出现过一次）。
- 测试一律用假值，不写真实的群号、openid、关键词、密钥。
- 跑测试：本机用 Hermes 的 Python 跑 `python -m pytest -q plugin/tests docker/tests`（插件依赖 Hermes 的模块）；出包时 `scripts/release.sh` 会在镜像里再跑一遍。
- 插件只复写内置 QQ 适配器的最小钩子，不整段拷贝内置代码。
- 仓库是公开的：PR、issue、提交说明里不写服务器地址、部署用户名和目录、openid、群名、关键词。`main` 有分支保护，合并要过 `.github/CODEOWNERS` 里负责人的审核；改 `.claude/`、`scripts/`、`deploy/`、`docker/`、`Dockerfile` 的 PR 要特别看清楚，发布时这些脚本带着生产权限执行。
