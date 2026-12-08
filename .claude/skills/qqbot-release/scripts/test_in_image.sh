#!/usr/bin/env bash
# 在镜像的 test 阶段跑全部单元测试（本机通常没有 Hermes，跑不了插件测试）。
#   .claude/skills/qqbot-release/scripts/test_in_image.sh [GIT_REF]     # 默认 HEAD，比如 origin/feat/xxx
#   .claude/skills/qqbot-release/scripts/test_in_image.sh --worktree [DIR]  # 当前目录（或 DIR）所在工作区，含未提交的改动；解冲突后用
# 只构建 test 阶段，不打 tag、不出包、不碰服务器。
source "$(dirname "$0")/lib.sh"
cd "$ROOT"

ref="${1:-HEAD}"
work="$(mktemp -d "${TMPDIR:-/tmp}/qqbot-test.XXXXXX")"
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/src"
if [ "$ref" = "--worktree" ]; then
    # 当前目录所在的工作区（解冲突时是 /tmp/wt-N，不一定是脚本所在的仓库）；也可以第二个参数指定目录
    dir="$(git -C "${2:-$OLDPWD}" rev-parse --show-toplevel)" || die "${2:-$OLDPWD} 不在 git 工作区里"
    (cd "$dir" && { git ls-files -z; git ls-files -z --others --exclude-standard; } | xargs -0 tar -cf -) \
        | tar -x -C "$work/src"
    label="工作区 ${dir}（$(git -C "$dir" rev-parse --short HEAD) 加未提交的改动）"
else
    git rev-parse --verify -q "$ref^{commit}" >/dev/null || die "找不到 $ref"
    git archive --format=tar "$ref" | tar -x -C "$work/src"
    label="${ref}（$(git rev-parse --short "$ref")）"
fi

info "在镜像里跑测试：$label"
if ! docker buildx build --platform linux/arm64 --target test --no-cache-filter test --progress=plain \
        "$work/src" >"$work/build.log" 2>&1; then
    keep="${TMPDIR:-/tmp}/qqbot-test-last.log"
    cp "$work/build.log" "$keep"
    grep -E "FAILED|ERROR|Error:|failed to" "$work/build.log" | grep -v "Error parsing dependencies" | tail -30
    if grep -q 'auth.docker.io' "$work/build.log"; then
        info "拉 Docker Hub 失败（多半是代理）：先跑 scripts/prefetch_base.sh 把基础镜像拉到本地再试"
    fi
    die "测试没过或构建失败，完整日志：$keep"
fi
grep -Eo '[0-9]+ passed[^"]*in [0-9.]+s' "$work/build.log" | tail -1 | sed 's/^/[qqbot-release] 测试结果：/'
