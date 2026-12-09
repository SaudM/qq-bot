#!/usr/bin/env bash
# 本地打包 + SCP 发布到目标服务器（仅拥有服务器 SSH 权限的发布人员可执行）。
#
# 普通开发者：只需正常改代码、git commit、git push，无需服务器权限。
# 发布负责人：本地配置 .deploy.env（参考 deploy/.deploy.env.example，不入库）并配置服务器 SSH 公钥后运行：
#
#   scripts/deploy.sh --pull                 # 拉取最新提交 → 探测架构 → 本地构建测试 → SCP 上传 → 远端升级验收
#   scripts/deploy.sh                        # 发布当前已提交的 HEAD
#   scripts/deploy.sh --skip-build           # 跳过本地构建，直接上传 dist/ 下已有发布包
#   scripts/deploy.sh --rollback <IMAGE_TAG> # 回滚服务器到已存在的旧版本镜像
#   scripts/deploy.sh --dry-run              # 仅校验 SSH 权限、远端架构与配置，不做任何改动
#
# 安全设计：
#   1. 默认启用 SSH BatchMode=yes（仅允许 SSH 密钥认证），无服务器密钥的开发人员在构建前即被拦截。
#   2. 生产密钥和 .env 仅保存在服务器部署目录，本脚本绝不上传或覆盖服务器上的 .env。
#   3. 仅允许打包发布已提交的干净 Git HEAD（由 scripts/release.sh 用 git archive 导出并跑完单测与冒烟测试）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

log()  { printf '\n[deploy] %s\n' "$*"; }
info() { printf '[deploy]   %s\n' "$*"; }
warn() { printf '[deploy] WARNING: %s\n' "$*" >&2; }
die()  { printf '\n[deploy] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
用法：scripts/deploy.sh [选项]

选项：
  --pull                  打包前先执行 git pull --ff-only 拉取最新提交
  --skip-build            跳过本地打包，直接上传发布当前 HEAD 对应的 dist/ 发布包
  --build-only            仅探测服务器架构并完成本地打包，不上传部署
  --push-env <file>       同步上传本地 .env 文件到服务器（首次迁移或显式更新远端 .env 时使用，自动 chmod 600 并更新 IMAGE_TAG）
  --rollback <IMAGE_TAG>  将服务器回滚到指定的历史镜像版本（如 0.22.4-qq-abc1234）
  --host <user@host>      目标服务器 SSH 地址（覆盖 .deploy.env 里的 DEPLOY_HOST）
  --port <port>           SSH 端口（覆盖 DEPLOY_PORT，默认 22）
  --dir <remote_dir>      服务器部署目录（覆盖 DEPLOY_DIR，默认 /srv/lingmou-qqbot）
  --key <path>            指定 SSH 私钥文件（覆盖 DEPLOY_SSH_KEY）
  --no-backup             升级时跳过备份服务器 data/ 目录
  --dry-run               仅验证 SSH 权限、服务器架构和本地状态，不构建也不修改服务器
  -h, --help              显示本帮助

配置文件：
  可在仓库根目录放置 .deploy.env（已被 .gitignore 忽略），模板见 deploy/.deploy.env.example。
  优先级：命令行参数 > 环境变量 > .deploy.env > 默认值。
EOF
}

# ---------- 0. 读取 .deploy.env（不覆盖已设置的环境变量） ----------
load_deploy_env() {
    local file="$1"
    [ -f "$file" ] || return 0
    local line key val
    while IFS= read -r line || [ -n "$line" ]; do
        # 去掉行首空白与 \r
        line="${line%$'\r'}"
        line="$(printf '%s' "$line" | sed 's/^[[:space:]]*//')"
        case "$line" in
            ""|\#*) continue ;;
        esac
        case "$line" in
            *=*)
                key="${line%%=*}"
                val="${line#*=}"
                key="$(printf '%s' "$key" | sed 's/[[:space:]]*$//')"
                val="$(printf '%s' "$val" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
                # 去掉成对引号
                case "$val" in
                    \"*\") val="${val#\"}"; val="${val%\"}" ;;
                    \'*\') val="${val#\'}"; val="${val%\'}" ;;
                esac
                case "$key" in
                    DEPLOY_HOST|DEPLOY_PORT|DEPLOY_DIR|DEPLOY_SSH_KEY|DEPLOY_PLATFORM|DEPLOY_KEEP_BACKUPS|DEPLOY_ALLOW_PASSWORD)
                        if [ -z "${!key+x}" ] || [ -z "${!key}" ]; then
                            printf -v "$key" '%s' "$val"
                        fi
                        ;;
                esac
                ;;
        esac
    done < "$file"
}

load_deploy_env "$ROOT/.deploy.env"

DEPLOY_HOST="${DEPLOY_HOST:-}"
DEPLOY_PORT="${DEPLOY_PORT:-22}"
DEPLOY_DIR="${DEPLOY_DIR:-/srv/lingmou-qqbot}"
DEPLOY_SSH_KEY="${DEPLOY_SSH_KEY:-}"
DEPLOY_PLATFORM="${DEPLOY_PLATFORM:-}"
DEPLOY_KEEP_BACKUPS="${DEPLOY_KEEP_BACKUPS:-5}"
DEPLOY_ALLOW_PASSWORD="${DEPLOY_ALLOW_PASSWORD:-0}"

DO_PULL=0
SKIP_BUILD=0
BUILD_ONLY=0
NO_BACKUP=0
DRY_RUN=0
ROLLBACK_TAG=""
PUSH_ENV_FILE=""

while [ $# -gt 0 ]; do
    case "$1" in
        --pull)        DO_PULL=1; shift ;;
        --skip-build)  SKIP_BUILD=1; shift ;;
        --build-only)  BUILD_ONLY=1; shift ;;
        --no-backup)   NO_BACKUP=1; shift ;;
        --dry-run)     DRY_RUN=1; shift ;;
        --push-env)    [ $# -ge 2 ] || die "--push-env 需要指定本地 .env 文件路径"; PUSH_ENV_FILE="$2"; shift 2 ;;
        --rollback)    [ $# -ge 2 ] || die "--rollback 需要指定 IMAGE_TAG"; ROLLBACK_TAG="$2"; shift 2 ;;
        --host)        [ $# -ge 2 ] || die "--host 需要参数"; DEPLOY_HOST="$2"; shift 2 ;;
        --port)        [ $# -ge 2 ] || die "--port 需要参数"; DEPLOY_PORT="$2"; shift 2 ;;
        --dir)         [ $# -ge 2 ] || die "--dir 需要参数"; DEPLOY_DIR="$2"; shift 2 ;;
        --key)         [ $# -ge 2 ] || die "--key 需要参数"; DEPLOY_SSH_KEY="$2"; shift 2 ;;
        -h|--help)     usage; exit 0 ;;
        *)             die "未知参数：$1（运行 scripts/deploy.sh --help 查看帮助）" ;;
    esac
done

[ -n "$DEPLOY_HOST" ] || die "未配置 DEPLOY_HOST。请先执行：cp deploy/.deploy.env.example .deploy.env && vi .deploy.env（或通过 --host 指定）"
if [ "$SKIP_BUILD" -eq 1 ] && [ "$BUILD_ONLY" -eq 1 ]; then
    die "--skip-build 和 --build-only 不能同时使用"
fi
if [ -n "$PUSH_ENV_FILE" ]; then
    case "$PUSH_ENV_FILE" in
        "~"/*) PUSH_ENV_FILE="${HOME}/${PUSH_ENV_FILE#"~/"}" ;;
    esac
    [ -f "$PUSH_ENV_FILE" ] || die "--push-env 指定的文件不存在：$PUSH_ENV_FILE"
fi

command -v ssh >/dev/null || die "本机找不到 ssh"
command -v scp >/dev/null || die "本机找不到 scp"
command -v git >/dev/null || die "本机找不到 git"

# ---------- SSH 连接复用（避免多次握手） ----------
SSH_SOCK="/tmp/lingmou-deploy-ssh-$$.sock"
SSH_OPTS=(
    -p "$DEPLOY_PORT"
    -o ConnectTimeout=10
    -o ServerAliveInterval=30
    -o StrictHostKeyChecking=accept-new
    -o ControlMaster=auto
    -o ControlPath="$SSH_SOCK"
    -o ControlPersist=300
)
SCP_OPTS=(
    -P "$DEPLOY_PORT"
    -o ConnectTimeout=10
    -o StrictHostKeyChecking=accept-new
    -o ControlMaster=auto
    -o ControlPath="$SSH_SOCK"
    -o ControlPersist=300
)

if [ "$DEPLOY_ALLOW_PASSWORD" != "1" ]; then
    SSH_OPTS+=(-o BatchMode=yes)
    SCP_OPTS+=(-o BatchMode=yes)
fi
if [ -n "$DEPLOY_SSH_KEY" ]; then
    # 展开 ~
    case "$DEPLOY_SSH_KEY" in
        "~"/*) DEPLOY_SSH_KEY="${HOME}/${DEPLOY_SSH_KEY#"~/"}" ;;
    esac
    [ -f "$DEPLOY_SSH_KEY" ] || die "指定的 SSH 私钥不存在：$DEPLOY_SSH_KEY"
    SSH_OPTS+=(-i "$DEPLOY_SSH_KEY" -o IdentitiesOnly=yes)
    SCP_OPTS+=(-i "$DEPLOY_SSH_KEY" -o IdentitiesOnly=yes)
fi

cleanup() {
    if [ -S "$SSH_SOCK" ]; then
        ssh -S "$SSH_SOCK" -O exit "$DEPLOY_HOST" >/dev/null 2>&1 || true
    fi
    rm -f "$SSH_SOCK" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# 机器人可以跑在独立用户的 rootless Docker 里（生产就是这样：qqbot 用户）。非交互 SSH 不读 ~/.bashrc 里的
# DOCKER_HOST，所以每条远端命令前先补上：这个用户有自己的 rootless Docker socket 时用它；没有时
# （用户在 docker 组里用系统 Docker）什么都不改。
REMOTE_DOCKER_ENV='[ -n "${DOCKER_HOST:-}" ] || { _s="/run/user/$(id -u)/docker.sock"; [ -S "$_s" ] && export DOCKER_HOST="unix://$_s"; };'

remote_sh() {
    ssh "${SSH_OPTS[@]}" "$DEPLOY_HOST" "$REMOTE_DOCKER_ENV" "$@"
}

# ---------- 1. 远端权限与环境预检（先验权，再打包，避免无权限白等构建） ----------
log "1/6 校验服务器 SSH 权限与环境：${DEPLOY_HOST}（目录 ${DEPLOY_DIR}）"

PREFLIGHT_OUT=""
if ! PREFLIGHT_OUT="$(remote_sh bash -s -- "$DEPLOY_DIR" <<'REMOTE_EOF'
# 整段先定义成函数再调用：bash 读完整个函数才开始执行，函数的 stdin 是 /dev/null，
# 里面任何命令（docker compose exec 等）都读不到、也吞不掉后面的脚本（#33）。
__remote_main() {
set -euo pipefail
deploy_dir="$1"
arch="$(uname -m)"
command -v docker >/dev/null 2>&1 || { echo "ERR:远端未安装 docker" >&2; exit 11; }
docker info >/dev/null 2>&1 || { echo "ERR:当前 SSH 用户无权访问 Docker（请将用户加入 docker 组）" >&2; exit 12; }
docker compose version >/dev/null 2>&1 || { echo "ERR:远端未安装 docker compose v2" >&2; exit 13; }
if [ -d "$deploy_dir" ]; then
    [ -w "$deploy_dir" ] || { echo "ERR:部署目录 ${deploy_dir} 对当前用户不可写（可执行 sudo chown -R \$(id -u):\$(id -g) ${deploy_dir}）" >&2; exit 14; }
    dir_state="exists"
else
    parent="$(dirname "$deploy_dir")"
    [ -w "$parent" ] || { echo "ERR:部署目录 ${deploy_dir} 不存在且父目录 ${parent} 不可写（请先在服务器创建：sudo mkdir -p ${deploy_dir} && sudo chown \$(id -u):\$(id -g) ${deploy_dir}）" >&2; exit 15; }
    dir_state="will_create"
fi
has_env="no"
[ -f "${deploy_dir}/.env" ] && has_env="yes"
echo "ARCH=${arch}"
echo "DIR_STATE=${dir_state}"
echo "HAS_ENV=${has_env}"
}
__remote_main "$@" </dev/null
REMOTE_EOF
)"; then
    die "SSH 鉴权或服务器环境预检失败。若提示 Permission denied，说明当前本机没有 ${DEPLOY_HOST} 的 SSH 发布权限（仅管理员授权 SSH 公钥后才可发布）。"
fi

REMOTE_ARCH="$(printf '%s\n' "$PREFLIGHT_OUT" | sed -n 's/^ARCH=//p')"
REMOTE_HAS_ENV="$(printf '%s\n' "$PREFLIGHT_OUT" | sed -n 's/^HAS_ENV=//p')"

case "$REMOTE_ARCH" in
    x86_64|amd64)  DETECTED_PLATFORM="linux/amd64" ;;
    aarch64|arm64) DETECTED_PLATFORM="linux/arm64" ;;
    *)             die "不支持的服务器 CPU 架构：${REMOTE_ARCH}" ;;
esac

if [ -n "$DEPLOY_PLATFORM" ]; then
    [ "$DEPLOY_PLATFORM" = "$DETECTED_PLATFORM" ] || die "配置的 DEPLOY_PLATFORM=${DEPLOY_PLATFORM} 与服务器实际架构 ${DETECTED_PLATFORM}（${REMOTE_ARCH}）不一致"
    TARGET_PLATFORM="$DEPLOY_PLATFORM"
else
    TARGET_PLATFORM="$DETECTED_PLATFORM"
fi
ARCH_SUFFIX="${TARGET_PLATFORM#linux/}"

info "SSH 鉴权通过；服务器架构：${REMOTE_ARCH} -> 目标镜像平台：${TARGET_PLATFORM}"
info "服务器部署目录：${DEPLOY_DIR}（已有 .env：${REMOTE_HAS_ENV}）"

# ---------- 远端上线验收函数（部署和回滚共用） ----------
verify_remote_online() {
    local expect_tag="$1"
    local log_lines_before="$2"
    remote_sh bash -s -- "$DEPLOY_DIR" "$expect_tag" "$log_lines_before" <<'REMOTE_EOF'
# 整段先定义成函数再调用：bash 读完整个函数才开始执行，函数的 stdin 是 /dev/null，
# 里面任何命令（docker compose exec 等）都读不到、也吞不掉后面的脚本（#33）。
__remote_main() {
set -euo pipefail
deploy_dir="$1"
expect_tag="$2"
log_lines_before="$3"
cd "$deploy_dir"

echo "[remote] 等待容器启动并校验上线状态（最多 45 秒）..."
synced=0
adapter_ok=0
ready_ok=0

for i in $(seq 1 15); do
    status="$(docker inspect -f '{{.State.Status}}' lingmou-qqbot 2>/dev/null || echo missing)"
    exit_code="$(docker inspect -f '{{.State.ExitCode}}' lingmou-qqbot 2>/dev/null || echo -1)"

    running_image="$(docker inspect -f '{{.Config.Image}}' lingmou-qqbot 2>/dev/null || echo missing)"
    if [ "$status" = "running" ] && [ "$running_image" != "lingmou-qqbot:${expect_tag}" ]; then
        echo "[remote] ERROR: 正在运行的容器镜像是 ${running_image}，不是 lingmou-qqbot:${expect_tag}（.env 的 IMAGE_TAG 没更新或容器没重建）" >&2
        exit 23
    fi

    if [ "$exit_code" = "78" ]; then
        echo "[remote] ERROR: 容器以退出码 78 拒绝启动（通常是 .env 缺少必填项）" >&2
        docker compose logs --tail 30 >&2 || true
        exit 78
    fi

    if docker compose logs --tail 200 2>&1 | grep -qF "[lingmou-qqbot] synced managed files from image ${expect_tag}"; then
        synced=1
    fi

    if [ "$status" = "running" ]; then
        new_logs="$(docker compose exec -T lingmou-qqbot sh -c "
            if [ -f /opt/data/logs/agent.log ]; then
                tail -n +$((log_lines_before + 1)) /opt/data/logs/agent.log
            fi
        " </dev/null 2>/dev/null || true)"

        if printf '%s\n' "$new_logs" | grep -q 'QQ startup failed'; then
            echo "[remote] ERROR: QQ 机器人启动失败（请检查 QQ_APP_ID/SECRET 或 IP 白名单）：" >&2
            printf '%s\n' "$new_logs" | grep -E 'QQ startup failed|ERROR|WARNING' | tail -10 >&2 || true
            exit 21
        fi
        if printf '%s\n' "$new_logs" | grep -q 'Using user plugin adapter GroupAdminQQAdapter'; then
            adapter_ok=1
        fi
        if printf '%s\n' "$new_logs" | grep -q 'Ready, session_id='; then
            ready_ok=1
            break
        fi
    fi
    sleep 3
done

echo "[remote] 检查结果：synced=${synced} adapter=${adapter_ok} ready=${ready_ok}"
if [ "$synced" -eq 1 ] && [ "$adapter_ok" -eq 1 ] && [ "$ready_ok" -eq 1 ]; then
    echo "[remote] 上线成功！版本 ${expect_tag} 已连接 QQ 开放平台（Ready）。"
    exit 0
fi

echo "[remote] WARNING: 45 秒内未同时确认全部上线日志，请手动查看容器日志：" >&2
echo "[remote]   ssh 登录后在 ${deploy_dir} 执行：docker compose logs --tail 50" >&2
echo "[remote]   以及：docker compose exec lingmou-qqbot tail -n 50 /opt/data/logs/agent.log" >&2
exit 22
}
__remote_main "$@" </dev/null
REMOTE_EOF
}

# ---------- 分支：回滚模式 ----------
if [ -n "$ROLLBACK_TAG" ]; then
    log "回滚模式：准备将 ${DEPLOY_HOST}:${DEPLOY_DIR} 回滚到版本 ${ROLLBACK_TAG}"
    [ "$REMOTE_HAS_ENV" = "yes" ] || die "服务器上还没有 ${DEPLOY_DIR}/.env，无法执行回滚"
    if [ "$DRY_RUN" -eq 1 ]; then
        info "[dry-run] 将检查镜像 lingmou-qqbot:${ROLLBACK_TAG} 并更新 .env 后重启"
        exit 0
    fi
    ROLLBACK_META="$(remote_sh bash -s -- "$DEPLOY_DIR" "$ROLLBACK_TAG" <<'REMOTE_EOF'
# 整段先定义成函数再调用：bash 读完整个函数才开始执行，函数的 stdin 是 /dev/null，
# 里面任何命令（docker compose exec 等）都读不到、也吞不掉后面的脚本（#33）。
__remote_main() {
set -euo pipefail
deploy_dir="$1"
target_tag="$2"
cd "$deploy_dir"

docker image inspect "lingmou-qqbot:${target_tag}" >/dev/null 2>&1 \
    || { echo "服务器上不存在镜像 lingmou-qqbot:${target_tag}，可用镜像如下：" >&2; docker image ls lingmou-qqbot >&2; exit 1; }

old_tag="$(sed -n 's/^[[:space:]]*IMAGE_TAG=//p' .env | tail -1)"
log_lines="$(docker compose exec -T lingmou-qqbot sh -c 'wc -l < /opt/data/logs/agent.log 2>/dev/null || echo 0' </dev/null 2>/dev/null | tr -d '[:space:]' || echo 0)"
[ -n "$log_lines" ] || log_lines=0

tmp_env="$(mktemp "${deploy_dir}/.env.tmp.XXXXXX")"
chmod 600 "$tmp_env"
awk -v tag="$target_tag" '
    BEGIN { updated = 0 }
    /^[[:space:]]*IMAGE_TAG=/ { print "IMAGE_TAG=" tag; updated = 1; next }
    { print }
    END { if (!updated) print "IMAGE_TAG=" tag }
' .env > "$tmp_env"
mv -f "$tmp_env" .env

docker compose up -d >&2
echo "OLD_TAG=${old_tag}"
echo "LOG_LINES=${log_lines}"
echo "ROLLBACK_DONE=1"
}
__remote_main "$@" </dev/null
REMOTE_EOF
)"
    printf '%s\n' "$ROLLBACK_META" | grep -qx 'ROLLBACK_DONE=1' \
        || die "远端回滚脚本没有执行完（没有返回 ROLLBACK_DONE），.env 和容器可能没改，请登录服务器检查"
    OLD_TAG="$(printf '%s\n' "$ROLLBACK_META" | sed -n 's/^OLD_TAG=//p')"
    LOG_LINES="$(printf '%s\n' "$ROLLBACK_META" | sed -n 's/^LOG_LINES=//p')"
    verify_remote_online "$ROLLBACK_TAG" "${LOG_LINES:-0}"
    log "回滚完成：${OLD_TAG:-unknown} -> ${ROLLBACK_TAG}"
    exit 0
fi

# ---------- 2. 检查本地 Git 状态与同步提交 ----------
log "2/6 检查本地 Git 提交状态"

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    die "工作区有未提交的改动。请先提交代码后再发布（发布严格基于已提交的 Git HEAD）。"
fi

if [ "$DO_PULL" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        info "[dry-run] 将执行 git pull --ff-only"
    else
        info "拉取远端最新提交（git pull --ff-only）..."
        git pull --ff-only
    fi
fi

HERMES_VERSION="$(sed -n 's/^ARG HERMES_VERSION=//p' "$ROOT/Dockerfile")"
[ -n "$HERMES_VERSION" ] || die "Dockerfile 里未找到 ARG HERMES_VERSION"
COMMIT="$(git rev-parse HEAD)"
SHORT="$(git rev-parse --short=7 HEAD)"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
TAG="${HERMES_VERSION}-qq-${SHORT}"
PKG="lingmou-qqbot-${TAG}"
BUNDLE="$ROOT/dist/${PKG}-release.tar"
BUNDLE_SHA="${BUNDLE}.sha256"

info "分支：${BRANCH}，提交：${SHORT}，目标版本：${TAG}（${TARGET_PLATFORM}）"

if [ "$DRY_RUN" -eq 1 ]; then
    log "[dry-run] 预检全部通过，未执行构建与远端改动。"
    exit 0
fi

# ---------- 3. 本地打包（单测 + 冒烟测试 + 生成发布包） ----------
if [ "$SKIP_BUILD" -eq 1 ]; then
    log "3/6 跳过本地构建（--skip-build），校验本地已有发布包"
    [ -f "$BUNDLE" ] || die "找不到本地发布包：${BUNDLE}（请去掉 --skip-build 先构建）"
    [ -f "$BUNDLE_SHA" ] || die "找不到校验文件：${BUNDLE_SHA}"
    BUNDLE_PLATFORM="$(tar -xOf "$BUNDLE" "${PKG}/VERSION" 2>/dev/null | sed -n 's/^platform=//p' || true)"
    [ "$BUNDLE_PLATFORM" = "$TARGET_PLATFORM" ] || die "本地发布包平台是 ${BUNDLE_PLATFORM:-unknown}，与服务器平台 ${TARGET_PLATFORM} 不匹配，请重新构建"
    info "已校验本地发布包：${BUNDLE}（platform=${BUNDLE_PLATFORM}）"
else
    log "3/6 调用 scripts/release.sh 本地构建（platform=${TARGET_PLATFORM}）"
    PLATFORM="$TARGET_PLATFORM" "$ROOT/scripts/release.sh"
fi

if [ "$BUILD_ONLY" -eq 1 ]; then
    log "构建完成（--build-only），未上传服务器。产物：${BUNDLE}"
    exit 0
fi

# ---------- 4. SCP 上传发布包到服务器 ----------
log "4/6 SCP 上传发布包到 ${DEPLOY_HOST}:${DEPLOY_DIR}/.staging/${PKG}/"
BUNDLE_SIZE="$(ls -lh "$BUNDLE" | awk '{print $5}')"
info "文件大小：${BUNDLE_SIZE}（$(basename "$BUNDLE")）"

REMOTE_STAGING="${DEPLOY_DIR}/.staging/${PKG}"
remote_sh "mkdir -p '${REMOTE_STAGING}'"
scp "${SCP_OPTS[@]}" "$BUNDLE" "$BUNDLE_SHA" "${DEPLOY_HOST}:${REMOTE_STAGING}/"
HAS_PUSH_ENV=0
if [ -n "$PUSH_ENV_FILE" ]; then
    info "同时迁移本地环境文件到服务器：${PUSH_ENV_FILE} -> ${DEPLOY_DIR}/.env（chmod 600）"
    scp "${SCP_OPTS[@]}" "$PUSH_ENV_FILE" "${DEPLOY_HOST}:${REMOTE_STAGING}/.env.upload"
    remote_sh "chmod 600 '${REMOTE_STAGING}/.env.upload'"
    HAS_PUSH_ENV=1
fi

# ---------- 5. 远端校验、加载镜像、备份并切换版本 ----------
log "5/6 服务器校验 SHA256、加载镜像并更新服务"

DEPLOY_META="$(remote_sh bash -s -- "$DEPLOY_DIR" "$PKG" "$TAG" "$ARCH_SUFFIX" "$TARGET_PLATFORM" "$NO_BACKUP" "$DEPLOY_KEEP_BACKUPS" "$HAS_PUSH_ENV" <<'REMOTE_EOF'
# 整段先定义成函数再调用：bash 读完整个函数才开始执行，函数的 stdin 是 /dev/null，
# 里面任何命令（docker compose exec 等）都读不到、也吞不掉后面的脚本（#33）。
__remote_main() {
set -euo pipefail
deploy_dir="$1"
pkg="$2"
tag="$3"
arch_suffix="$4"
target_platform="$5"
no_backup="$6"
keep_backups="$7"
has_push_env="$8"

staging="${deploy_dir}/.staging/${pkg}"
trap 'rm -rf "$staging"' EXIT

cd "$staging"
echo "[remote] 校验外层发布包 SHA256..." >&2
sha256sum -c "${pkg}-release.tar.sha256" >&2

echo "[remote] 解包并校验内部文件 SHA256..." >&2
tar -xf "${pkg}-release.tar"
cd "${staging}/${pkg}"
sha256sum -c SHA256SUMS >&2

echo "[remote] 导入 Docker 镜像（docker load）..." >&2
docker load -i "${pkg}-${arch_suffix}.tar.gz" >&2

loaded_arch="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "lingmou-qqbot:${tag}")"
[ "$loaded_arch" = "$target_platform" ] || { echo "[remote] ERROR: 镜像平台 ${loaded_arch} != ${target_platform}" >&2; exit 1; }

mkdir -p "${deploy_dir}/data"
cp -f docker-compose.yml .env.example 部署说明.md VERSION "${deploy_dir}/"
if [ -f 发布检查清单.md ]; then cp -f 发布检查清单.md "${deploy_dir}/"; fi

# 如显式传入 --push-env，则迁移 .env（若远端已有则先备份）
if [ "$has_push_env" = "1" ] && [ -f "${staging}/.env.upload" ]; then
    if [ -f "${deploy_dir}/.env" ]; then
        mkdir -p "${deploy_dir}/backups"
        env_bak="${deploy_dir}/backups/.env.bak.$(date +%Y%m%d-%H%M%S)"
        cp -p "${deploy_dir}/.env" "$env_bak"
        chmod 600 "$env_bak"
        echo "[remote] 已备份原 .env -> ${env_bak}" >&2
    fi
    mv -f "${staging}/.env.upload" "${deploy_dir}/.env"
    chmod 600 "${deploy_dir}/.env"
    echo "[remote] 已迁移 .env 到 ${deploy_dir}/.env（权限 600）" >&2
fi

# 首次部署：尚未填写 .env，不启动容器，交由运维按模板填写生产密钥
if [ ! -f "${deploy_dir}/.env" ]; then
    echo "MODE=first_install"
    exit 0
fi

cd "$deploy_dir"
old_tag="$(sed -n 's/^[[:space:]]*IMAGE_TAG=//p' .env | tail -1)"
log_lines="$(docker compose exec -T lingmou-qqbot sh -c 'wc -l < /opt/data/logs/agent.log 2>/dev/null || echo 0' </dev/null 2>/dev/null | tr -d '[:space:]' || echo 0)"
[ -n "$log_lines" ] || log_lines=0

backup_file=""
if [ "$no_backup" != "1" ]; then
    echo "[remote] 停机并备份 data/（无需 sudo，通过容器读取 UID 10000 目录）..." >&2
    docker compose stop >&2 || true
    mkdir -p "${deploy_dir}/backups"
    ts="$(date +%Y%m%d-%H%M%S)"
    backup_file="${deploy_dir}/backups/data-${ts}.tar.gz"
    docker run --rm --network none --entrypoint /bin/sh \
        -v "${deploy_dir}/data:/data:ro" \
        -v "${deploy_dir}/backups:/backups" \
        "lingmou-qqbot:${tag}" \
        -c "tar -czf /backups/data-${ts}.tar.gz -C /data ." </dev/null >&2
    # 清理超出保留份数的旧备份
    ls -1t "${deploy_dir}/backups"/data-*.tar.gz 2>/dev/null | awk -v k="$keep_backups" 'NR > k' | xargs -r rm -f
fi

echo "[remote] 更新 .env 中的 IMAGE_TAG=${tag} 并启动新版本..." >&2
tmp_env="$(mktemp "${deploy_dir}/.env.tmp.XXXXXX")"
chmod 600 "$tmp_env"
awk -v tag="$tag" '
    BEGIN { updated = 0 }
    /^[[:space:]]*IMAGE_TAG=/ { print "IMAGE_TAG=" tag; updated = 1; next }
    { print }
    END { if (!updated) print "IMAGE_TAG=" tag }
' .env > "$tmp_env"
mv -f "$tmp_env" .env

docker compose up -d >&2

echo "MODE=upgrade"
echo "OLD_TAG=${old_tag}"
echo "BACKUP_FILE=${backup_file}"
echo "LOG_LINES=${log_lines}"
}
__remote_main "$@" </dev/null
REMOTE_EOF
)"

DEPLOY_MODE="$(printf '%s\n' "$DEPLOY_META" | sed -n 's/^MODE=//p')"
OLD_TAG="$(printf '%s\n' "$DEPLOY_META" | sed -n 's/^OLD_TAG=//p')"
BACKUP_FILE="$(printf '%s\n' "$DEPLOY_META" | sed -n 's/^BACKUP_FILE=//p')"
LOG_LINES="$(printf '%s\n' "$DEPLOY_META" | sed -n 's/^LOG_LINES=//p')"
case "$DEPLOY_MODE" in
    first_install|upgrade) ;;
    *) die "远端部署脚本没有执行完（MODE 为空或无法识别：'${DEPLOY_MODE}'），.env 和容器可能没更新，请登录服务器检查" ;;
esac

if [ "$DEPLOY_MODE" = "first_install" ]; then
    log "6/6 首次部署准备完成（镜像已导入，尚未启动容器）"
    cat <<EOF

下一步请登录服务器 ${DEPLOY_HOST} 完成首次 .env 配置并启动：
  ssh -p ${DEPLOY_PORT} ${DEPLOY_HOST}
  cd ${DEPLOY_DIR}
  cp .env.example .env && chmod 600 .env && vi .env
  # 将 IMAGE_TAG 设为：${TAG}
  # 填好 QQ_APP_ID、QQ_CLIENT_SECRET、QQBOT_GROUP_OPENIDS、QQBOT_OWNER_OPENID 和 API Key
  docker compose up -d

以后每次升级只需在本地运行：scripts/deploy.sh --pull
EOF
    exit 0
fi

# ---------- 6. 远端上线验收 ----------
log "6/6 验收新版本运行状态"
if ! verify_remote_online "$TAG" "${LOG_LINES:-0}"; then
    if [ -n "$OLD_TAG" ] && [ "$OLD_TAG" != "$TAG" ]; then
        warn "如需立即回滚到上一版本，请执行：scripts/deploy.sh --rollback ${OLD_TAG}"
    fi
    exit 1
fi

log "发布成功"
info "目标服务器：${DEPLOY_HOST}:${DEPLOY_DIR}"
info "发布版本：  ${TAG}（commit ${SHORT}，${TARGET_PLATFORM}）"
[ -n "$OLD_TAG" ] && info "上一版本：  ${OLD_TAG}"
[ -n "$BACKUP_FILE" ] && info "数据备份：  ${BACKUP_FILE}"
if [ -n "$OLD_TAG" ] && [ "$OLD_TAG" != "$TAG" ]; then
    info "回滚命令：  scripts/deploy.sh --rollback ${OLD_TAG}"
fi
