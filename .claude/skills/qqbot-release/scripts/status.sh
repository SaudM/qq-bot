#!/usr/bin/env bash
# 发布前的只读盘点：本地仓库、待合并 PR、线上版本、线上版本之后合进 main 的 PR 和它们的「发布时要做的事」。
#   .claude/skills/qqbot-release/scripts/status.sh
# 不改任何东西。
source "$(dirname "$0")/lib.sh"
cd "$ROOT"

info "== 本地仓库"
git fetch -q origin --prune
printf '  当前分支：%s  %s\n' "$(git rev-parse --abbrev-ref HEAD)" "$(git status -sb | head -1)"
[ -z "$(git status --porcelain)" ] || echo "  注意：工作区有未提交的改动（deploy.sh 只发布已提交的干净 HEAD）"
echo "  origin/main：$(git log -1 --format='%h %s' origin/main)"

info "== 待合并的 PR"
gh pr list --state open --json number,title,headRefName,author,mergeable,isDraft \
    -q '.[] | "  #\(.number) \(.title)  [\(.headRefName)] by \(.author.login) mergeable=\(.mergeable) draft=\(.isDraft)"' \
    | sed '/^$/d' | grep . || echo "  （没有）"

info "== 线上（$DEPLOY_HOST:${DEPLOY_DIR}）"
remote_out="$(remote_bash '
cd "$DEPLOY_DIR"
echo "ENV_TAG=$(sed -n "s/^IMAGE_TAG=//p" .env | tail -1)"
echo "RUNNING=$(docker inspect -f "{{.Config.Image}} {{.State.Status}} restarts={{.RestartCount}} started={{.State.StartedAt}}" lingmou-qqbot 2>/dev/null || echo "没有 lingmou-qqbot 容器")"
echo "IMAGES=$(docker image ls lingmou-qqbot --format "{{.Tag}}" | tr "\n" " ")"
echo "BACKUPS=$(ls -1t backups/data-*.tar.gz 2>/dev/null | head -1)"
')" || die "SSH 连不上 ${DEPLOY_HOST}（要先把你的公钥加到服务器，见 SKILL.md 的「前提」）"
env_tag="$(printf '%s\n' "$remote_out" | sed -n 's/^ENV_TAG=//p')"
printf '%s\n' "$remote_out" | sed -e 's/^ENV_TAG=/  .env 的 IMAGE_TAG：/' -e 's/^RUNNING=/  运行中的容器：    /' \
    -e 's/^IMAGES=/  服务器上的镜像：  /' -e 's/^BACKUPS=/  最近的数据备份：  /'

deployed="${env_tag##*-qq-}"
if [ -z "$deployed" ] || ! git cat-file -e "${deployed}^{commit}" 2>/dev/null; then
    info "线上版本 $env_tag 对应的提交在本地找不到，没法比较"; exit 0
fi
if [ "$(git rev-parse "$deployed")" = "$(git rev-parse origin/main)" ]; then
    info "== 线上已经是 origin/main（${deployed}），没有要发布的新提交"; exit 0
fi
git merge-base --is-ancestor "$deployed" origin/main || info "注意：线上提交 $deployed 不在 origin/main 上"

info "== 线上版本之后合进 main 的提交"
git log --oneline "$deployed..origin/main" | sed 's/^/  /'

info "== 这些 PR 的「发布时要做的事」（逐条落实，见 SKILL.md 第 3 步）"
prs="$(git log --merges --format='%s' "$deployed..origin/main" | sed -n 's/^Merge pull request #\([0-9]*\).*/\1/p' | sort -n | uniq)"
[ -n "$prs" ] || echo "  （没有 PR 合并提交）"
for n in $prs; do
    echo "  ---- PR #$n $(gh pr view "$n" --json title -q .title)"
    gh pr view "$n" --json body -q .body | awk '/^## *发布时要做的事/{p=1; next} /^## /{p=0} p' \
        | grep -v '^[[:space:]]*$' | grep -v 'Generated with' | sed 's/^/    /'
done
