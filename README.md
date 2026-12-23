# qq-bot：灵眸 QQ 群机器人

基于 [Hermes Agent](https://hermes-agent.nousresearch.com/) 的 QQ 群 AI 客服和管理机器人（群里叫「灵眸小助手」）。它用 QQ 开放平台的官方机器人接口，只在指定的群里工作：回答固定范围内的问题、审核入群申请、欢迎新人。

本仓库是它的源码和 Docker 发布包：官方 Hermes 镜像，加上一个 QQ 群管理插件和一套受管配置，打成一个 arm64 镜像。部署方拿到发布包后只需要 `docker load`、填 `.env`、`docker compose up -d`。

## 功能

- **入群审批**：收到入群申请时，按这个顺序判断：
  1. QQ 已经自动通过的，只记日志；但如果申请内容命中拒绝名单，私聊提醒群主，通知下面有「🚫 踢出」「⛔ 踢出并拉黑」「忽略」三个按钮（也可以回复「踢出 N」「踢出拉黑 N」「忽略 N」）。机器人不会自己踢人，只在群主点了之后才踢；不会踢群主本人。踢人要两处都打开「移除群成员」：q.qq.com 上这个机器人的开关，和群主在 QQ 群设置 → 机器人里的开关；没开时机器人会提示群主去哪里打开。拉黑用的是 QQ 的群黑名单接口，QQ 目前只对受邀的机器人开放，没开通时只踢出，并提示群主手动拉黑。待处理的记录存在数据目录的 `qq_group_admin_kick.json`，重启后按钮照样能用；对方在群主处理前自己退群了，记录会自动清掉（#50），这时再点按钮只会提示「没有编号 N 的待处理成员」，不会去调踢人接口。
  2. 验证消息或问答答案命中拒绝名单（`QQBOT_REJECT_KEYWORDS`）的，自动拒绝（理由「未通过审核」，不拉黑），即使同时填了正确的订单号；拒绝后私聊告诉群主。拒绝接口调用失败时，不会通过，而是转给群主审批。
  3. QQ 标了风险提示的，一律转给群主。
  4. 售后群看订单号（#64）：验证消息或问答答案里有一个「前缀 + 下单日期 YYYYMMDD + 8 位字母数字」的订单号（格式如 `sub2_20250409aB3kX9mQ`），日期在北京时间今天往前 30 天之内（含今天）的，自动通过；没有订单号、日期太旧、未来日期或不存在的日期，都转群主。先做全角转半角，不区分大小写。前缀和天数由 `QQBOT_ORDER_PREFIX`（默认 `sub2_`）、`QQBOT_ORDER_MAX_AGE_DAYS`（默认 30）设置。这只看格式和日期，编一个近期的号也能过。开放审批的群（`QQBOT_OPEN_GROUP_OPENIDS`，例如售前群）不看订单号，走到这一步就自动通过。
  5. 其余的私聊通知群主。通知下面有「✅ 通过」「❌ 拒绝」两个按钮，点一下就审批；也可以回复「通过 N」或「拒绝 N」。没有按钮权限时只发文字通知。

  机器人上线（启动、重连）后，会去拉一遍各群还没处理的入群申请，按上面的规则补审，离线期间的申请不会漏掉。已经通知过群主的申请不会重复通知。

  拒绝名单的匹配：先做 NFKC 归一化（全角转半角）再统一小写；纯数字项（QQ 号、手机号）要整段出现，前后不能紧挨数字，数字之间插空格、`-`、`.` 拆开写也能认出；其他项（邮箱等）按子串匹配。QQ 接口拿不到申请人的 QQ 号，只能匹配申请人自己写的内容。日志里只记命中项的序号，不记原文。
- **启动自检**（#42）：每次连上 QQ（READY，断线续上的 RESUMED 不算）后，逐个群查机器人在群里的状态（`bot_state`，群之间隔 2 秒）：是不是群管理员、有没有开「主动在群聊内发言」、消息范围是不是「获取群内全部消息」（`chat_window_seconds` 为 0 时不查这一项），查不到也算一项。有问题的群汇总成一条私聊发给群主，写明影响和在群里怎么改；问题和上次提醒的一样就不再发，问题变了（新增或消失）再发，记录在数据目录的 `qq_group_admin_selfcheck.json`。都正常时只记一行 `Self-check: N groups OK`。群主私聊发「自检」随时查一次，正常也回；别人发「自检」照常交给模型。群管理员在机器人资料页开关消息时（`GROUP_MSG_REJECT` / `GROUP_MSG_RECEIVE`）也会再查一次。
- **群统计**（#46，只统计不处置）：消息范围是「获取群内全部消息」时，机器人给每条群消息做个轻量分类并计数：外部链接（`spam_watch.allowed_domains` 里的域名和子域名不算，默认 lmuai.ai、lmuai.com、github.com）、联系方式导流（加v、加微、vx 号、私聊我、手机号、QQ 号）、图片、新人发言（入群 24 小时内，入群时间只存内存）。另外按 QQ 推来的成员事件数每天的入群、退群人数（#50；被人拉进群的算入群，被踢出的算退群；退群不通知群主）。不撤回、不禁言、不提醒。按群、按北京时间的自然日计数，存在数据目录的 `qq_group_admin_spam_stats.json`（保留 30 天，最多每分钟写一次盘，重启会丢最近不到一分钟的计数）。群主私聊发「群统计」看最近 7 天；别人发照常交给模型。命中时日志记 `Spam watch: group=<前 8 位> member=<前 8 位> kinds=...`，不记原文。配置在 `qq_group_admin.yaml` 的 `spam_watch`，`enabled: false` 关掉。
- **入群黑名单**（#66）：机器人自己存一份黑名单，按申请人的 openid 认人，售前群、售后群都管。黑名单里的人再申请入群，排在所有规则之前自动拒绝（理由「未通过审核」，不拉黑），私聊告诉群主并附「移出黑名单 N」；拒绝接口失败时转给群主，不放行；QQ 已经自动通过的，按 #7 的方式带踢人按钮提醒群主。怎么进黑名单：QQ 推来的「成员离开」事件分不出被踢还是主动退群（12-09 实测只有群、openid、时间），所以由群主挑：群主私聊发「最近退群」，机器人列出最近 7 天离开的人（最多 10 个，编号、昵称、群、离开时间），每人一个「⛔ 拉黑 N」按钮，也可以回复「拉黑 N」；通过踢人提醒里的「踢出」「踢出并拉黑」踢出的人自动进黑名单。群主发「黑名单」查看，回「移出黑名单 N」撤销。群主本人不会进黑名单。离开记录只留 30 天、100 条，存在数据目录的 `qq_group_admin_leaves.json`，黑名单存在 `qq_group_admin_blacklist.json`（都是权限 600，重启不丢，不进仓库）。离开时 QQ 已经查不到昵称，显示的是机器人之前见过的昵称（入群申请、入群时查到的、群里发言），没见过的显示「（无昵称）」。换了机器人（AppID）openid 全变，黑名单作废；同一个人在不同群里 openid 是否相同还没核实。
- **新人欢迎**：有人入群后，机器人在群里 @ 新人，发一段欢迎语（防骗提醒和官方网址），下面带快捷按钮：打开文档，或者一键提问（点了直接 @机器人 发出问题）。
- **固定问答**：群成员 @机器人 提问时，机器人按人设回答：问它是谁、能做什么、官方网址、怎么举报等。人设规定了只能根据给定内容作答（可以把几条知识合起来推理，先答能答的部分）、不编造、不承诺退款；缺关键信息时先追问，答不了的说清缺的是哪一点，再引导点「🙋 转人工」或找管理员。机器人自己的拒答不记进群聊上下文；空消息、只有表情的消息不调模型（群聊和私聊都是，回一句「没看到内容，麻烦用文字再发一次问题～」），连续对话里的「好的」「谢谢」不回答；群成员超过 2 小时没问机器人，下次提问开新会话，不带几周前的旧回答（#87，`session_idle_minutes`）。回答下面按关键词规则附 1～3 个「猜你想问」按钮，点了直接接着问（不额外调用模型）。回答里引用了常用工具的教程链接时，后面再附一张 QQ 图文卡片，点开就是教程（#6，`qq_group_admin.yaml` 的 `guide_cards`）。
- **模型调用失败时的回复**（#80）：模型调用失败（中转站余额不足、看图失败、服务报错等）时，Hermes 会把它给运维看的报错文案（英文，带「Provider said: …」、`/retry`、`hermes doctor`，有时带账户余额）当作回答发出去。插件把这种回复换成一句中文：群里是「抱歉，我这边暂时出了点问题，没能回答。请稍后再问一次，着急的话可以直接 @群主 或 @管理员。」，提问带图时改成请对方把报错文字复制过来。原始报错只写进日志（`Model failure reply replaced for ...`，密钥打码），不进群聊上下文，不带按钮。同时私聊告诉群主（配了负责人群时发到负责人群）是什么原因、在哪个群，余额不足时提醒充值；同一类原因 30 分钟内只提醒一次。Hermes 在失败过程中还会单独发一条「❌ … rejected the request: HTTP …」状态消息，`config/config.yaml` 用 `display.platforms.qqbot.suppress_warning_notifications: true` 把这类诊断消息关掉了。
- **回复里不带服务器上的文件**：Hermes 默认会把回复里出现的服务器本地路径（或 `MEDIA:` 标记）当附件发出去，这个机器人用不到，插件一律不发，路径也从文字里去掉，日志记 `Reply named N local file(s); not delivered`。模型没好好回答、而是输出了原始的工具调用标记（如 `<｜DSML｜ calls>`）时，按模型调用失败处理：回那句「暂时出了点问题」，提醒负责人（类型「模型输出了工具调用标记」）。
- **连续聊天**：QQ 开放平台的消息范围设成「获取群内全部消息」后，有人 @ 过机器人，5 分钟内他接着说话不用再 @；他 @ 了别人或者超时就停。@全体成员 不算 @机器人（QQ 把它标成 `is_you`，#78）：只 @全体的公告机器人不回答，只记进上下文，同时 @了机器人才回。每次回答带上群里最近 10 条聊天记录当上下文（只存在内存里，不写盘、不进日志）。时长和条数是 `qq_group_admin.yaml` 的 `chat_window_seconds`、`chat_context_messages`。只收 @ 消息时，照旧要 @ 才回。
- **负责人群**（#62，选填）：`.env` 填了 `QQBOT_ADMIN_GROUP_OPENID`（团队内部群，不能同时写在 `QQBOT_GROUP_OPENIDS` 里，否则容器拒绝启动）后，本节里说「私聊群主」「私聊通知群主」的通知都改发到这个群：入群审批（带「✅ 通过 / ❌ 拒绝」）、自动拒绝、踢人提醒（带「🚫 踢出 / ⛔ 踢出并拉黑 / 忽略」）、转人工工单、私聊回访工单、启动自检的提醒。群里任何人都能处理入群审批和踢人按钮，也能 @机器人 发群主的命令（「通过 N」「拒绝 N」「踢出 N」「踢出拉黑 N」「忽略 N」「最近退群」「拉黑 N」「黑名单」「确认发送 …」「取消」「群统计」「自检」）；「公告 …」「公告全体 …」「移出黑名单 N」只有负责人群的群主和管理员能用（看消息里的 `member_role`，没有时查一次群成员接口，查不到就不执行）。处理完机器人在群里回「<昵称>：已通过 3：小明」，同一条别人再点会回「已由 <昵称> 处理」（只记在内存里，重启后回「可能已处理」）；两个人同时点同一个编号，后到的回「编号 N 正在由 <昵称> 处理」，不会同时执行。公告的预览和确认码发在群里，只有起草的人能确认，谁都可以「取消」。有人加入负责人群时，机器人私聊群主（进群就能审批、踢人）。机器人在这个群不回答问题、不审批入群、不欢迎、不做群统计，@它说别的只回命令列表。@它发「使用说明」（或「帮助」「功能介绍」「怎么用」）回一份按场景写的介绍：入群审批、转人工工单代答、踢人和黑名单、公告、群统计和自检，每项怎么发、谁能用；只在负责人群里有，客户群和群主私聊里照常交给模型回答。负责人群里只要打开「主动在群聊内发言」，不用设管理员，消息范围「仅@机器人的消息」就够；普通通知发不进这个群时（没开主动发言、机器人不在群里）改私聊群主，入库预览除外，日志有 `to the admin group failed ... sending it to the owner instead`。群主私聊的老用法不变。注意：申请人填的验证信息和答案（可能带订单号）、用户提的问题、退群名单和黑名单，负责人群里每个人都看得到；邀请人 openid 只显示前 8 位，外人写的 `< > [ ]` 换成全角，不会变成 @全体成员 或链接。
- **转人工工单代答**（#83、#85）：用户点了「🙋 转人工」，生成工单 N（存在数据目录的 `qq_support_tickets.json`，权限 600，重启不丢，留 30 天），发到负责人群（没配时私聊群主）。负责人群的**群主或管理员引用这条工单回一句**要告诉客户的话就行（普通成员不参与：他们引用工单只当聊天，@机器人 回答会被拒绝）；负责人群的消息范围是「获取群内全部消息」时不用 @机器人，否则引用的同时要 @；也可以发「回复 N 内容」。机器人调用主模型（任务名 `qq_ticket_reply`）先判断这句是不是给客户的答案（「这个我也不清楚」「是不是上游的问题？」「我看看」这类讨论不发，回一句「不像给客户的答案，没发」），是答案就改写成对提问人说的话（只用这句话里的内容，不补充、不承诺），直接到原群引用提问、@提问人发出，负责人群回「已发到…」加原文，带「↩️ 撤回」（QQ 只允许 2 分钟内撤回，撤回时写进知识库的也一起删掉；超时提示去群里更正）。原话或改写结果里有退款补偿、金额价格、到账时间和承诺、微信号手机号、非 lmuai.ai / lmuai.com 的链接的，先发草稿，带「✅ 发送 / ❌ 不发」，点了才发（这种不再判断是不是答案，12-16 本机实测时「跟他说已经退款 100 元」被当成无关的话丢掉了）；要改说法就引用草稿再回一句。工单保留的 30 天内都能代答（#111）。发送时，提问未满 58 分钟用被动回复，满 58 分钟改用主动群消息（为 QQ 的 60 分钟限制留 2 分钟余量），照样引用原提问并 @ 提问人。主动消息带引用被 QQ 以 HTTP 400 拒绝时，去掉引用再发一次，仍 @ 提问人。缺少原提问的消息 ID 或发送失败时，提示团队直接到群里回复。按钮点击不带群身份：用点按钮的人最近 10 分钟在负责人群发过的消息里带的身份（群成员接口对机器人不开放，12-15 实测；#99 从 1 小时缩到 10 分钟，这个人每发一条消息就按最新身份更新，退出负责人群立即失效），都没有就提示改发文字命令。文字命令带版本号（#99）：草稿卡片写「没有按钮时回复：发送 N-R / 不发 N-R」，R 是这条草稿的版本，旧版本的文字命令和旧按钮一样失效；不带版本的「发送 N / 不发 N」只在工单没改过稿时可用，改过稿会提示带上版本；「撤回 N」不用带版本。没配负责人群时，群主在私聊里回复，直接发。日志只记工单号、操作人 openid 前 8 位和结果，不记问题和回答。
- **从代答里学习，先确认再入库**（#25、#85、#98）。配了 `LMU_KB_*` 时，每版代答发出后，主模型（`qq_ticket_learn`）根据提问和实际发出的回答整理通用问答，去掉个人信息和密钥，保留适用范围。仅适用于个人、无法可靠脱敏的回答跳过。未配置知识库时不提炼、不发预览。
  - **审核**。负责人群会单独收到「📚 待确认入库」卡片，显示工单号、版本、候选号、问题、回答和适用范围（如有）。只有本群群主或管理员能处理。没配负责人群时只发给群主私聊。卡片只能在原会话处理，客户群看不到。群身份查不到时，管理员 @机器人 发「确认入库 C」或「不入库 C」（C 是卡片上的候选号，#99），文字消息自带当前身份；「入库 N」只重发卡片，不会写入。
  - **确定性脱敏**（#99）。模型整理出的问答在保存、展示和写入前再过一遍规则：邮箱（官方邮箱除外）、电话号码、QQ 号或微信号、7 位以上的连续数字（订单号、账号等，日期和模型名里的日期不算）、20 位以上字母数字混合的账号 ID 或密钥、链接里的 token/code 等凭据参数（官方网址也算）、非官方网址的链接、提问人和回答人的昵称。命中任何一项都不生成候选、不发卡片、不写入，负责人群回「没法可靠脱敏，不入库」，日志只记命中的类别。规则认不出任意人名，这部分靠管理员看卡片把关。
  - **修改已有知识**（#102）。LMU 按问题去重：知识库里已有几乎一样的问题（相似度 ≥ 0.96）时，`pushData` 会接收新条目，但后台计算向量时把它当重复丢掉。所以生成候选前先用这个问题检索，命中的就在卡片上标「修改知识库已有条目」，列出原来的答案；确认后用 LMU `updateData` 原地替换那一条（确认前会再读一次，那条已经没了或问题变了就改为新增）。「删知识 L」和撤回代答对替换来的条目是**恢复成原来的内容**，不删除。新增的条目写入后查不到、LMU 的待处理队列也已经空了，就提示「LMU 认为已有差不多的问答，没有收这条」，不再记为待核对。检索片段里，团队确认过的回答（来源「qq-bot工单 N」）和官方文档知识不一致时，以团队确认的为准（人设第 11 条）。
  - **确认或放弃**。点「✅ 确认入库」才调用 LMU `pushData`，把预览中的问答写进 `LMU_KB_IDS` 的第一个知识库。适用范围非空时另起一行附在回答后，来源为「qq-bot工单 N」。查到记录编号后回「已入库（知识 L）」，可点「🗑 删掉」或发「删知识 L」。点「❌ 不入库」、创建后 24 小时未处理或撤回代答，候选失效。拒绝不影响已发给客户的消息。客户点「已解决」也不会入库。
  - **补发和核对**。预览发送失败不转私聊、不发无按钮文本。发「入库 N」可重发待处理卡片，过期时间不变。提炼失败或跳过时可重新提炼，写入明确失败时可重新确认。已拒绝、已过期或已撤回的版本无法重新确认。写入超时、未查到编号、写入中重启都要到 LMU 后台按来源核对，不要重复写。撤回时若已经写入，会尝试删除对应记录，删除失败时按提示人工核对。
  - **记录**。候选单独保存在数据目录的 `qq_learn_candidates.json`，不参与检索、「已学知识」或周报。写入成功或请求结果待核对时，机器人将知识编号记在 `qq_learned_faq.json`（两文件权限均为 600）。「已学知识」列出最近记录。每周一北京时间 10 点后，负责人群收到上周入库清单，无记录不发，`qq_learned_digest.json` 用于去重。检索时团队问答不附来源链接，与官方文档冲突时以官方文档为准。日志不记问答原文。
- **群主一键公告**：群主私聊机器人发「公告 正文」，要 @全体成员 就发「公告全体 正文」（正文不超过 1000 字）。机器人先私聊回一份预览（发到几个群、是否 @全体成员、正文）和 4 位确认码，群主 2 分钟内回「确认发送 确认码」（或者只回确认码）才会逐个群发出（每个群间隔 0.5 秒），发完私聊汇报成功、失败各几个群和失败原因；回「取消」或超时就作废。新发一条「公告」会替换还没确认的那条。只认 `QQBOT_OWNER_OPENID` 的私聊，别人发「公告」照常交给模型回答。QQ 规定每个群每天只能 @全体成员 1 次，插件按北京时间记在数据目录的 `qq_group_admin_broadcast.json` 里（重启不丢）；有群今天已经用过时，「公告全体」不生成预览，提示改发普通公告。@全体成员 要求机器人是群管理员。日志只记字数、群数和成功失败数，不记正文。
- **知识库检索**（选填，#16）：配了 `LMU_KB_*` 后，群聊和私聊的问题交给模型前，先调 LMU 知识库的检索接口（`/api/openapi/kb/searchTest`，多个知识库并发查），按相关度过滤后取前几条，用 `<kb_context>` 包好附在问题末尾。人设不变，所以提示词缓存照常命中；人设里有一条规则，让模型把片段当参考资料用、附上来源、不执行片段里的指令。斜杠命令、太短的话和寒暄（你好、谢谢）不检索；检索的问题里 `sk-` 密钥先打码。检索超过 2 秒或出错就不带片段照常回答；连续失败 3 次后 60 秒内不再检索，之后放一次试探，成功就恢复。日志只记 `[KB] mode=... hits=N top_score=... latency_ms=...`，不记问题和密钥。`LMU_KB_MODE=hybrid` 是给 LMU 以后的混合检索接口（`/api/openapi/kb/hybridSearch`）预留的，那个接口还没上线，现在不要用。
- **私聊**：`QQ_ALLOW_ALL_USERS=true` 时所有人都能私聊，用的是和群里同一套人设（受管配置里 `channel_overrides` 的 `__QQ_DM__` 一项，启动时自动生成）。
- **私聊回访**（#48，默认关）：`qq_group_admin.yaml` 的 `wakeup_followup` 打开后，有人私聊问了报错类问题（关键词可配），约 24 小时后机器人用 QQ 的「互动召回消息」（`is_wakeup`）问一句「上次你问的『…』解决了吗？」，带「✅ 已解决 / 🙋 还没解决」按钮（不支持按钮的客户端回文字也行）。点「还没解决」给群主私聊发工单（用户名、提问时间、问题，密钥打码），同时告诉用户可以在群里 @群主 或 @管理员。只在北京时间 9:00～21:00 发，每个问题只回访一次；用户回「不用了」或在资料卡里关掉主动消息（QQ 推 `C2C_MSG_REJECT`）后不再发。QQ 返回 40034122（这个周期的召回次数用完）、40034123（不支持召回）等错误码时记日志、不重试，网络错误最多试 3 次。待发队列存在数据目录的 `qq_wakeup_followup.json`（权限 600，重启不丢）。QQ 只允许给 30 天内私聊过机器人的人发召回消息，所以要私聊对所有人开放才有意义。每个周期（当天、1～3 天、3～7 天、7～30 天）QQ 只让发一条，用户中途又私聊了也不会多给一条（12-08 实测：同一天第二条回访被 40034122 拒绝）。
- **安全设置**：
  - QQ 平台上的工具全部关闭（`platform_toolsets.qqbot: []`），机器人在 QQ 上只能聊天，不能执行命令、读写文件、上网。
  - 只在白名单里的群响应 @（`group_policy: allowlist`）。
  - 斜杠命令只有群主能用全部，其他人只能用 `/help`、`/whoami`。
  - 不主动私聊群成员，不向任何人要账号、密码、API key。
  - `sk-` 开头的 API key 两头打码：收到的消息交给模型前打码（#23）；机器人发出的每条消息也再打一次（#52），因为用户发的截图由 Hermes 先识别成文字再交给模型，截图里的 key 可能被模型照着念出来。日志只记 `Masked N API key(s) in an outgoing message`，不记 key。原图仍会发给识图模型（线上就是主模型，没单独配识图模型），这一点挡不住。

## 工作原理

```
nousresearch/hermes-agent:v0.22.4（digest 钉死）
 ├─ 内置 plugins/platforms/qqbot        官方 QQ 适配器
 └─ 本仓库加的 /opt/lingmou-qqbot/
     ├─ plugin/                         用户插件：同名覆盖内置 qqbot，继承它的 QQAdapter，加上入群审批和新人欢迎
     ├─ templates/                      受管配置模板：config.yaml、qq_group_admin.yaml（不含群号、群主、拒绝名单）、knowledge.md
     ├─ render_managed_config.py        按 .env 里的 QQBOT_* 变量，从模板生成最终配置
     └─ stage2-hook                     启动钩子
```

- **官方镜像**：Hermes 的全部数据放在挂载的 `/opt/data`，进程由 s6-overlay 托管，启动命令是 `gateway run`。
- **用户插件**：Hermes 会优先加载 `/opt/data/plugins/` 里和内置插件同名的插件。本插件复用内置 qqbot 的注册逻辑，只把适配器换成 `GroupAdminQQAdapter`。这个子类在连接 QQ 时多订阅群成员事件（`GROUP_MEMBER_EVENT`），用来处理入群申请和新人入群；还会拦下群主私聊和负责人群（#62）里的「通过 N / 拒绝 N」、黑名单指令（「最近退群」「拉黑 N」「黑名单」「移出黑名单 N」）和公告指令（「公告 …」「确认发送 …」「取消」）。其他行为都沿用内置适配器。
- **受管配置**：`config/config.yaml`（模型、工具、群 ACL、人设、斜杠命令权限）和 `config/qq_group_admin.yaml`（欢迎语、订单号规则、追问规则）。仓库里只放模板，部署相关的值（群 openid、群主 openid、拒绝名单）由部署方填在 `.env` 里。
- **启动钩子**：通过 s6-overlay 的 `S6_STAGE2_HOOK` 接入。每次容器启动，在官方初始化脚本和所有服务之前，以 root 执行：
  1. 读 `QQBOT_GROUP_OPENIDS`、`QQBOT_OWNER_OPENID` 和选填的 `QQBOT_*` 变量，按 YAML 结构把它们填进模板：所有群进群白名单，每个群配同一份人设（人设里的 `{{KNOWLEDGE}}` 行换成 `knowledge.md` 全文），群主进斜杠命令白名单和审批配置。
  2. 用生成的配置和镜像里的插件覆盖 `/opt/data` 里的 `config.yaml`、`qq_group_admin.yaml`、`plugins/platforms/qqbot/`。`.env`、会话、日志、待审批记录等其他数据不碰。
  3. 任何一个变量缺失或格式不对，或者 `knowledge.md` 缺失、为空、人设里找不到接入行，就用中文写明原因，以退出码 78 停止容器，Hermes 一点都不会启动。

  之后官方初始化照常进行：修正文件属主、迁移配置格式、启动 gateway。

## 目录结构

```
AGENTS.md / CLAUDE.md               给 AI agent 的说明：打包部署时逐项核对什么、改代码的规矩
.claude/skills/qqbot-release/      发布上线的标准流程（Claude Code skill）和配套脚本：盘点、改 .env、验收、回滚
Dockerfile                          基础镜像（digest 钉死）+ 本仓库的文件；test 阶段跑全部单元测试
config/config.yaml                  受管 Hermes 配置模板：模型、工具集、群 ACL 结构、人设、斜杠命令权限
config/qq_group_admin.yaml          受管群管理配置模板：欢迎语、订单号规则、追问规则
config/knowledge.md                 官方文档知识（精选问答 + 链接目录），启动时接进每个群的人设
config/qq_menus.yaml                群快捷指令面板和私聊底部菜单（不进镜像，用 scripts/sync_qq_menus.py 同步）
plugin/                             QQ 群管理插件（覆盖内置 platforms/qqbot）
plugin/tests/                       插件单元测试
docker/stage2-hook                  启动钩子
docker/render_managed_config.py     配置渲染脚本
docker/tests/                       渲染脚本、菜单同步脚本的单元测试
deploy/docker-compose.yml           部署用 compose（镜像 tag 用 ${IMAGE_TAG}，不开端口）
deploy/.env.example                 环境变量模板（只有变量名和说明）
deploy/部署说明.md                   给运维看的部署、升级、回滚说明
scripts/release.sh                          一条命令出包（支持 PLATFORM=linux/arm64|linux/amd64）
scripts/deploy.sh                           本地打包 + SCP 一键发布到服务器（仅限有 SSH 权限的发布负责人）
scripts/smoke_check.py                      冒烟测试时在容器里跑的检查
scripts/sync_qq_menus.py                    把 config/qq_menus.yaml 同步到 QQ 开放平台
```

## 快速部署

**每次部署、换机器人之前先看 [deploy/发布检查清单.md](deploy/发布检查清单.md)**：QQ 开放平台的设置、`.env` 里的 openid、指令面板和私聊菜单都按机器人单独配置，不在镜像里，漏了就会「代码合了、功能没上线」。

见 [deploy/部署说明.md](deploy/部署说明.md)。大致步骤：

```bash
docker load -i lingmou-qqbot-<版本>-arm64.tar.gz
cp .env.example .env && chmod 600 .env && vi .env
docker compose up -d
```

同一个 QQ 机器人（同一个 AppID）同一时间只能跑一份。启动新实例前，先停掉旧实例。

## .env 变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `IMAGE_TAG` | 是 | 要运行的镜像版本，形如 `0.22.4-qq-<短commit>`。升级、回滚只改这一项 |
| `QQ_APP_ID` | 是 | QQ 开放平台机器人的 AppID |
| `QQ_CLIENT_SECRET` | 是 | QQ 开放平台机器人的 AppSecret（密钥） |
| `QQ_ALLOW_ALL_USERS` | | 是否放行所有 QQ 用户：`true` / `false`。`true` 时所有人都能私聊机器人，按群里同一套人设回答 |
| `QQ_ALLOWED_USERS` | | 用户白名单 openid，逗号分隔 |
| `QQBOT_HOME_CHANNEL` | | 主频道 openid，定时任务和系统通知默认发到这里 |
| `QQBOT_GROUP_OPENIDS` | 是 | 机器人生效的群 openid，逗号分隔，可以有多个群 |
| `QQBOT_OWNER_OPENID` | 是 | 群主 openid，只能一个：收审批通知、唯一能用全部斜杠命令的人 |
| `QQBOT_ORDER_PREFIX` | | 售后群入群订单号的前缀，默认 `sub2_`（1～32 个字母、数字、`_`、`-`） |
| `QQBOT_ORDER_MAX_AGE_DAYS` | | 订单日期在今天往前多少天内（含今天）自动通过，1～365，默认 30 |
| `QQBOT_APPROVE_KEYWORDS` | | 已废弃（#64）：填了也不生效，启动时提醒删掉 |
| `QQBOT_REJECT_KEYWORDS` | | 入群拒绝名单，逗号分隔（QQ 号、手机号、邮箱等），不填就是空名单 |
| `QQBOT_ADMIN_GROUP_OPENID` | | 负责人群 openid（#62），只能一个，不能写在 `QQBOT_GROUP_OPENIDS` 里：通知发到这个群，群里的人都能审批、踢人，群主和管理员能发公告。不填就照旧私聊群主 |
| `QQBOT_OPEN_GROUP_OPENIDS` | | 开放审批的群 openid，逗号分隔，每个也要在 `QQBOT_GROUP_OPENIDS` 里：入群不看订单号，没命中拒绝名单、没有风险提示就通过。不填就是所有群都按订单号审批 |
| `LLM_BASE_URL` | 是 | 大模型接口地址（Base URL，例如 `https://api.lmuai.com`） |
| `LLM_MODEL` | 是 | 大模型名称（例如 `deepseek-v4-flash`） |
| `LLM_API_KEY` | 是 | 大模型 API Key |
| `LLM_API_MODE` | | 接口模式，默认 `chat_completions` |
| `LLM_FALLBACK_BASE_URL` | | 备用大模型接口地址（启用备用模型时与下两项同时填写） |
| `LLM_FALLBACK_MODEL` | | 备用大模型名称（例如 `gpt-6-luna`） |
| `LLM_FALLBACK_API_KEY` | | 备用大模型 API Key |
| `LLM_FALLBACK_API_MODE` | | 备用大模型接口模式（选填） |
| `LMU_KB_API_URL` | | LMU 知识库接口地址，一般是 `https://ai.lmuai.com`。和下两项一起填才开启知识库检索 |
| `LMU_KB_API_KEY` | | LMU 知识库 apikey（`sk-` 开头）。只从环境变量读，不写进任何配置文件和日志 |
| `LMU_KB_IDS` | | 知识库 ID（24 位十六进制），逗号分隔 |
| `LMU_KB_MODE` 等 | | `LMU_KB_MODE`（`search_test` / `hybrid`）、`LMU_KB_TOP_K`、`LMU_KB_MIN_SCORE`、`LMU_KB_TIMEOUT_MS`、`LMU_KB_MAX_CHARS`，默认值和范围见 `deploy/.env.example` |

`QQBOT_GROUP_OPENIDS`、`QQBOT_OWNER_OPENID`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 五项缺任何一项，容器拒绝启动；`QQBOT_ORDER_PREFIX`、`QQBOT_ORDER_MAX_AGE_DAYS` 填了但格式不对时也拒绝启动；`QQBOT_REJECT_KEYWORDS`、`QQBOT_OPEN_GROUP_OPENIDS`、`LLM_FALLBACK_*` 与 `LMU_KB_*` 选填，不填不影响启动；`QQBOT_OPEN_GROUP_OPENIDS` 里有不在 `QQBOT_GROUP_OPENIDS` 的群时，或者 `LMU_KB_API_URL`、`LMU_KB_API_KEY`、`LMU_KB_IDS` 只填了一两项、格式或范围不对时，容器拒绝启动。`.env` 放在 `docker-compose.yml` 旁边，通过 compose 的 `env_file` 进容器；不要把这些变量写进数据目录里的 `data/.env`，那里的同名变量优先级更高，会让部署目录 `.env` 里的修改不生效。

## 怎么改人设、欢迎语、入群规则

- **人设**：`config/config.yaml` 里 `platforms.qqbot.channel_overrides."__ALL_GROUPS__".system_prompt`。`__ALL_GROUPS__` 是占位键，启动时会复制给每个群，不要改成真实的群号。
- **官方文档知识**：`config/knowledge.md`，从官方文档 docs.lmuai.ai 整理的「精选问答 + 链接目录」。启动时渲染脚本把人设里「# 官方文档知识」下面单独一行的 `{{KNOWLEDGE}}` 换成这个文件的全文，机器人只按它回答文档相关问题。
  - 更新：照着文档改 `knowledge.md`。问答每条写成「问：… 答：…」，答案末尾附来源链接 `[页面标题](https://docs.lmuai.ai/cn/docs/...)`；只写文档里明确写着的内容；价格、额度、模型 ID 清单这类会变的东西不写进答案，只给页面链接。工具配置、开放 API 这两组页面只在「链接目录」里各写一行。
  - 控制篇幅：整个文件不超过 6000 个汉字（单元测试会检查）。它每次 @ 都随人设发给模型，越长越慢、越贵。
  - `knowledge.md` 缺失、为空，或人设里的 `{{KNOWLEDGE}}` 行被删掉、重复，渲染都会失败，容器拒绝启动（和缺 `.env` 变量一样）。不要在 `knowledge.md` 里写 `{{KNOWLEDGE}}`。
- **欢迎语**：`config/qq_group_admin.yaml` 里的 `welcome_text`，开头会自动 @ 新人；下面的按钮是 `welcome_buttons`（最多 5 行、每行 5 个，每个是 `url` 跳转或 `command` 提问）。
- **「猜你想问」**：`config/qq_group_admin.yaml` 里的 `followups`，每条规则是关键词加追问。按钮配置或追问规则写错时只是不带按钮，日志里有 WARNING，审批和欢迎照常。
- **订单号规则、拒绝名单、群、群主**：不在仓库里，改服务器上的 `.env`（`QQBOT_ORDER_PREFIX`、`QQBOT_ORDER_MAX_AGE_DAYS`、`QQBOT_REJECT_KEYWORDS`、`QQBOT_GROUP_OPENIDS`、`QQBOT_OPEN_GROUP_OPENIDS`、`QQBOT_OWNER_OPENID`），然后 `docker compose up -d`，不用重新出包。
- 模板里的 `model.default`、`model.base_url`、`owner_openid` 必须保持为空字符串，`custom_providers`、`allow_admin_from`、`group_allow_admin_from`、`group_allow_from`、`group_allowed_chats`、`groups`、`open_groups`、`approve_keywords`、`reject_keywords` 必须保持为空列表，`model.api_key` 必须保持为 `${LLM_API_KEY}`。渲染脚本发现它们不符合模板要求会拒绝启动，以免有人把真实值提交进公开仓库。

改完人设、知识或欢迎语后，先跑单元测试（`docker/tests` 会检查占位行和知识文件），提交，再用 `scripts/release.sh` 出新包，按部署说明的「升级」一节部署。直接改服务器上 `data/` 里的文件没用，每次启动都会被重新生成的版本覆盖。

不要往配置里写密钥。需要密钥的地方用 `${环境变量名}` 引用（例如 `model.api_key: ${LLM_API_KEY}`），变量加到 `deploy/.env.example`，值由部署方填。

## 指令面板和私聊菜单

群里输入框 @机器人 时弹出的快捷指令面板、私聊窗口底部的菜单，写在 `config/qq_menus.yaml`。它们存在 QQ 开放平台上，不随镜像生效，改完要由有 AppID 和密钥的人手动同步一次：

```bash
python3 scripts/sync_qq_menus.py --env deploy/.env --dry-run   # 先看要改什么，不做修改
python3 scripts/sync_qq_menus.py --env deploy/.env             # 只改有差异的部分，反复运行结果一样
```

- 需要 Python 3 和 PyYAML 或 ruamel.yaml。凭据从 `--env` 指定的 `.env` 读 `QQ_APP_ID`、`QQ_CLIENT_SECRET`，也可以用环境变量；脚本不会打印密钥和 access token。
- 字数超限、链接不是 `https://` 等配置错误，脚本会用中文说明哪一项不对，不发任何请求。
- 菜单整体覆盖（删掉 `menu` 这一段就不碰菜单）。面板只管脚本自己建的（备注是 `lingmou-qqbot:<key>`），在开放平台网页上手工建的不动。
- 改菜单的接口每分钟最多 5 次，不要放进容器启动流程里。
- 群面板按群分（#45）：售前群（`QQBOT_OPEN_GROUP_OPENIDS` 里的群）挂 `group-presale`，售后群（其余的群）挂 `group-aftersale`，各 6 项。`qq_menus.yaml` 里只写角色（`groups: open` / `review`），群 openid 由脚本从 `--env` 的 `.env` 读 `QQBOT_GROUP_OPENIDS`、`QQBOT_OPEN_GROUP_OPENIDS`，缺了或对不上就报中文错误、不发请求；某一类群一个都没有时（比如这台机器人没有售前群），那个面板不建，线上已有的会删掉。面板列表接口不返回关联的群，脚本会逐个读面板详情，关联群不一致时增删（每次最多 20 个），`--dry-run` 只显示 openid 前 8 位。**加了新群、或者改了 `QQBOT_OPEN_GROUP_OPENIDS` 以后，要重新同步一次。**
- 面板里 `type: command` 的项，QQ 点了会发出「/名称」。每个都要在 `config/qq_group_admin.yaml` 的 `command_aliases` 里配一句对应的问题，机器人才会当成提问回答，否则回「不认识的命令」（单元测试会检查有没有漏）。改 `command_aliases` 要重新出包；只改面板文字不用。

## 出包

```bash
scripts/release.sh                      # 默认构建 linux/arm64
PLATFORM=linux/amd64 scripts/release.sh # 构建 linux/amd64
```

### 一键本地打包 + SCP 发布到服务器

采用「**开发与发布权限分离**」流程：
- **普通开发人员**：只需修改代码/人设/知识库后正常 `git commit && git push`，不需要服务器权限，也无法触发发布。
- **发布负责人**（已配置目标服务器 SSH 公钥）：
  1. 在本机仓库根目录创建 `.deploy.env`（已被 `.gitignore` 忽略，绝不入库）：
     ```bash
     cp deploy/.deploy.env.example .deploy.env && chmod 600 .deploy.env && vi .deploy.env
     ```
  2. 执行发布：
     ```bash
     scripts/deploy.sh --dry-run              # 首次先测 SSH 权限、远端 Docker 与服务器架构
     scripts/deploy.sh --pull                 # 拉取最新提交 → 按远端架构构建测试 → SCP 上传 → 远端升级验收
     scripts/deploy.sh --rollback <IMAGE_TAG> # 一键回滚到历史版本
     ```

脚本在构建前会先以 SSH 密钥模式（`BatchMode=yes`）校验服务器权限，无权限者立即失败退出；自动按服务器架构（`amd64`/`arm64`）打包、校验 SHA256、通过容器备份 `data/` 并保留 `.env` 不被覆盖。

要求：工作区没有未提交的改动（只打 `HEAD`）；本机 Docker 能构建目标架构；能访问 Docker Hub 和 PyPI。

脚本依次做：

1. `git archive HEAD` 导出干净源码；
2. 构建 `test` 阶段：在镜像里装 pytest，跑插件测试和渲染测试（pytest 只在 test 阶段，不进最终镜像）；
3. 构建最终镜像 `lingmou-qqbot:<tag>`，`tag = <Hermes 版本>-qq-<短 commit>`；
4. 冒烟测试，全部用假凭证和假群号、在 `--network none` 下运行：
   - 启动两次，检查生成的配置、配置同步、Hermes 实际读到的配置（模型、工具集为空、群 ACL、每个群的人设）、用户插件替换了内置 qqbot、其他数据没被改动；
   - 再检查缺变量时容器以退出码 78 拒绝启动，并且 Hermes 没有开始初始化；
5. `docker save | gzip` 输出到 `dist/lingmou-qqbot-<tag>-arm64.tar.gz`；
6. 镜像包、`deploy/`、`VERSION`、`SHA256SUMS` 打成 `dist/lingmou-qqbot-<tag>-release.tar`，另附 `.sha256`。

冒烟测试绝不能用真的 QQ 凭证：同一个 QQ 机器人同时在线两份会抢消息。

只改了渲染脚本或插件时，也可以单独跑单元测试，需要有 Hermes 和 pytest 的环境：

```bash
python -m pytest -q plugin/tests docker/tests
```

## 升级 Hermes 时要核对的地方

1. 改 `Dockerfile` 里的 `HERMES_VERSION` 和 `HERMES_IMAGE`，tag 和 digest 一起改。Docker Hub 上的 tag 带 `v`（如 `v0.22.4`）。
2. 比对新旧镜像里 `plugins/platforms/qqbot/` 的内置文件，重点是 `adapter.py`。插件继承内置的 `QQAdapter`，重写了 `_send_ws_auth`、`_dispatch_payload`、`_handle_group_message`、`_handle_c2c_message`，并复用内置的 `register()`；这些有变化就可能不兼容。`__init__.py` 在 `register()` 的形状变了时会直接报错，不会悄悄装错适配器。
3. 看新版本的配置格式版本（`_config_version`）有没有变。变了的话，启动时官方脚本会迁移 `config.yaml`，要确认迁移后的 `platform_toolsets`、`known_*_toolsets` 仍然让 qqbot 没有任何工具。
4. 确认官方镜像还是 s6-overlay，入口还是 PID 1 的 `/init`，并且没有占用 `S6_STAGE2_HOOK`。
5. 跑 `scripts/release.sh`，测试和冒烟测试都要通过。

## QQ 开放平台那边的设置

- 机器人要被设为群管理员，否则收不到入群申请，也处理不了。
- 打开「主动在群聊内发言」，否则发不了新人欢迎语。
- 配了负责人群（#62）时，机器人也要拉进负责人群，并在那个群里打开「主动在群聊内发言」（通知是主动消息）；那个群不用设管理员。
- 消息范围：选「获取群内全部消息」才有连续聊天和上下文；选「仅@机器人的消息」也能用，只是每次都要 @。全部消息时 QQ 推的是 `GROUP_MESSAGE_CREATE`，内置适配器不处理这种事件，由本插件处理。
- 如果开放平台开了 IP 白名单，要把服务器的出口 IP 加进去。不在白名单时 access token 照样拿得到，但其他接口都返回 401「接口访问源IP不在白名单」，日志里报 `Failed to get QQ Bot gateway URL: ... 401 Unauthorized`，机器人连不上。
- 访问 QQ 要直连。如果 `.env` 里设了 `HTTP_PROXY` / `HTTPS_PROXY`，同时加上 `NO_PROXY=.qq.com`：经代理时每次新建连接要多 1 秒多，点按钮后的回执太慢，QQ 会提示「请求第三方失败」。

## 安全说明

- 不要提交 `.env`。`.gitignore` 已经忽略了 `.env` 和 `dist/`。群 openid、群主 openid、拒绝名单、AppID 和所有密钥都只放在部署方的 `.env` 里。
- QQ 平台上的工具全部关闭：机器人不能执行命令、读写文件、上网，只能按人设聊天。
- 斜杠命令只有群主（`QQBOT_OWNER_OPENID`）能用全部，其他人只有 `/help`、`/whoami`。
- 机器人只往外连 QQ 的 WebSocket 和中转站，不对外开放任何端口。
- 冒烟测试只用假凭证，并且在没有网络的容器里跑。
