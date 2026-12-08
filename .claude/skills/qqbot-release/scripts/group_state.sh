#!/usr/bin/env bash
# 只读：机器人在每个配置的群里是不是管理员、主动发言开没开、消息范围、入群申请接口能不能用。
#   .claude/skills/qqbot-release/scripts/group_state.sh
# 用服务器 .env 里的凭据在服务器上调 QQ 接口（脚本拷过去跑完就删），密钥不经过本机。
source "$(dirname "$0")/lib.sh"
remote_py "$SKILL_DIR/scripts/group_state.py" -- "$REMOTE_ENV"
