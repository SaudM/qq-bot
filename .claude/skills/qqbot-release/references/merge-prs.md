# 审查并合并待发布的 PR

只在用户要求「审查 / 合并 PR 后上线」时做。用户只说「发布」时，有待合并的 PR 就列出来问要不要合，不要自己合。

## 1. 看清楚每个 PR

```bash
gh pr list --state open
gh pr view N                                     # 正文，特别是「发布时要做的事」
git diff origin/main...origin/<分支> --stat
git diff origin/main...origin/<分支>             # 代码
```

每个 PR 至少确认：

- 不配新变量时，行为和现在一样（线上通常先不配）；
- 配置错误时容器拒绝启动（退出码 78，中文提示），而不是带着错的配置上线；
- 日志里不出现密钥、原文、完整的敏感信息；
- 动到「群主才能做」的操作（审批、踢人、公告）时，权限核对在调接口之前；
- 测试覆盖了 PR 正文声称的行为；
- 「发布时要做的事」写全了（`.env`、平台设置、面板菜单、人工验收）。

PR 多、改动大时，可以给每个 PR 起一个只读的审查子代理并行审查（告诉它：只读、不推送、不在 GitHub 评论；本机没有 Hermes，内置 QQ 适配器的源码在镜像 `nousresearch/hermes-agent@<Dockerfile 里的 digest>` 的 `/opt/hermes/plugins/platforms/qqbot/`，用 `--network none` 读）。**子代理报的问题要自己回到代码里核实**再下结论。

审出阻塞问题（安全、数据、会误伤正式群）时：告诉用户，问是在 PR 上补修复再合、还是先不合。

## 2. 检查冲突

```bash
S=.claude/skills/qqbot-release/scripts
$S/pr_conflicts.sh            # 每个 PR 单独合、两两一起合，是否冲突
```

能直接合的先合；冲突的按下一节处理。合并顺序：先合能直接合的，再一个个处理冲突的，每合一个都要重新判断后面的。

## 3. 解决冲突（在 PR 分支上合入 main，不改写历史）

```bash
git fetch origin
git worktree add -B <分支> /tmp/wt-<N> origin/<分支>
cd /tmp/wt-<N> && git merge --no-edit origin/main
git -c core.quotePath=false diff --name-only --diff-filter=U    # 冲突文件
```

- 两边都是在同一位置**各自新增**一段（新的类、新的测试、新的清单条目）：保留两边。清单条目要重新编号，并检查别处有没有引用「第 N 条」。
- 两边都改了同一个函数（例如私聊入口 `_handle_c2c_message`）：按语义合并，想清楚执行顺序（例如：群主审批指令 → 公告确认 → 附加知识库片段 → 交给模型），不要只是拼起来。
- 合完验证：和 main 相比，合并结果多出来的改动应该正好是这个 PR 原本的改动
  `diff <(git diff <merge-base> origin/<分支> -- 文件 | grep '^[+-]' | sort) <(git diff origin/main -- 文件 | grep '^[+-]' | sort)`
- 跑测试：`$S/test_in_image.sh --worktree`（在 `/tmp/wt-<N>` 里执行），全部通过才提交。
- `git commit --no-edit && git push origin HEAD:<分支>`，等 `gh pr view N --json mergeable` 变成 `MERGEABLE`。
- 用完 `git worktree remove /tmp/wt-<N>`。

在别人的 PR 分支上补了提交（解冲突、修问题），合并前在 PR 下留言说明改了什么、怎么验证的。

## 4. 合并

```bash
gh pr merge N --merge        # 仓库用 merge commit，不用 squash / rebase
git switch main && git pull --ff-only
```

全部合完后：`$S/status.sh` 确认没有剩下的 PR，再回到 SKILL.md 第 3 步。
