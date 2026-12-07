# 灵眸 QQ 群机器人：官方 Hermes 镜像 + 群管理插件 + 受管配置。
# 出包请用 scripts/release.sh（它负责 tag、测试、冒烟测试和打包），不要手动 docker build。
#
# 基础镜像用 digest 钉死。Docker Hub 上的 tag 叫 v0.22.4（带 v），对应 Hermes 0.22.4 (2026.9.24)，
# 内置 qqbot 插件和本机 Homebrew hermes-agent 0.22.4_1 逐文件一致。
# 升级 Hermes：同时改 HERMES_VERSION 和 HERMES_IMAGE（tag + digest），重跑测试和冒烟测试。
ARG HERMES_VERSION=0.22.4
ARG HERMES_IMAGE=nousresearch/hermes-agent:v0.22.4@sha256:7a69201726bc64db2072a1371557137c23312d29705cda2b8ea2a0214a50a4cf

# ---- managed：把受管文件放进镜像 ----
FROM ${HERMES_IMAGE} AS managed
ARG HERMES_VERSION
ARG LINGMOU_QQBOT_VERSION=dev
ARG GIT_COMMIT=unknown

# /opt/lingmou-qqbot/
#   templates/   config.yaml、qq_group_admin.yaml 模板（不含群号、群主、关键词），knowledge.md 官方文档知识
#   plugin/      群管理插件（不含 tests/）
#   render_managed_config.py  按 .env 的 QQBOT_* 变量从模板生成最终配置
#   stage2-hook  每次启动：生成配置 → 覆盖到 /opt/data；缺变量或缺知识文件就停止容器
COPY config/config.yaml config/qq_group_admin.yaml config/knowledge.md /opt/lingmou-qqbot/templates/
COPY plugin/ /opt/lingmou-qqbot/plugin/
COPY docker/render_managed_config.py docker/stage2-hook /opt/lingmou-qqbot/
RUN rm -rf /opt/lingmou-qqbot/plugin/tests \
    && find /opt/lingmou-qqbot -name __pycache__ -prune -exec rm -rf {} + \
    && chown -R root:root /opt/lingmou-qqbot \
    && chmod -R u=rwX,go=rX /opt/lingmou-qqbot \
    && chmod 0755 /opt/lingmou-qqbot/stage2-hook

# s6-overlay 的官方钩子：在 stage 2 最开始、所有 cont-init 脚本和服务之前，以 root 运行。
ENV S6_STAGE2_HOOK=/opt/lingmou-qqbot/stage2-hook
ENV LINGMOU_QQBOT_VERSION=${LINGMOU_QQBOT_VERSION}
LABEL org.opencontainers.image.title="lingmou-qqbot" \
      org.opencontainers.image.description="灵眸 QQ 群机器人（Hermes ${HERMES_VERSION} + 群管理插件）" \
      org.opencontainers.image.version="${LINGMOU_QQBOT_VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT}"

# ---- test：只在出包时构建，pytest 不进最终镜像 ----
# 插件测试放到插件目录旁边，测的就是要发出去的那份代码；渲染测试用镜像里的模板。
FROM managed AS test
COPY plugin/tests/ /opt/lingmou-qqbot/plugin/tests/
COPY docker/tests/ /opt/lingmou-qqbot/tests/
# 菜单 / 指令面板同步脚本不进最终镜像（由发布负责人在本机运行），只在这里跑它的测试。
COPY scripts/sync_qq_menus.py config/qq_menus.yaml /opt/lingmou-qqbot/
# 知识库导入脚本同理（#16），只测解析。
COPY scripts/push_kb_knowledge.py /opt/lingmou-qqbot/
# deploy.sh 也只为测试带上：测试按 ssh 的方式跑它里面的远端脚本（#33）。
COPY scripts/deploy.sh /opt/lingmou-qqbot/
RUN /opt/hermes/.venv/bin/python -m ensurepip --default-pip >/dev/null \
    && /opt/hermes/.venv/bin/python -m pip install --no-cache-dir --disable-pip-version-check -q pytest==9.2.0
RUN cd /opt/lingmou-qqbot \
    && /opt/hermes/.venv/bin/python -m pytest -p no:cacheprovider -q plugin/tests tests

# ---- runtime：最终镜像（默认 target，放最后） ----
FROM managed AS runtime
CMD ["gateway", "run"]
