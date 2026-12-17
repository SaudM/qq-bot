#!/usr/bin/env bash
# 一条命令出包：git archive 导出 → 指定平台构建 → 镜像里跑插件测试 → 冒烟测试 → docker save → 发布包。
#
#   scripts/release.sh                      # 默认 linux/arm64
#   PLATFORM=linux/amd64 scripts/release.sh # 构建 linux/amd64
#
# 产物（dist/）：
#   lingmou-qqbot-<tag>-<arch>.tar.gz         镜像（docker save | gzip）
#   lingmou-qqbot-<tag>-release.tar           发布包：镜像 + deploy/ + SHA256SUMS，交给部署方的就是它
#   lingmou-qqbot-<tag>-release.tar.sha256
# tag = <Hermes 版本>-qq-<短 commit>，例如 0.22.4-qq-abc1234。
#
# 冒烟测试只用假的 QQ 凭证，容器跑在 --network none 下：不会连 QQ、不会调中转站，
# 也就不会和线上机器人抢连接。不要把真凭证或 ~/.hermes/.env 接进这个脚本。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PLATFORM="${PLATFORM:-linux/arm64}"
case "$PLATFORM" in
    linux/arm64|linux/amd64) ARCH_SUFFIX="${PLATFORM#linux/}" ;;
    *) printf '\n[release] ERROR: 不支持的 PLATFORM=%s（仅支持 linux/arm64 或 linux/amd64）\n' "$PLATFORM" >&2; exit 1 ;;
esac
REPO=lingmou-qqbot
SMOKE_TIMEOUT=${SMOKE_TIMEOUT:-180}

log() { printf '\n[release] %s\n' "$*"; }
die() { printf '\n[release] ERROR: %s\n' "$*" >&2; exit 1; }

if command -v sha256sum >/dev/null 2>&1; then sha256() { sha256sum "$@"; }; else sha256() { shasum -a 256 "$@"; }; fi

# ---------- 0. 前置检查 ----------
command -v docker >/dev/null || die "找不到 docker"
docker buildx version >/dev/null 2>&1 || die "需要 docker buildx"
git rev-parse --verify -q HEAD >/dev/null || die "仓库还没有提交"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    die "有未提交的改动。发布包只打 HEAD（git archive），先提交再出包。"
fi

HERMES_VERSION="$(sed -n 's/^ARG HERMES_VERSION=//p' Dockerfile)"
[ -n "$HERMES_VERSION" ] || die "Dockerfile 里没有 ARG HERMES_VERSION"
COMMIT="$(git rev-parse HEAD)"
SHORT="$(git rev-parse --short=7 HEAD)"
TAG="${HERMES_VERSION}-qq-${SHORT}"
IMAGE="${REPO}:${TAG}"
PKG="${REPO}-${TAG}"
DIST="$ROOT/dist"
IMAGE_TGZ="$DIST/${PKG}-${ARCH_SUFFIX}.tar.gz"
BUNDLE="$DIST/${PKG}-release.tar"

WORK="$(mktemp -d /tmp/lingmou-qqbot-release.XXXXXX)"
SMOKE_NAME="lingmou-qqbot-smoke-$$"
SMOKE_DATA="$WORK/smoke-data"

cleanup() {
    docker rm -f "$SMOKE_NAME" >/dev/null 2>&1 || true
    # 容器写的文件在 Linux 宿主机上属于 UID 10000，用镜像自己清掉再删目录。
    if [ -d "$SMOKE_DATA" ] && docker image inspect "$IMAGE" >/dev/null 2>&1; then
        docker run --rm --platform "$PLATFORM" --network none --entrypoint /bin/sh -v "$SMOKE_DATA:/d" "$IMAGE" \
            -c 'rm -rf /d/* /d/.[!.]* /d/..?*' >/dev/null 2>&1 || true
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

log "版本 ${TAG}（commit ${COMMIT}），平台 $PLATFORM"

# ---------- 1. 导出干净源码 ----------
mkdir -p "$WORK/src"
git archive --format=tar HEAD | tar -x -C "$WORK/src"
log "git archive HEAD → $WORK/src（$(find "$WORK/src" -type f | wc -l | tr -d ' ') 个文件）"

BUILD_ARGS=(--platform "$PLATFORM" --build-arg "LINGMOU_QQBOT_VERSION=$TAG" --build-arg "GIT_COMMIT=$COMMIT")

# ---------- 2. 插件测试（test 阶段，每次都重跑） ----------
log "构建 test 阶段并跑插件测试"
# --no-cache-filter test：test 阶段每次都真跑，不吃缓存（缓存命中时不会输出 pytest 结果）。
if ! docker buildx build "${BUILD_ARGS[@]}" --target test --no-cache-filter test --progress=plain \
        "$WORK/src" >"$WORK/test-build.log" 2>&1; then
    tail -60 "$WORK/test-build.log"
    die "test 阶段失败（插件测试没过或构建出错），输出见上面"
fi
sed -n '/python -m pytest/,/DONE/p' "$WORK/test-build.log" | sed 's/^#[0-9]* [0-9.]* /    /'
TEST_SUMMARY="$(grep -Eo '[0-9]+ passed[^"]*in [0-9.]+s' "$WORK/test-build.log" | tail -1)"
[ -n "$TEST_SUMMARY" ] || die "没在构建输出里找到 pytest 结果"
log "插件测试：$TEST_SUMMARY"

# ---------- 3. 最终镜像 ----------
log "构建最终镜像 $IMAGE"
docker buildx build "${BUILD_ARGS[@]}" --target runtime -t "$IMAGE" --load "$WORK/src" 2>&1 | tail -3
ARCH="$(docker image inspect -f '{{.Os}}/{{.Architecture}}' "$IMAGE")"
[ "$ARCH" = "$PLATFORM" ] || die "镜像平台是 ${ARCH}，不是 $PLATFORM"
if docker run --rm --platform "$PLATFORM" --network none --entrypoint /opt/hermes/.venv/bin/python "$IMAGE" -c 'import pytest' >/dev/null 2>&1; then
    die "最终镜像里有 pytest，test 阶段的东西漏进来了"
fi
log "镜像平台 ${ARCH}；最终镜像里没有 pytest"

# ---------- 4. 冒烟测试（假凭证 + --network none，启动两次） ----------
# 第 1 次启动：空数据目录首次部署。然后停机，篡改受管文件、放哨兵文件。
# 第 2 次启动：受管文件必须被镜像版本覆盖回来，哨兵文件和 state.db 里的数据必须原样保留。
log "冒烟测试：假凭证，--network none，数据目录 $SMOKE_DATA"
mkdir -p "$SMOKE_DATA"
cat >"$WORK/fake.env" <<'EOF'
QQ_APP_ID=1000000001
QQ_CLIENT_SECRET=SMOKE-FAKE-NOT-A-SECRET
QQ_ALLOW_ALL_USERS=false
QQ_ALLOWED_USERS=SMOKEFAKEOPENID00000000000000001
QQBOT_HOME_CHANNEL=SMOKEFAKEOPENID00000000000000001
LLM_BASE_URL=https://smoke-primary.example.invalid
LLM_MODEL=smoke-primary-model
LLM_API_KEY=smoke-fake-primary-key
LLM_API_MODE=chat_completions
LLM_FALLBACK_BASE_URL=https://smoke-fallback.example.invalid
LLM_FALLBACK_MODEL=smoke-fallback-model
LLM_FALLBACK_API_KEY=smoke-fake-fallback-key
QQBOT_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000A1, SMOKEFAKEGROUP0000000000000000B2
QQBOT_OWNER_OPENID=SMOKEFAKEOWNER000000000000000001
QQBOT_ORDER_PREFIX=smoke_
QQBOT_ORDER_MAX_AGE_DAYS=7
QQBOT_REJECT_KEYWORDS=10000000001,fake.reject@example.invalid
QQBOT_OPEN_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000B2
QQBOT_ADMIN_GROUP_OPENID=SMOKEFAKEADMINGROUP00000000000C3
LMU_KB_API_URL=https://smoke-kb.example.invalid
LMU_KB_API_KEY=smoke-fake-kb-key
LMU_KB_IDS=0123456789abcdef01234567
EOF

helper() {  # 容器停着的时候，以 root 身份在数据目录里做手脚
    docker run --rm --platform "$PLATFORM" --network none --entrypoint /bin/sh -v "$SMOKE_DATA:/opt/data" "$IMAGE" -c "$1"
}

wait_adapter() {  # 等 gateway 用 GroupAdminQQAdapter 建好 qqbot 适配器（agent.log 里那一行）
    local i
    for ((i = 0; i < SMOKE_TIMEOUT; i += 3)); do
        if docker exec "$SMOKE_NAME" grep -q 'Using user plugin adapter GroupAdminQQAdapter' /opt/data/logs/agent.log 2>/dev/null; then
            return 0
        fi
        [ "$(docker inspect -f '{{.State.Running}}' "$SMOKE_NAME")" = true ] || { docker logs "$SMOKE_NAME" 2>&1 | tail -40; die "冒烟容器退出了"; }
        sleep 3
    done
    docker logs "$SMOKE_NAME" 2>&1 | tail -40
    die "${SMOKE_TIMEOUT}s 内没等到 GroupAdminQQAdapter 日志"
}

# 和 deploy/docker-compose.yml 同样的启动方式：env_file、挂 /opt/data、gateway run、不发布端口。
docker create --name "$SMOKE_NAME" --platform "$PLATFORM" --network none --env-file "$WORK/fake.env" \
    -v "$SMOKE_DATA:/opt/data" "$IMAGE" gateway run >/dev/null
docker start "$SMOKE_NAME" >/dev/null
wait_adapter
log "第 1 次启动正常，停机后篡改受管文件、放哨兵"
docker stop -t 30 "$SMOKE_NAME" >/dev/null

SENTINELS="$(helper '
set -e; cd /opt/data
printf "\n# tampered-by-smoke\n" >> config.yaml
printf "welcome_text: tampered\n" > qq_group_admin.yaml
echo "raise SystemExit(\"stale\")" > plugins/platforms/qqbot/stale_from_old_release.py
echo "# tampered" >> plugins/platforms/qqbot/__init__.py
echo "# lingmou-smoke-sentinel" >> .env
echo "{\"next_id\": 8, \"pending\": {\"7\": {\"smoke\": true}}}" > qq_group_admin_pending.json
mkdir -p sessions memories
for d in sessions logs memories; do echo smoke > $d/lingmou-smoke-sentinel.txt; done
mv logs/agent.log logs/agent.log.boot1
/opt/hermes/.venv/bin/python -c "import sqlite3; c=sqlite3.connect(\"state.db\"); c.execute(\"create table lingmou_smoke(x)\"); c.execute(\"insert into lingmou_smoke values (42)\"); c.commit()"
printf "{"
for f in qq_group_admin_pending.json sessions/lingmou-smoke-sentinel.txt logs/lingmou-smoke-sentinel.txt memories/lingmou-smoke-sentinel.txt; do
  printf "\"%s\": \"%s\", " "$f" "$(sha256sum "$f" | cut -d" " -f1)"
done
printf "\".env\": \"line:# lingmou-smoke-sentinel\"}"
')"

docker start "$SMOKE_NAME" >/dev/null
wait_adapter
sleep 5
log "第 2 次启动正常，开始检查"
SYNC_LINES="$(docker logs "$SMOKE_NAME" 2>&1 | grep -c '^\[lingmou-qqbot\] synced' || true)"
docker logs "$SMOKE_NAME" 2>&1 | grep -E '^\[lingmou-(render|qqbot)\]|stage2-hook exited|01-hermes-setup exited' | sed 's/^/    /'
[ "$SYNC_LINES" -eq 2 ] || die "期望 2 次 [lingmou-qqbot] synced，实际 $SYNC_LINES"

docker cp "$WORK/src/scripts/smoke_check.py" "$SMOKE_NAME:/tmp/smoke_check.py"
# Some Docker Desktop / bind-mount combinations make host-copied /tmp files unreadable to hermes (EACCES).
# Move the checker into the hermes-owned data mount, run it there, then remove it before the data assertions.
docker exec "$SMOKE_NAME" cp /tmp/smoke_check.py /opt/data/.smoke_check.py
docker exec "$SMOKE_NAME" chown hermes:hermes /opt/data/.smoke_check.py
docker exec "$SMOKE_NAME" chmod 600 /opt/data/.smoke_check.py
if ! docker exec -u hermes -w /opt/hermes -e LINGMOU_SMOKE_SENTINELS="$SENTINELS" "$SMOKE_NAME" \
        /opt/hermes/.venv/bin/python /opt/data/.smoke_check.py 2>"$WORK/smoke_check.err"; then
    tail -20 "$WORK/smoke_check.err"
    die "冒烟检查失败"
fi
docker exec "$SMOKE_NAME" rm -f /opt/data/.smoke_check.py
docker exec "$SMOKE_NAME" sh -c '
set -e; cd /opt/data
test ! -e plugins/platforms/qqbot/stale_from_old_release.py
/opt/hermes/.venv/bin/python -c "import sqlite3; assert sqlite3.connect(\"state.db\").execute(\"select x from lingmou_smoke\").fetchone() == (42,)"
echo "[PASS] untouched: state.db（停机时写入的数据还在）"
echo "[PASS] sync: 旧版本残留的插件文件已删除"
stat -c "    %U:%G %a %n" /opt/data config.yaml qq_group_admin.yaml plugins/platforms/qqbot .env state.db
grep -h "Using user plugin adapter" logs/agent.log | tail -1 | cut -c1-160 | sed "s/^/    /"
grep -hi "shadows the bundled copy" logs/agent.log | tail -1 | cut -c1-200 | sed "s/^/    /"
' || die "冒烟检查失败"
docker stop -t 30 "$SMOKE_NAME" >/dev/null

# ---- 缺变量时必须拒绝启动：退出码 78，日志写明缺哪个变量，Hermes 一点都没起来，数据目录没被改 ----
log "冒烟测试：缺少必填变量时拒绝启动"
before="$(helper 'cd /opt/data && sha256sum config.yaml qq_group_admin.yaml')"
refuse_case() {  # $1 = 说明, $2 = 期望日志里出现的文字, $3... = 额外的 docker -e 参数
    local what="$1" want="$2" name="${SMOKE_NAME}-refuse"; shift 2
    grep -vE '^QQBOT_' "$WORK/fake.env" >"$WORK/refuse.env"
    docker create --name "$name" --platform "$PLATFORM" --network none --env-file "$WORK/refuse.env" "$@" \
        -v "$SMOKE_DATA:/opt/data" "$IMAGE" gateway run >/dev/null
    docker start "$name" >/dev/null
    local i
    for ((i = 0; i < 60; i++)); do
        [ "$(docker inspect -f '{{.State.Running}}' "$name")" = false ] && break
        sleep 1
    done
    local status code logs
    status="$(docker inspect -f '{{.State.Status}}' "$name")"
    code="$(docker inspect -f '{{.State.ExitCode}}' "$name")"
    logs="$(docker logs "$name" 2>&1)"
    docker rm -f "$name" >/dev/null
    echo "$logs" | grep -E '^\[lingmou-' | sed 's/^/    /'
    [ "$status" = exited ] && [ "$code" = 78 ] || die "${what}：期望容器退出、退出码 78，实际 status=$status exit=$code"
    echo "$logs" | grep -qF -- "$want" || die "${what}：日志里没有「${want}」"
    echo "$logs" | grep -qF '容器拒绝启动' || die "${what}：日志里没有「容器拒绝启动」"
    if echo "$logs" | grep -qE 'cont-init: info: running|Hermes Gateway Starting|\[stage2\]'; then
        die "${what}：拒绝启动前 Hermes 已经开始初始化了"
    fi
    echo "[PASS] ${what}：退出码 78，Hermes 没有启动"
}
refuse_case "缺 QQBOT_OWNER_OPENID" "缺少必填环境变量 QQBOT_OWNER_OPENID" \
    -e QQBOT_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000A1
refuse_case "QQBOT_GROUP_OPENIDS 只有空白和逗号" "缺少必填环境变量 QQBOT_GROUP_OPENIDS" \
    -e "QQBOT_GROUP_OPENIDS= , " -e QQBOT_OWNER_OPENID=SMOKEFAKEOWNER000000000000000001
refuse_case "缺 LLM_BASE_URL" "缺少必填环境变量 LLM_BASE_URL" \
    -e QQBOT_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000A1 -e QQBOT_OWNER_OPENID=SMOKEFAKEOWNER000000000000000001 -e LLM_BASE_URL=
refuse_case "订单天数填 0" "QQBOT_ORDER_MAX_AGE_DAYS 要填" \
    -e QQBOT_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000A1 -e QQBOT_OWNER_OPENID=SMOKEFAKEOWNER000000000000000001 -e QQBOT_ORDER_MAX_AGE_DAYS=0
refuse_case "负责人群也写进了客户群" "QQBOT_ADMIN_GROUP_OPENID 不能同时写在 QQBOT_GROUP_OPENIDS 里" \
    -e QQBOT_GROUP_OPENIDS=SMOKEFAKEGROUP0000000000000000A1 -e QQBOT_OWNER_OPENID=SMOKEFAKEOWNER000000000000000001 \
    -e QQBOT_ADMIN_GROUP_OPENID=SMOKEFAKEGROUP0000000000000000A1
refuse_case "两个必填的 QQBOT 变量都没填" "缺少必填环境变量 QQBOT_GROUP_OPENIDS"
after="$(helper 'cd /opt/data && sha256sum config.yaml qq_group_admin.yaml')"
[ "$before" = "$after" ] || die "拒绝启动时数据目录里的配置被改了"
echo "[PASS] 拒绝启动时没有改动数据目录里的配置"

docker rm -f "$SMOKE_NAME" >/dev/null
log "冒烟测试通过"

# ---------- 5. 镜像包 + 发布包 ----------
mkdir -p "$DIST"
log "docker save | gzip → $IMAGE_TGZ"
docker save "$IMAGE" | gzip -n -6 >"$IMAGE_TGZ.partial"
mv "$IMAGE_TGZ.partial" "$IMAGE_TGZ"

STAGE="$WORK/bundle/$PKG"
mkdir -p "$STAGE"
cp "$WORK/src/deploy/docker-compose.yml" "$WORK/src/deploy/.env.example" "$WORK/src/deploy/部署说明.md" \
   "$WORK/src/deploy/发布检查清单.md" "$STAGE/"
cp "$IMAGE_TGZ" "$STAGE/"
BASE_IMAGE="$(sed -n 's/^ARG HERMES_IMAGE=//p' "$WORK/src/Dockerfile")"
cat >"$STAGE/VERSION" <<EOF
IMAGE_TAG=$TAG
image=$IMAGE
commit=$COMMIT
base=$BASE_IMAGE
platform=$PLATFORM
built=$(date -u +%Y-%m-%dT%H:%M:%SZ)
tests=$TEST_SUMMARY
EOF
(cd "$STAGE" && LC_ALL=C find . -type f ! -name SHA256SUMS | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r f; do sha256 "$f"; done >SHA256SUMS)
# 镜像已经 gzip 过，外层用不压缩的 tar。
tar -cf "$BUNDLE.partial" -C "$WORK/bundle" "$PKG"
mv "$BUNDLE.partial" "$BUNDLE"
(cd "$DIST" && sha256 "$(basename "$BUNDLE")" >"$(basename "$BUNDLE").sha256")

log "完成"
echo "  镜像：  $IMAGE"
echo "  测试：  $TEST_SUMMARY"
ls -l "$IMAGE_TGZ" "$BUNDLE" "$BUNDLE.sha256" | awk '{printf "  %-12s %s\n", $5, $NF}'
echo "  sha256："
sed 's/^/    /' "$STAGE/SHA256SUMS"
sed 's/^/    /' "$BUNDLE.sha256"
