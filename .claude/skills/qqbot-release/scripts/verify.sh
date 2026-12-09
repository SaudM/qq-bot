#!/usr/bin/env bash
# 发布后验收（只读）：.env 的 IMAGE_TAG、运行中的镜像是否都是目标版本，启动日志和 agent.log 里本次启动后的关键行。
#   .claude/skills/qqbot-release/scripts/verify.sh [目标 IMAGE_TAG]    # 不给就用 origin/main 对应的版本
# 注意：Using user plugin adapter / config loaded / Ready 这几行只写在 data/logs/agent.log，
# 清单里那条 `docker compose logs | grep` 搜不到，所以这里读 agent.log。
source "$(dirname "$0")/lib.sh"
cd "$ROOT"

want="${1:-}"
if [ -z "$want" ]; then
    git fetch -q origin
    hermes="$(sed -n 's/^ARG HERMES_VERSION=//p' Dockerfile | head -1)"
    want="${hermes}-qq-$(git rev-parse --short=7 origin/main)"
fi
info "目标版本：$want"

remote_bash '
cd "$DEPLOY_DIR"; want="$1"; fail=0
env_tag="$(sed -n "s/^IMAGE_TAG=//p" .env | tail -1)"
img="$(docker inspect -f "{{.Config.Image}}" lingmou-qqbot 2>/dev/null || echo missing)"
st="$(docker inspect -f "{{.State.Status}} restarts={{.RestartCount}}" lingmou-qqbot 2>/dev/null || echo missing)"
started="$(docker inspect -f "{{.State.StartedAt}}" lingmou-qqbot 2>/dev/null || echo "")"
echo "== 版本"
echo "  .env IMAGE_TAG：$env_tag"; echo "  运行中的镜像：  ${img}（${st}）"
[ "$env_tag" = "$want" ] || { echo "  ✗ .env 的 IMAGE_TAG 不是 $want"; fail=1; }
[ "$img" = "lingmou-qqbot:$want" ] || { echo "  ✗ 运行中的镜像不是 lingmou-qqbot:$want"; fail=1; }
case "$st" in running*) ;; *) echo "  ✗ 容器不在运行"; fail=1 ;; esac
echo "== 启动钩子（docker compose logs）"
docker compose logs 2>/dev/null | grep -E "lingmou-render|synced managed files|拒绝启动|错误" | tail -4 | cut -c1-300
docker compose logs 2>/dev/null | grep -q "synced managed files from image $want" || { echo "  ✗ 没看到 synced managed files from image $want"; fail=1; }
echo "== agent.log（本次启动后）"
since="$(printf "%s" "$started" | sed -E "s/T/ /; s/\..*//; s/Z$//")"
docker compose exec -T lingmou-qqbot sh -c "awk -v s=\"$since\" '\''(\$1\" \"\$2) >= s'\'' /opt/data/logs/agent.log" </dev/null > /tmp/.qqbot-verify.$$ 2>/dev/null || true
{ grep -E "Using user plugin adapter|QQ group admin: config loaded|\[KB\]|Ready, session_id|Self-check|QQ startup failed" /tmp/.qqbot-verify.$$ | head -8
  # 每次 RESUMED 都会再补拉一次，同一个群只显示第一次
  grep -E "Join request sync" /tmp/.qqbot-verify.$$ | awk '\''{ g = $0; sub(/.*group_openid=/, "", g); sub(/[^A-Za-z0-9].*/, "", g); if (!seen[g]++) print }'\''
} | cut -c1-260 | sed -E "s/^[0-9-]+ ([0-9:]+),[0-9]+ [A-Z]+ [^ ]+ /  \1 /; s/([A-F0-9]{8})[A-F0-9]{24}/\1…/g"
for pat in "Using user plugin adapter GroupAdminQQAdapter" "QQ group admin: config loaded" "Ready, session_id="; do
    grep -q "$pat" /tmp/.qqbot-verify.$$ || { echo "  ✗ 没有：$pat"; fail=1; }
done
grep -q "QQ group admin: config loaded.*active=True" /tmp/.qqbot-verify.$$ || { echo "  ✗ config loaded 不是 active=True"; fail=1; }
echo "== 机器人自检（#42，READY 后约 10 秒）"
sc="$(grep -E "Self-check: " /tmp/.qqbot-verify.$$ | tail -1 | sed -E "s/.*Self-check: //")"
if [ -z "$sc" ]; then
    echo "  （还没有 Self-check 行：刚启动不到 10 秒，或者这个版本还没有自检）"
elif printf "%s" "$sc" | grep -q "groups OK"; then
    echo "  $sc"
else
    printf "%s\n" "$sc" | sed -E "s/^[^:]*: //" | tr ";" "\n" | sed -E "s/^ +//" | while IFS="=" read -r g kinds; do
        [ -n "$g" ] || continue
        for k in $(printf "%s" "$kinds" | tr "," " "); do
            case "$k" in
                recv:*) echo "    ${g:0:8}…  ${k}（消息范围不是全部消息，只是提示）" ;;
                *)      echo "  ! ${g:0:8}…  ${k}（要人去群里改，见 references/pitfalls.md）" ;;
            esac
        done
    done
fi
echo "== 本次启动后的 WARNING / ERROR（同类合并）"
grep -E " (WARNING|ERROR) " /tmp/.qqbot-verify.$$ | sed -E "s/^[0-9-]+ [0-9:,]+ //; s/[A-F0-9]{32}/<openid>/g; s/session_id=[^ ]+/session_id=…/" \
    | grep -v "code=4009 reason=Session timed out" | grep -v "Self-check: " \
    | cut -c1-200 | sort | uniq -c | sort -rn | head -10
n4009="$(grep -c "code=4009 reason=Session timed out" /tmp/.qqbot-verify.$$ || true)"
[ "$n4009" = 0 ] || echo "  （另有 $n4009 次 WebSocket 4009 Session timed out：QQ 定期断开，适配器会自动 Resume，正常）"
rm -f /tmp/.qqbot-verify.$$
exit $fail
' "$want" && info "验收通过（日志层面）。接着按 SKILL.md 第 7 步做群内人工验收" \
           || die "验收没通过，看上面带 ✗ 的行；需要回滚见 SKILL.md「回滚」"
