# shellcheck shell=bash
# qqbot-release skill 的公共函数。由其他脚本 source，不单独运行。
#
# 服务器地址、端口、部署目录、SSH 私钥都从仓库根目录的 .deploy.env 读（模板 deploy/.deploy.env.example，
# 不进仓库）；同名环境变量优先。所有远端命令都不读本地 stdin（避免 #33 那种 stdin 被吞的问题）。
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(git -C "$SKILL_DIR" rev-parse --show-toplevel)"

die()  { printf '[qqbot-release] 错误：%s\n' "$*" >&2; exit 1; }
info() { printf '[qqbot-release] %s\n' "$*"; }

_read_kv() {  # _read_kv FILE KEY -> value of the last KEY=... line, quotes stripped
    sed -n "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" | tail -1 \
        | sed -e 's/[[:space:]]*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

for _k in DEPLOY_HOST DEPLOY_PORT DEPLOY_DIR DEPLOY_SSH_KEY; do
    if [ -z "${!_k:-}" ] && [ -f "$ROOT/.deploy.env" ]; then
        printf -v "$_k" '%s' "$(_read_kv "$ROOT/.deploy.env" "$_k")"
    fi
done
DEPLOY_PORT="${DEPLOY_PORT:-22}"
DEPLOY_DIR="${DEPLOY_DIR:-/srv/lingmou-qqbot}"
[ -n "${DEPLOY_HOST:-}" ] || die "没有 DEPLOY_HOST：在仓库根目录建 .deploy.env（模板 deploy/.deploy.env.example）"
REMOTE_ENV="$DEPLOY_DIR/.env"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -p "$DEPLOY_PORT")
SCP_OPTS=(-q -o BatchMode=yes -o ConnectTimeout=10 -P "$DEPLOY_PORT")
if [ -n "${DEPLOY_SSH_KEY:-}" ]; then
    SSH_OPTS+=(-i "${DEPLOY_SSH_KEY/#\~/$HOME}")
    SCP_OPTS+=(-i "${DEPLOY_SSH_KEY/#\~/$HOME}")
fi

_quote_args() { local out="" a; for a in "$@"; do out+=" $(printf '%q' "$a")"; done; printf '%s' "$out"; }

# 生产机器人跑在独立用户（qqbot）的 rootless Docker 里。非交互 SSH 不读 ~/.bashrc 里的 DOCKER_HOST，
# 所以远端命令前先补上：这个用户有自己的 rootless Docker socket 时用它，没有时（老部署，用户在 docker 组里）什么都不改。
REMOTE_DOCKER_ENV='[ -n "${DOCKER_HOST:-}" ] || { _s="/run/user/$(id -u)/docker.sock"; [ -S "$_s" ] && export DOCKER_HOST="unix://$_s"; };'

# remote CMD...：在服务器上执行一条命令（字符串原样交给远端 shell）。
remote() { ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "$REMOTE_DOCKER_ENV" "$@" </dev/null; }

# remote_bash SCRIPT ARG...：在服务器上用 bash 跑一段脚本，参数安全转义；脚本里 cd 到部署目录用 "$DEPLOY_DIR"。
remote_bash() {
    local script="$1"; shift
    ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" \
        "$REMOTE_DOCKER_ENV DEPLOY_DIR=$(printf '%q' "$DEPLOY_DIR") bash -c $(printf '%q' "$script") _$(_quote_args "$@")" </dev/null
}

# remote_py FILE.py [FILES...] -- ARG...：把 Python 脚本（和附带文件）拷到服务器临时目录，
# 用 python3 -I 运行，跑完删掉。第一个文件是要运行的脚本。
remote_py() {
    local files=() a
    while [ $# -gt 0 ] && [ "$1" != "--" ]; do files+=("$1"); shift; done
    [ "${1:-}" = "--" ] && shift
    local tmp; tmp="$(remote 'mktemp -d')"
    [[ "$tmp" == /tmp/* ]] || die "远端临时目录不对：$tmp"
    scp "${SCP_OPTS[@]}" "${files[@]}" "$DEPLOY_HOST:$tmp/"
    local names="" f; for f in "${files[@]}"; do names+=" $(printf '%q' "$tmp/$(basename "$f")")"; done
    local main_py; main_py="$(printf '%q' "$tmp/$(basename "${files[0]}")")"
    local rc=0
    remote "cd $(printf '%q' "$tmp") && python3 -I $main_py$(_quote_args "$@")" || rc=$?
    remote "rm -f$names && rmdir $(printf '%q' "$tmp")" || true
    return "$rc"
}
