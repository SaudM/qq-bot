#!/usr/bin/env bash
# 合并前检查：每个待合并 PR 单独合进 origin/main、以及两两一起合，会不会冲突。在临时 worktree 里试，不改你的工作区。
#   .claude/skills/qqbot-release/scripts/pr_conflicts.sh [PR号 ...]    # 不给就检查所有 open 的 PR
source "$(dirname "$0")/lib.sh"
cd "$ROOT"
git fetch -q origin --prune

if [ $# -gt 0 ]; then prs=("$@"); else
    read -r -a prs <<<"$(gh pr list --state open --json number -q '.[].number' | sort -n | tr '\n' ' ')"
fi
[ "${#prs[@]}" -gt 0 ] || { info "没有 open 的 PR"; exit 0; }

refs=()  # 和 prs 一一对应（macOS 自带 bash 3.2 没有关联数组）
for n in "${prs[@]}"; do
    b="$(gh pr view "$n" --json headRefName -q .headRefName)"
    git fetch -q origin "$b" || die "拉不到 PR #$n 的分支 $b"
    refs+=("origin/$b")
done
ref_of() { local i; for ((i = 0; i < ${#prs[@]}; i++)); do [ "${prs[i]}" = "$1" ] && echo "${refs[i]}"; done; }

wt="$(mktemp -d "${TMPDIR:-/tmp}/qqbot-merge.XXXXXX")"
trap 'git worktree remove --force "$wt" >/dev/null 2>&1 || true' EXIT
git worktree add -q --detach "$wt" origin/main

try() {  # try N [M]：在 origin/main 上依次合入，报告结果
    git -C "$wt" reset -q --hard origin/main
    local n label="#$1"; [ $# -gt 1 ] && label="#$1 + #$2"
    for n in "$@"; do
        if ! git -C "$wt" merge -q --no-edit "$(ref_of "$n")" >/dev/null 2>&1; then
            printf '  %-12s 冲突：%s\n' "$label" "$(git -C "$wt" -c core.quotePath=false diff --name-only --diff-filter=U | tr '\n' ' ')"
            git -C "$wt" merge --abort
            return
        fi
    done
    printf '  %-12s 可以直接合并\n' "$label"
}

info "单独合进 origin/main："
for n in "${prs[@]}"; do try "$n"; done
if [ "${#prs[@]}" -gt 1 ]; then
    info "两两一起合（前一个合完，后一个还能不能合）："
    for ((i = 0; i < ${#prs[@]}; i++)); do for ((j = i + 1; j < ${#prs[@]}; j++)); do try "${prs[i]}" "${prs[j]}"; done; done
fi
