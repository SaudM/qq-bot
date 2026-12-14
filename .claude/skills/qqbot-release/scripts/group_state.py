"""只读检查机器人在每个群里的身份和设置。由 group_state.sh 拷到服务器上，用 python3 -I 运行。

    python3 -I group_state.py <部署目录的 .env>

读 .env 里的 QQ_APP_ID、QQ_CLIENT_SECRET、QQBOT_GROUP_OPENIDS、QQBOT_OPEN_GROUP_OPENIDS，对每个群调
GET /v2/groups/{id}/info、/bot_state、/join_request_list（只读），打印群名、机器人身份、主动发言、消息范围、
入群申请接口是否可用。配了 QQBOT_ADMIN_GROUP_OPENID（负责人群，#62）时再查它的 /info、/bot_state：那里只要求
机器人在群里、开了主动发言。不打印密钥、token、完整 openid 和申请内容。有问题时退出码为 1。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import quote

API = os.environ.get("QQ_API_BASE", "https://api.bot.qq.com")  # QQ 统一后的接口域名（#51）
TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"


def load_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def call(method, url, headers=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def split(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def main():
    env = load_env(sys.argv[1])
    status, tok = call("POST", TOKEN_URL, body={"appId": env.get("QQ_APP_ID", ""),
                                                "clientSecret": env.get("QQ_CLIENT_SECRET", "")})
    token = tok.get("access_token")
    if not token:
        print(f"拿不到 access token：HTTP {status} {tok.get('message', '')}（查 QQ_APP_ID / QQ_CLIENT_SECRET、IP 白名单）")
        return 1
    h = {"Authorization": f"QQBot {token}"}
    groups, open_groups = split(env.get("QQBOT_GROUP_OPENIDS")), set(split(env.get("QQBOT_OPEN_GROUP_OPENIDS")))
    problems = 0
    print(f"{'群':<14} {'审批':<4} {'身份':<6} {'主动发言':<6} {'消息范围':<14} 入群申请接口")
    for i, g in enumerate(groups):
        if i:
            time.sleep(2.5)  # info / bot_state / join_request_list 都是 30 QPM
        q = quote(g, safe="")
        _, info = call("GET", f"{API}/v2/groups/{q}/info", h)
        s, bs = call("GET", f"{API}/v2/groups/{q}/bot_state", h)
        sj, jr = call("GET", f"{API}/v2/groups/{q}/join_request_list?limit=1", h)
        name = (info.get("group_name") or "?") + f"({g[:8]}…)"
        role = bs.get("member_role", "?") if s == 200 else f"HTTP{s}"
        proactive = bs.get("allow_proactive_msg") if s == 200 else None
        recv = (bs.get("recv_msg_setting") or "（空）") if s == 200 else "?"
        join = "正常" if sj == 200 else f"HTTP {sj} {jr.get('message', '')}"
        issues = []
        if role not in ("admin", "owner"):
            issues.append("不是群管理员：入群审批、踢人、@全体成员不工作")
        if proactive is not True:
            issues.append("没开「机器人主动在群聊内发言」：欢迎语、公告发不出去")
        if recv != "all":
            issues.append("消息范围不是「获取群内全部消息」：没有连续对话（只是提示）")
        if sj != 200:
            issues.append("入群申请接口不可用")
        print(f"{name:<14} {'开放' if g in open_groups else '订单号':<4} {role:<6} {str(proactive):<6} {recv:<14} {join}")
        for msg in issues:
            print(f"    - {msg}")
        problems += sum(1 for m in issues if "只是提示" not in m)
    admin = env.get("QQBOT_ADMIN_GROUP_OPENID", "").strip()
    if admin:
        if groups:
            time.sleep(2.5)
        q = quote(admin, safe="")
        _, info = call("GET", f"{API}/v2/groups/{q}/info", h)
        s, bs = call("GET", f"{API}/v2/groups/{q}/bot_state", h)
        name = (info.get("group_name") or "?") + f"({admin[:8]}…)"
        role = bs.get("member_role", "?") if s == 200 else f"HTTP{s}"
        proactive = bs.get("allow_proactive_msg") if s == 200 else None
        recv = (bs.get("recv_msg_setting") or "（空）") if s == 200 else "?"
        print(f"{name:<14} {'负责人群':<4} {role:<6} {str(proactive):<6} {recv:<14} （不用）")
        issues = []
        if s != 200:
            issues.append(f"查不到机器人在负责人群的状态（HTTP {s} {bs.get('message', '')}），机器人在不在这个群里？")
        elif proactive is not True:
            issues.append("没开「机器人主动在群聊内发言」：审批通知、工单发不进负责人群，会改发群主私聊")
        if admin in groups:
            issues.append("QQBOT_ADMIN_GROUP_OPENID 也在 QQBOT_GROUP_OPENIDS 里，容器会拒绝启动")
        for msg in issues:
            print(f"    - {msg}")
        problems += len(issues)
    bad_open = open_groups - set(groups)
    if bad_open:
        print(f"QQBOT_OPEN_GROUP_OPENIDS 里有 {len(bad_open)} 个群不在 QQBOT_GROUP_OPENIDS 里，容器会拒绝启动")
        problems += 1
    if problems:
        print("群内设置在群里改：进入群管理 → 群成员中点机器人头像进入资料页 → 右上角设置")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
