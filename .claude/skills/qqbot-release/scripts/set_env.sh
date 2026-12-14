#!/usr/bin/env bash
# 改服务器部署目录的 .env 里的一个变量：先备份到 backups/.env.bak.<时间>，再改，最后打印 diff（密钥类的值打码）。
#   set_env.sh KEY VALUE      # 设置（没有这一行就追加）
#   set_env.sh KEY -          # 值从标准输入读（密钥用这个，值不会出现在命令行和进程列表里）
#   set_env.sh --unset KEY    # 删除这一行
# 改完不会重启容器：发布时 deploy.sh 会重建；不发布只想让它生效，在服务器部署目录执行 docker compose up -d
# （docker compose restart 不会重新读 .env）。
source "$(dirname "$0")/lib.sh"

mode=set
if [ "${1:-}" = "--unset" ]; then mode=unset; shift; fi
key="${1:-}"
[[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || die "变量名不对：${key}（只能是大写字母、数字、下划线）"
[ "$key" != "IMAGE_TAG" ] || die "IMAGE_TAG 由 scripts/deploy.sh 管，不要手改"
value=""
if [ "$mode" = set ]; then
    [ $# -ge 2 ] || die "用法：set_env.sh KEY VALUE | set_env.sh KEY - | set_env.sh --unset KEY"
    if [ "$2" = "-" ]; then IFS= read -r value || true; else value="$2"; fi
    [[ "$value" != *$'\n'* ]] || die "值里不能有换行"
fi

# 值经 ssh 的标准输入传过去，不放在远端命令行里。
script='
set -euo pipefail
cd "$DEPLOY_DIR"
mode="$1"; key="$2"; IFS= read -r value || true
[ -f .env ] || { echo "部署目录里没有 .env" >&2; exit 3; }
n="$(grep -c "^${key}=" .env || true)"
[ "$n" -le 1 ] || { echo ".env 里有 $n 行 ${key}=，先手工清理成一行" >&2; exit 4; }
mkdir -p backups
bak="backups/.env.bak.$(date +%Y%m%d-%H%M%S)"
i=1; while [ -e "$bak" ]; do bak="backups/.env.bak.$(date +%Y%m%d-%H%M%S).$i"; i=$((i + 1)); done  # 同一秒改两次不覆盖
cp -p .env "$bak"; chmod 600 "$bak"
tmp="$(mktemp .env.tmp.XXXXXX)"; chmod 600 "$tmp"
K="$key" V="$value" M="$mode" awk '"'"'
    BEGIN { k = ENVIRON["K"]; done = 0 }
    index($0, k "=") == 1 { if (ENVIRON["M"] == "set") print k "=" ENVIRON["V"]; done = 1; next }
    { print }
    END { if (!done && ENVIRON["M"] == "set") print k "=" ENVIRON["V"] }
'"'"' .env > "$tmp"
mv -f "$tmp" .env
echo "已备份：$DEPLOY_DIR/$bak"
echo "改动（密钥类的值打码）："
if cmp -s "$bak" .env; then
    echo "  （没有变化）"
else
    { diff "$bak" .env || true; } | grep "^[<>]" \
        | sed -E "s/^([<>] [A-Z0-9_]*(SECRET|KEY|TOKEN|PASSWORD)[A-Z0-9_]*=).*/\1***/"
fi
# 开放审批的群必须在 QQBOT_GROUP_OPENIDS 里，否则容器拒绝启动（退出码 78）
groups=",$(sed -n "s/^QQBOT_GROUP_OPENIDS=//p" .env | tail -1 | tr -d " "),"
for g in $(sed -n "s/^QQBOT_OPEN_GROUP_OPENIDS=//p" .env | tail -1 | tr -d " " | tr "," " "); do
    case "$groups" in *",$g,"*) ;; *) echo "警告：QQBOT_OPEN_GROUP_OPENIDS 里的 ${g:0:8}… 不在 QQBOT_GROUP_OPENIDS 里，容器会拒绝启动" >&2 ;; esac
done
# 负责人群（#62）不能同时是客户群，否则容器拒绝启动（退出码 78）
admin="$(sed -n "s/^QQBOT_ADMIN_GROUP_OPENID=//p" .env | tail -1 | tr -d " ")"
if [ -n "$admin" ]; then
    case "$groups" in *",$admin,"*) echo "警告：QQBOT_ADMIN_GROUP_OPENID（${admin:0:8}…）也在 QQBOT_GROUP_OPENIDS 里，容器会拒绝启动" >&2 ;; esac
fi
'
printf '%s\n' "$value" | ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" \
    "DEPLOY_DIR=$(printf '%q' "$DEPLOY_DIR") bash -c $(printf '%q' "$script") _ $(printf '%q' "$mode") $(printf '%q' "$key")"
info "没有重启容器。要立即生效：在服务器 $DEPLOY_DIR 执行 docker compose up -d；或者接着发布（deploy.sh 会重建容器）"
case "$key" in
    QQBOT_GROUP_OPENIDS|QQBOT_OPEN_GROUP_OPENIDS)
        info "改了群列表：容器用上新值以后，要重新同步指令面板（S/sync_menus.sh 看差异，再 --apply），面板按售前 / 售后群分别挂（#45）" ;;
esac
