以下内容摘自灵眸官方文档（国际站 docs.lmuai.ai、国内站 docs.lmuai.com），只用这里写到的内容回答。每条答案末尾的方括号链接是来源，回答时原样附上。国内站用户把链接里的 `docs.lmuai.ai/cn` 换成 `docs.lmuai.com`，就是同一篇的国内站版本。

## 精选问答

### 国内站和国际站

问：国内站和国际站有什么区别？该用哪个？
答：国内站 `https://api.lmuai.com` 面向中国大陆，网关在境内，国内直连不用代理，国产大模型从这里调用，文档是 [docs.lmuai.com](https://docs.lmuai.com)。国际站 `https://api.lmuai.ai` 是「全量模型」，境外直连，文档是 [docs.lmuai.ai](https://docs.lmuai.ai)。两个站的接口地址规则一样，只是换域名：Anthropic 协议不带 /v1，OpenAI 协议带 /v1，Gemini 原生走 `/v1beta/models/...`。同一把 Key 能不能两站通用、两个站各能用哪些模型，文档里没写，以后台为准，或 @群主 或 @管理员。[快速开始（国内站）](https://docs.lmuai.com/docs/guide/getting-started)

问：人在国内怎么连？要代理吗？
答：用国产大模型的，用国内站 `https://api.lmuai.com`，网关在中国境内，国内网络直接调用，不用 VPN 或代理，挂着代理时出口 IP 自动切换，反而容易断流。要用国外模型（如 Claude、GPT、Gemini）的，得用国际站 `https://api.lmuai.ai`：人在国内，在国际站网页上购买、充值时要挂代理；买好以后在工具里调用 API 不用挂代理，Base URL 不稳定、断流时关掉代理重试。见下一条。[常见问题（国内站）](https://docs.lmuai.com/docs/guide/faq)

问：提示国际模型不可用、「模型不可用」或「当前地区不可用」怎么办？
答：国内站只有国产大模型，在国内站选国外模型会提示不可用，要改用国际站 `https://api.lmuai.ai`。人在国内打开国际站网页购买、充值时要挂代理：不挂代理时网页有时也能打开，但会提示不可用，挂上代理再试。买好以后在工具里调用 API 不用挂代理。如果购买时挂了代理还提示，或者是调用时报「模型不可用 / No available accounts」，看下面「能用哪些模型」那条，检查 Key 所属分组。[快速开始（国内站）](https://docs.lmuai.com/docs/guide/getting-started)（挂代理这部分是客服团队补充的，文档里还没写，回答时不用提这句括号里的话）

### 开通与接入

问：怎么注册、开通、创建 API Key？
答：① 在你要用的站注册（国际站 [api.lmuai.ai](https://api.lmuai.ai)，国内站 [api.lmuai.com](https://api.lmuai.com)），填邮箱和密码；② 登录后点左侧菜单「充值/订阅」，订阅套餐（按月享用固定额度）或直接充值余额；③ 点左侧菜单「API 密钥」→「创建密钥」，名称随意，记下 sk- 开头的密钥；④ 在工具里填好请求地址和密钥即可使用。[快速开始](https://docs.lmuai.ai/cn/docs/guide/getting-started)

问：请求地址（Base URL）怎么填？
答：先按你用的站选域名，国际站 `https://api.lmuai.ai`，国内站 `https://api.lmuai.com`。Anthropic 协议填域名本身，不带 /v1（`https://api.lmuai.ai` 或 `https://api.lmuai.com`），用于 Claude Code、Cherry Studio、Trae、官方 anthropic SDK 等；OpenAI 协议要带 /v1（`https://api.lmuai.ai/v1` 或 `https://api.lmuai.com/v1`），用于 Cursor、Cline、OpenCode、官方 openai SDK 等；Gemini 原生协议用域名加 `/v1beta/models/...`。三种协议用同一把 sk- 密钥。填错协议会报 401 或 404。Codex CLI / Codex App 的 config.toml 照 Codex 教程模板填，不套用这里的 /v1。[接入协议](https://docs.lmuai.ai/cn/docs/guide/api-protocols)

问：Claude Code 怎么接？
答：Claude Code 走 Anthropic 协议，地址不带 /v1：国际站填 `https://api.lmuai.ai`，国内站填 `https://api.lmuai.com`，密钥填 sk- 开头的灵眸密钥，模型 ID 填在 settings.json 的 "model" 字段。推荐用 CC Switch 一键导入，也可以照教程手动配置。[快速开始](https://docs.lmuai.ai/cn/docs/guide/getting-started)，教程：[CC Switch 一键导入](https://docs.lmuai.ai/cn/docs/tools/cc-switch)、[Claude Code CLI](https://docs.lmuai.ai/cn/docs/tools/claude-code)

问：Codex CLI / Codex App 怎么接？
答：按对应教程写好 ~/.codex/config.toml：Codex 的 base_url 以教程模板为准，模板里不带 /v1：国际站是 `https://api.lmuai.ai`，国内站是 `https://api.lmuai.com`（常见问题第 10 条的模板也一样），密钥写在配置里的请求头（http_headers）中，不需要第三方配置工具。之前登录过官方或其他平台账号的，先退出再配置。教程：[Codex CLI（Mac/Linux）](https://docs.lmuai.ai/cn/docs/tools/codex-cli-mac)、[Codex CLI（Windows）](https://docs.lmuai.ai/cn/docs/tools/codex-cli-windows)、[Codex App 桌面版](https://docs.lmuai.ai/cn/docs/tools/codex-app)；来源：[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：能用哪些模型？和用哪种协议有关吗？
答：能调哪些模型由 API Key 所属分组（你买的套餐）决定，和协议无关。当前 Key 实际能用的模型，在后台「API 密钥」详情或「可用模型」页查看；调用分组外的模型会报「模型不可用 / No available accounts」。全部模型 ID 和按场景选型见 [模型广场](https://docs.lmuai.ai/cn/docs/guide/models)。[接入协议](https://docs.lmuai.ai/cn/docs/guide/api-protocols)

问：模型 ID 填在哪里？
答：到模型广场点模型卡片复制 ID：Claude Code 填 settings.json 的 "model" 字段；Codex CLI 填 ~/.codex/config.toml 的 model = "..."；Cherry Studio、VS Code 插件在模型下拉框里粘贴。[模型广场](https://docs.lmuai.ai/cn/docs/guide/models)

问：Claude Max 分组的密钥能用在哪？
答：只能在 Claude Code（CLI、桌面版、VS Code 插件）里用，只走 Anthropic 协议（`https://api.lmuai.ai` 或 `https://api.lmuai.com`，不带 /v1）；不能用在 Codex CLI、Cursor、Cherry Studio 等走 OpenAI 协议的工具上，也不能填 /v1 地址。要在 OpenAI 协议工具里用，请改用按量充值或普通订阅分组的密钥。[接入协议](https://docs.lmuai.ai/cn/docs/guide/api-protocols)

问：人在国外能直连吗？要代理吗？
答：能直连，不需要代理。api.lmuai.ai 是国际站网关，境外网络可以直接调用，不用 VPN 或代理。反过来，挂着代理时出口 IP 自动切换，容易造成断流，直连最快也最稳。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

### 报错

问：报 401 是什么意思？
答：401 是密钥没通过校验，不要直接重试，先改配置。① Incorrect API key provided：请求还在走 OpenAI 官方、没走灵眸，确认已按教程创建或替换 config.toml，重启 IDE，之前登录过官方或其他平台的先退出账号；② API_KEY_REQUIRED：请求压根没带密钥，多见于新版 Codex，按常见问题第 10 条删掉 config.toml 里的 requires_openai_auth = true，改在 http_headers 里写 Authorization = "Bearer 你的密钥"；③ 也可能是 Base URL 和协议不匹配、密钥写错或被禁用、IDE 没重启。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)、[错误码速查](https://docs.lmuai.ai/cn/docs/guide/errors)

问：报 429 是什么意思？
答：常见的「exceeded retry limit, last status: 429」是当日额度用完了：到「我的订阅」确认；要增加额度，购买不同规格的套餐，再在后台 API 密钥里切到新套餐的分组。注意买相同套餐是续期，不是增量。429 也可能是并发、RPM 或上游额度受限，这时降低并发和 RPM，指数退避后有限次重试。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)、[错误码速查](https://docs.lmuai.ai/cn/docs/guide/errors)

问：其他状态码分别是什么意思？
答：400 请求体、参数或模型 ID 不合法，改请求，重试没用；402 余额不足，充值或减少任务量；403 分组没开通该能力（如图片生成）或余额、订阅、权限不足，ACCESS_DENIED 多半是 IP 白名单或黑名单拦截；404 OpenAI 地址漏了 /v1、Anthropic 地址多了 /v1、Gemini 没用 `/v1beta/models/...`，或该接口不支持当前分组；413 图生图请求体太大，压缩图片；500 内部或容量错误，记下请求 ID 后有限次重试；502 上游暂时失败，退避重试；503 无可用上游或上游过载，也可能是环境变量覆盖了密钥；504 网关或上游超时，重新发起请求。能重试的是 429、502、503、504 和网络中断，建议 2～3 次；400、401 和余额、权限、参数错误要先改请求。[错误码速查](https://docs.lmuai.ai/cn/docs/guide/errors)

问：报 503 No available accounts 怎么办？
答：常见原因是 ~/.zshrc 或 ~/.bashrc 里设了 ANTHROPIC_AUTH_TOKEN、ANTHROPIC_BASE_URL、ANTHROPIC_MODEL 环境变量，覆盖了 IDE 里配置的密钥。删掉这几行后执行 source ~/.zshrc 并重启 IDE；或者把它们挪到单独的 ~/.claude_env 文件，只在启动 Claude Code 时用 source ~/.claude_env && claude 加载。另外，调用了不在你分组里的模型也会报 No available accounts。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：报 stream disconnected before completion（断流）怎么办？
答：通常是本地网络不稳定，或开了 VPN、系统代理导致出口 IP 切换。关掉代理直连后重试，必要时换更稳定的网络。人在国内用国际站也一样，调用 API 不用挂代理，只有在国际站网页上购买、充值时才要挂。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：报 400 Invalid signature in thinking block？
答：同一段对话里跨分组切换了 Claude 模型，新分组的上游验证不了旧对话里的思考签名，重试也没用。切换分组时新开对话，或同一会话固定用一个分组。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：报 400 Unknown parameter: 'tools[0].n'？
答：图片接口不接受 tools 参数：删掉请求里的 tools 字段；要一次生成多张，把 n 放在顶层（只有 `/v1/images/generations` 支持）。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：Windows 提示「禁止运行脚本」或「CODEX 无法识别为 cmdlet」？
答：前者在终端运行 Set-ExecutionPolicy RemoteSigned -Scope CurrentUser，再开新终端；后者是 Node.js 没装好，重新安装 Node.js 20+ 后重开终端。[常见问题](https://docs.lmuai.ai/cn/docs/guide/faq)

问：排查报错前要准备什么？
答：记下响应头里的请求 ID 和完整报错文本，这是定位问题最有用的信息。在群里 @群主 或 @管理员 求助时附上请求 ID 和完整报错文本，不要发送完整的 API Key。[错误码速查](https://docs.lmuai.ai/cn/docs/guide/errors)

### 余额、用量与 Token

问：怎么查余额和用量？
答：控制台「用量统计」可以看按日、按月的调用次数、Token 消耗、费用明细和各模型占比；订阅的当日额度在「我的订阅」里看。也可以用 sk- 密钥调接口查询这把 Key 的剩余额度，见 [用 API Key 查询余额](https://docs.lmuai.ai/cn/docs/api/balance)。[如何使用 Token](https://docs.lmuai.ai/cn/docs/guide/how-to-use-token)

问：订阅套餐和直接充值有什么区别？
答：订阅套餐按月享用固定额度；直接充值是按需充值余额，灵活使用各类模型。国产模型都支持用账户余额调用。[快速开始](https://docs.lmuai.ai/cn/docs/guide/getting-started)、[模型广场](https://docs.lmuai.ai/cn/docs/guide/models)

问：Token 能设哪些限制？个人 Token 和渠道 Token 有什么区别？
答：创建 Token 时可设总额度（留空表示不限）、每分钟请求数、模型白名单。在 Token 管理页可以手动重置已用额度；删除 Token 后立即失效，已发出的请求不受影响。个人 Token 绑定你的账号、用你的额度；渠道 Token 由管理员分配，额度独立管理。[如何使用 Token](https://docs.lmuai.ai/cn/docs/guide/how-to-use-token)

### 密钥安全

问：怎么给 API Key 设置 IP 白名单？
答：控制台 → API Keys → 编辑（或新建），在「IP 白名单」「IP 黑名单」里每行填一条，支持单个 IP 和 CIDR 网段，IPv4、IPv6 都可以。白名单为空不限制来源；不为空时只放行列表里的 IP；黑名单命中即拒绝，优先级高于白名单。要填公网出口 IP，不是内网地址，开 VPN 或换网络后出口 IP 会变。被拦截时返回 403 ACCESS_DENIED；格式错误的规则会被静默忽略。[Key 安全](https://docs.lmuai.ai/cn/docs/guide/key-security)

问：担心 Key 泄漏怎么办？
答：一旦怀疑泄漏，第一时间在控制台重置或删除该 Key。生产用的 Key 建议配 IP 白名单；开发调试的 Key 至少设总额度上限；还可以配合限流、总额度、模型白名单一起用。[Key 安全](https://docs.lmuai.ai/cn/docs/guide/key-security)

### 数据与稳定性

问：我的数据会被留存吗？
答：请求和响应内容（prompt 与模型回复）不持久化，转发完成即从内存释放，不用于人工分析或模型训练，也不出售给第三方。会保留的是调用元数据（时间、模型、token、耗时、状态码）和错误日志（可能含截断的请求片段），都存在中国国内，保留期限见数据与隐私页。账户数据（邮箱、手机号、订单、API Key）只存在国内，不跨境。请求内容要经海外通道才能到达模型提供方，全程 TLS 加密，海外节点不存数据、不带用户身份。请不要通过 API 发送国家秘密、商业秘密、身份证号等高敏感数据。[数据与隐私](https://docs.lmuai.ai/cn/docs/guide/privacy)

问：服务稳定吗？偶尔失败怎么办？
答：同一模型背后接入多条独立通道，持续探测健康度，主通道返回 5xx、限流或超时时自动切到备用通道；流式响应中断时，对支持的协议会尝试续传。切换会带来毫秒到秒级的额外延迟，失败请求只做有限次重试。任何系统都做不到 100% 可用，如果同一类请求 5 分钟内多次失败，记下请求 ID，@群主 或 @管理员 反馈。各档位的可用性目标见 [稳定性架构](https://docs.lmuai.ai/cn/docs/guide/reliability)。

### 合规与发票

问：灵眸有备案吗？
答：已完成 ICP 备案（主域名 lmuai.com：京ICP备2020034311号-7）、公安联网备案（京公网安备11010602202500号）和人工智能服务备案（Beijing-LMUAI-20251201S0138）。企业档还支持签订采购合同、开具增值税发票、签署数据处理协议（DPA）。[合规与备案](https://docs.lmuai.com/docs/guide/compliance)

问：能开增值税发票吗？
答：企业档支持开具增值税发票，抬头与税号在下单或商务对接时提交。发票问题请联系商务微信 18599001010。[合规与备案](https://docs.lmuai.com/docs/guide/compliance)

### 推荐有奖与企业方案

问：推荐返佣怎么算？
答：登录后台点左侧「推荐有奖」，拿到专属邀请链接和邀请码。新用户通过链接注册或注册时填邀请码，就和你终身绑定，之后他每次充值或订阅你都有佣金。佣金按被邀请人实际消费进度逐步释放（充值按余额消费进度，订阅按生效天数），可以转入余额，也可以申请提现到微信、支付宝或银行卡。返佣比例和新人赠金以 [推荐有奖](https://docs.lmuai.ai/cn/docs/guide/referral) 页为准。

问：有企业方案吗？
答：有，面向已把 AI 调用接入产品或内部流程的团队，独立于个人套餐，覆盖 Claude（Anthropic）和 GPT（OpenAI），分企业标准版和企业旗舰版。所有企业套餐都有多源路由和自动故障转移、可用性目标和月度可用性报告、使用明细 API、不留存 prompt 与响应内容、采购合同和增值税发票。企业套餐可以和个人套餐在同一账号并存，按 Key 所属分组路由；Claude 和 GPT 都要的话分别订购。不承接涉政、涉黄、涉赌、涉诈骗的调用。具体套餐、价格和商务联系方式见 [企业方案](https://docs.lmuai.ai/cn/docs/enterprise)。

## 链接目录

遇到下面这些工具或接口怎么配、怎么调的问题，给出对应链接，不展开具体步骤。

### 工具配置

- CC Switch 一键导入：用 CC Switch 桌面工具把灵眸配置一键导入 Claude Code → https://docs.lmuai.ai/cn/docs/tools/cc-switch
- Claude Code CLI：Claude Code 命令行版接入，含 settings.json、指定模型、国产模型、1M 上下文和常见报错 → https://docs.lmuai.ai/cn/docs/tools/claude-code
- Claude Code 桌面版：Claude Code 桌面客户端开启 Developer Mode 后配置第三方推理端点 → https://docs.lmuai.ai/cn/docs/tools/claude-code-desktop
- Claude Code 插件（VS Code / Cursor / Trae / Antigravity）：在编辑器里装 Claude Code 插件接入，和 CLI 共用 settings.json → https://docs.lmuai.ai/cn/docs/tools/claude-code-vscode
- Claude Code 配置 GPT 模型：在 Claude Code 里用 GPT 模型的前提、settings.json 和 /model 切换 → https://docs.lmuai.ai/cn/docs/tools/claude-code-gpt
- Codex CLI（Mac/Linux）：Mac、Linux 安装 Codex CLI 并写 config.toml 接入 → https://docs.lmuai.ai/cn/docs/tools/codex-cli-mac
- Codex CLI（Windows）：Windows 安装 Codex CLI 并写 config.toml 接入 → https://docs.lmuai.ai/cn/docs/tools/codex-cli-windows
- Codex CLI（服务器）：在 WSL2 或 SSH 远程服务器上部署 Codex CLI → https://docs.lmuai.ai/cn/docs/tools/codex-cli-server
- Codex App 桌面版：Codex 桌面客户端配置 base URL 与密钥，Windows、Mac 可用 → https://docs.lmuai.ai/cn/docs/tools/codex-app
- Codex App 生图（api-image Skill）：给 Codex App 装 api-image Skill，在 API 模式下生图 → https://docs.lmuai.ai/cn/docs/tools/codex-api-image
- Codex 插件（VS Code / Cursor / Trae）：在编辑器里装 Codex 插件，走 OpenAI 兼容接口 → https://docs.lmuai.ai/cn/docs/tools/vscode-plugin
- Cursor 接入第三方 API 配置：用 Override OpenAI Base URL 让 Cursor 的 Chat 面板走灵眸 → https://docs.lmuai.ai/cn/docs/tools/cursor
- Trae 接入第三方 API 配置：Trae 不装插件，在设置里添加 Anthropic 服务商模型 → https://docs.lmuai.ai/cn/docs/tools/trae
- OpenCode：在 OpenCode 里把灵眸配置成 OpenAI 或 Anthropic 兼容的 provider → https://docs.lmuai.ai/cn/docs/tools/opencode
- Cherry Studio：在 Cherry Studio 桌面客户端里配置 Claude、国产、OpenAI 等模型渠道 → https://docs.lmuai.ai/cn/docs/tools/cherry
- Chatbox：Chatbox 全平台（电脑、手机、网页）接入，两种协议都支持 → https://docs.lmuai.ai/cn/docs/tools/chatbox
- Chatbox 手机版：Chatbox iOS、Android 分步配置 → https://docs.lmuai.ai/cn/docs/tools/chatbox-mobile
- IDEA Kilo Code：在 IntelliJ IDEA 里用 Kilo Code 插件接入 → https://docs.lmuai.ai/cn/docs/tools/kilo-code-idea
- CodeBuddy：在腾讯云代码助手 CodeBuddy 里用 models.json 接入 → https://docs.lmuai.ai/cn/docs/tools/codebuddy
- WorkBuddy：在腾讯 WorkBuddy 里用「自定义模型」接入 → https://docs.lmuai.ai/cn/docs/tools/workbuddy
- Crush：在终端编程工具 Crush 里添加自定义 provider → https://docs.lmuai.ai/cn/docs/tools/crush
- ZCode：在 ZCode 里添加自定义供应商，同时填两种协议地址 → https://docs.lmuai.ai/cn/docs/tools/zcode
- Hermes Agent：编辑 Hermes Agent 的 config.yaml 接入 → https://docs.lmuai.ai/cn/docs/tools/hermes
- Obsidian：在 Obsidian 里用 Claudian 或 Copilot 插件接入 → https://docs.lmuai.ai/cn/docs/tools/obsidian

### 开放 API

- 用 API Key 查询余额：用 sk- 密钥查询这把 Key 的剩余额度和可用状态 → https://docs.lmuai.ai/cn/docs/api/balance
- 导出 Usage 使用明细：登录换取 JWT 后拉取和控制台一致的使用明细 → https://docs.lmuai.ai/cn/docs/api/usage-export
- 灵眸账号登录接入：让自己的网站或应用支持「使用灵眸 AI 账号登录」 → https://docs.lmuai.ai/cn/docs/api/lmu-account-login
- Claude 联网搜索 API：在 Anthropic Messages 请求里调用 Claude 联网搜索 → https://docs.lmuai.ai/cn/docs/api/claude-web-search
- Gemini 联网搜索 API：在 Gemini 原生接口里开启 Google Search 联网搜索 → https://docs.lmuai.ai/cn/docs/api/gemini-search
- Gemini 生图 API：用 Gemini 原生接口做文生图、图片编辑和图生图 → https://docs.lmuai.ai/cn/docs/api/gemini-image
- Gemini 批量生图 API：异步批量提交 Gemini 图片任务、查询和下载 → https://docs.lmuai.ai/cn/docs/api/gemini-image-batch
- GPT 生图 API：用 OpenAI Images 兼容接口做文生图和图片编辑 → https://docs.lmuai.ai/cn/docs/api/gpt-image
- Grok 生图 API：用 OpenAI Images 兼容接口调用 Grok 图片模型 → https://docs.lmuai.ai/cn/docs/api/grok-image
- 视频生成 API：两套异步视频接口怎么选，以及鉴权、任务流程、计费和错误码等通用规则 → https://docs.lmuai.ai/cn/docs/api/video-generation
- Seedance 视频生成 API：调用 Seedance（火山方舟）视频生成，创建、查询、取消任务 → https://docs.lmuai.ai/cn/docs/api/seedance-video
- 千问万相视频生成 API：调用千问万相（阿里云百炼）视频生成，创建任务并轮询结果 → https://docs.lmuai.ai/cn/docs/api/wan-video
- MiniMax 语音合成 API：通过 OpenAI /v1/audio/speech 协议调用 MiniMax 语音合成 → https://docs.lmuai.ai/cn/docs/api/minimax-tts
