#!/usr/bin/env bash
# 本机走代理时，buildx 拉 Docker Hub token 常报 `failed to fetch oauth token: Post "https://auth.docker.io/token": EOF`，
# 而 docker pull 走的是 Docker Desktop 的代理能通。先用 docker pull 按 digest 把 Dockerfile 钉死的基础镜像拉到本地，
# buildx 就不用再去 Docker Hub 了。
#   .claude/skills/qqbot-release/scripts/prefetch_base.sh
source "$(dirname "$0")/lib.sh"
image="$(sed -n 's/^ARG HERMES_IMAGE=//p' "$ROOT/Dockerfile" | head -1)"
[ -n "$image" ] || die "Dockerfile 里没找到 ARG HERMES_IMAGE"
info "拉基础镜像 ${image}（约 4.5 GB，第一次要几分钟）"
docker pull -q --platform linux/arm64 "$image"
docker image ls --digests --format '{{.Repository}} {{.Digest}} {{.Size}}' | grep -F "${image##*@}" | sed 's/^/[qqbot-release] 本地已有：/'
