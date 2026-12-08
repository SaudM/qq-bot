#!/usr/bin/env bash
# 用生产机器人的凭据同步指令面板和私聊菜单（scripts/sync_qq_menus.py），在服务器上跑，密钥不经过本机。
#   sync_menus.sh            # 只看差异（--dry-run）
#   sync_menus.sh --apply    # 真的同步；之后会再跑一次 dry-run，应该显示「和线上一致，不用改」
# 用的是本地仓库当前检出的 scripts/sync_qq_menus.py 和 config/qq_menus.yaml：先切到 origin/main 的最新提交。
source "$(dirname "$0")/lib.sh"
cd "$ROOT"
files=("$ROOT/scripts/sync_qq_menus.py" "$ROOT/config/qq_menus.yaml")
if [ "${1:-}" = "--apply" ]; then
    info "同步到 QQ 平台（PUT /v2/menu 每分钟限 5 次，不要连着跑）"
    remote_py "${files[@]}" -- --config qq_menus.yaml --env "$REMOTE_ENV"
    info "再看一次差异："
fi
remote_py "${files[@]}" -- --config qq_menus.yaml --env "$REMOTE_ENV" --dry-run
