#!/usr/bin/env python3
"""Agents 页的数据和头像 (panel.py 用), 不依赖 agmux。
会话: `claude agents --json` (前台 interactive + 后台 background) 并上 `herdr agent list` (哪个在哪个 pane、状态; 不是 claude 的 agent 也算);
模型 / 上下文: herdr pane 上报的 tokens.model / tokens.ctx 优先 (statusline 用 `herdr pane report-metadata` 报的), 没有就读 transcript 尾部估算。
头像绑定 (会话名 → 头像 id) 和置顶 (会话名 → RFC 3339 时间) 存在插件状态目录的 avatars.json / pins.json; 第一次运行时若装过 agmux,
从它的同名文件拷一份过来 (两边格式一样)。头像集: 配置目录 avatars/<id>/<state>/*.png 盖住插件自带的 avatars/。

头像显示用 kitty 图形协议的 Unicode 占位符 (和 agmux board 同一套): 图片上传一次拿到 id, 之后卡片里只是一串占位符字符,
前景色 = 图片 id。curses 没法写这种字符 (私有区码点 + 组合标记), 所以在 scr.refresh() 之后直接往 tty 写原始序列。
herdr 的 pane 实测会回应 kitty 图形查询 (OK), 占位符是否显示要看宿主终端; 不支持时画文字头像。
"""
import base64, datetime, glob, hashlib, json, os, re, shutil, struct, subprocess, time, zlib

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("HERDR_PLUGIN_STATE_DIR") or "/tmp"
CONF_DIR = os.environ.get("HERDR_PLUGIN_CONFIG_DIR") or HERE
AVATARS_JSON = os.path.join(STATE_DIR, "avatars.json")
PINS_JSON = os.path.join(STATE_DIR, "pins.json")
SET_DIRS = [os.path.join(CONF_DIR, "avatars"), os.path.join(HERE, "avatars")]  # 用户的盖住自带的
AGMUX_STATE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local/state"), "agmux")
for _f in (AVATARS_JSON, PINS_JSON):  # 一次性: 装过 agmux 就沿用它的头像绑定和置顶
    if not os.path.exists(_f) and os.path.isfile(os.path.join(AGMUX_STATE, os.path.basename(_f))):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            shutil.copyfile(os.path.join(AGMUX_STATE, os.path.basename(_f)), _f)
        except OSError:
            pass
try:
    _cols = int(json.load(open(os.path.join(CONF_DIR, "config.json"))).get("avatar_cols", 6))
except (OSError, ValueError, TypeError, AttributeError):
    _cols = 6
# 头像槽 avatar_cols 列 × 3 行 (卡片 3 行内容; 试过 4 行, 卡片太高)。图补成正方形后被 kitty 拉伸铺满这些格子, 槽的像素宽高比
# 就是显示出来的比例: 6×3 的修长最自然 (试过 7×3 和不补边, 都显得矮胖)。看着胖调小, 瘦调大
SLOT, ROWS = max(4, min(_cols, 12)), 3
DIAC = (0x0305, 0x030D, 0x030E, 0x0310, 0x0312, 0x033D, 0x033E, 0x033F, 0x0346, 0x034A, 0x034B, 0x034C)  # kitty 的行/列号 0..11 (官方 rowcolumn-diacritics 的前 12 个; 槽最宽 9 列)
STATE_DIRS = {"idle": ("idle",), "think": ("think", "working"), "hi": ("hi", "attention"), "success": ("success", "done")}


def jload(p):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return {}


def jsave(p, d):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(p + ".tmp", p)


def run(*a, t=10):
    try:
        return subprocess.run(a, capture_output=True, text=True, timeout=t).stdout
    except Exception:
        return ""


# ── 头像集 ──
def sets():
    """id → 目录; 用户目录里同 id 的盖住内置的; 只算有 idle 帧的"""
    out = {}
    for base in reversed(SET_DIRS):
        for d in sorted(os.listdir(base)) if os.path.isdir(base) else []:
            p = os.path.join(base, d)
            if frames(p, "idle"):
                out[d] = p
    return dict(sorted(out.items(), key=lambda kv: (kv[1].startswith(SET_DIRS[0]) is False, kv[0])))  # 用户的排前面


def frames(set_dir, state):
    """某个状态的帧文件 (排序; 跳过 idle_v2.png 这种「另一版」)"""
    for n in STATE_DIRS.get(state, (state,)):
        d = os.path.join(set_dir, n)
        if os.path.isdir(d):
            fs = sorted(f for f in os.listdir(d) if f.endswith(".png") and not f.startswith(".") and not re.search(r"_v\d+\.png$", f))
            if fs:
                return [os.path.join(d, f) for f in fs]
    return []


def fnv32a(s):
    h = 0x811C9DC5
    for b in s.encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def avatar_of(name, avail):
    """绑定的 (avatars.json) 优先, 没绑或绑的这台没有 → 按名字稳定挑一个; 没有任何头像集 → None"""
    bound = jload(AVATARS_JSON).get(name)
    if bound in avail:
        return bound
    ids = list(avail)
    return ids[fnv32a(name) % len(ids)] if ids else None


def bind(name, aid):
    d = jload(AVATARS_JSON)
    d[name] = aid
    jsave(AVATARS_JSON, d)


# ── 置顶 ──
def toggle_pin(name):
    d = jload(PINS_JSON)
    if name in d:
        d.pop(name)
        pinned = False
    else:
        d[name] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        pinned = True
    jsave(PINS_JSON, d)
    return pinned


# ── 会话 ──
_git = {}


def repo_key(cwd):
    """同一个项目 = 同一个 git common dir (worktree 也算); 不在 git 里就是目录本身"""
    if cwd not in _git:
        d = cwd
        while d and not os.path.isdir(d) and os.path.dirname(d) != d:  # 进程所在目录被删了 (cd 进去后删掉): 按还在的上级算
            d = os.path.dirname(d)
        out = run("git", "-C", d, "rev-parse", "--path-format=absolute", "--git-common-dir").strip() if d else ""
        _git[cwd] = out or cwd
    return _git[cwd]


def tree_key(cwd):
    """同一个 worktree = 同一个 git 顶层目录 (repo_key 是整个仓库, 各 worktree 算一个); 不在 git 里就是目录本身"""
    if ("tree", cwd) not in _git:
        d = cwd
        while d and not os.path.isdir(d) and os.path.dirname(d) != d:
            d = os.path.dirname(d)
        _git[("tree", cwd)] = (run("git", "-C", d, "rev-parse", "--show-toplevel").strip() if d else "") or cwd
    return _git[("tree", cwd)]


def branch_of(cwd):
    return run("git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD", t=3).strip()


def sort_rows(rows):
    rows.sort(key=lambda r: (r["bg"], not r["pinned"], r["pin_at"], r["name"].lower()))  # 前台在前; 置顶按置顶先后, 其余按名字
    return rows


STATUS = {"busy": "working", "running": "working", "waiting": "blocked", "needs_input": "blocked"}  # claude agents 的状态 → 卡片用的 (和 herdr 一致)


def pct(v):
    """"▰▱▱ 11%" / "11%" / 11 → 11; 认不出 → -1"""
    m = re.search(r"(\d+)\s*%", str(v or ""))
    return int(m.group(1)) if m else (int(v) if isinstance(v, int) else -1)


_stats = {}


def transcript_stats(sid, cwd):
    """-> (模型, 上下文 %, 角色) 从会话 transcript 估: 最后一条 assistant 的 usage (输入 + 缓存读写) / 窗口; 角色 = agent-setting。按 mtime 缓存"""
    if not sid:
        return "", -1, ""
    p = os.path.join(HOME, ".claude/projects", re.sub(r"[/.]", "-", cwd or ""), sid + ".jsonl")
    if not os.path.isfile(p):
        p = next(iter(glob.glob(os.path.join(HOME, ".claude/projects/*", sid + ".jsonl"))), "")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return "", -1, ""
    if _stats.get(p, (None,))[0] == mt:
        return _stats[p][1]
    model, used, role = "", -1, ""
    try:
        with open(p, "rb") as f:
            head = f.read(65536)
            f.seek(max(0, os.path.getsize(p) - 524288))
            tail = f.read()
        m = re.search(rb'"agentSetting":"([^"]+)"', head + tail)
        role = m.group(1).decode() if m else ""
        for line in reversed(tail.splitlines()):
            if b'"type":"assistant"' in line and b'"usage"' in line:
                msg = json.loads(line).get("message") or {}
                u = msg.get("usage") or {}
                used = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                model = msg.get("model") or ""
                break
    except (OSError, ValueError):
        pass
    # ponytail: 窗口按模型猜 (haiku 200k, 其它 1M, 和 Claude Code 5.x 的默认一致); 改了默认窗口或用了别的模型就会偏, 到时读 statusline 的 used_percentage
    win = 200_000 if "haiku" in model else 1_000_000
    nice = re.sub(r"^claude-([a-z]+)-(\d+)-(\d+).*", lambda mm: f"{mm.group(1).title()} {mm.group(2)}.{mm.group(3)}", model)
    out = (nice, min(100, used * 100 // win) if used >= 0 else -1, role)
    _stats[p] = (mt, out)
    return out


_peers = {}


def peers_of(sid, cwd):
    """-> 给这个会话发过跨会话消息的会话名 (transcript 里 origin.kind=peer 的 name)。按文件偏移增量读"""
    p = os.path.join(HOME, ".claude/projects", re.sub(r"[/.]", "-", cwd or ""), (sid or "") + ".jsonl")
    if not os.path.isfile(p):
        p = next(iter(glob.glob(os.path.join(HOME, ".claude/projects/*", (sid or "") + ".jsonl"))), "")
    off, names = _peers.get(p, (0, set()))
    try:
        with open(p, "rb") as f:
            f.seek(off)
            data = f.read()
    except OSError:
        return names
    end = data.rfind(b"\n") + 1  # 只吃完整的行, 半行留到下次
    names |= {m.decode() for m in re.findall(rb'"origin":\{"kind":"peer"[^}]*?"name":"([^"]+)"', data[:end])}
    _peers[p] = (off + end, names)
    return names


JOB = re.compile(r"^(?:\S*/)?(?:codex (exec)|node\S* \S*codex-companion\.mjs (\w+))\b")
ACPX = re.compile(r"(?:^|[\s/])acpx(?:\.m?js)? (.*)")


def codex_jobs(owners, sids={}, workspace=None):
    """Claude 会话自己跑起来的无头 agent: Bash 里的 codex exec / Codex 插件的 codex-companion review|task… / acpx 驱动的
    任意 agent (agy-ask 就是 acpx agy -s …)。它们没有终端, claude 和 herdr 的 agent 列表里都没有。认是谁派的:
    1) 顺着父进程往上找, 碰到 owners (pid → 卡片) 里某个会话的 claude 进程; 2) 脚本被 nohup/& 甩成孤儿时父链断了,
    退到进程环境里继承的 CLAUDE_CODE_SESSION_ID (sids: session id → 卡片); 3) 再退到 HERDR_WORKSPACE_ID 是本 workspace"""
    procs = {}
    for ln in run("ps", "-axo", "pid=,ppid=,args=").splitlines():
        f = ln.split(None, 2)
        if len(f) == 3:
            procs[f[0]] = (f[1], f[2])
    out = []
    for pid, (ppid, args) in procs.items():
        m, x = JOB.match(args), ACPX.search(args)
        if x:  # acpx … <agent> -s <会话名> "<提问>" / acpx … <agent> exec "…"; 会话管理 (sessions new / set model …) 和 queue owner 不算
            rest = x.group(1)
            ms = re.search(r"(?:^|\s)([\w.-]+)\s+(?:-s|--session)\s+(\S+)(?!\S)(?!\s+(?:set|cancel|status)\b)", rest) or re.search(r"(?:^|\s)([\w.-]+)\s+(exec)\b", rest)
            if not ms or "__queue-owner" in rest or re.search(r"\ssessions\s", " " + rest):
                continue
        elif not m:
            continue
        q, hops = ppid, 0
        while q not in owners and q in procs and hops < 10:  # 一般 2~4 跳: codex ← zsh -c ← claude, 中间可能隔着脚本
            q, hops = procs[q][0], hops + 1
        esid = env_of(pid, "CODEX_COMPANION_SESSION_ID") or env_of(pid, "CLAUDE_CODE_SESSION_ID")
        own = owners.get(q) or sids.get(esid)
        # 是别的 workspace 的会话派的就不算; 只有不是 Claude 会话起的 (自己在 pane 里敲的脚本) 才看 HERDR_WORKSPACE_ID
        if not own and not (workspace and not esid and env_of(pid, "HERDR_WORKSPACE_ID") == workspace):
            continue
        own = own or {"name": "", "sid": None, "cwd": ""}
        cwd = os.path.realpath(f"/proc/{pid}/cwd") if os.path.isdir(f"/proc/{pid}") else own["cwd"]  # macOS 没有 /proc, 退到派它的会话的目录
        mm = re.search(r"\s(?:-m|--model)[ =](\S+)", args)
        me = re.search(r"model_reasoning_effort=['\"]?(\w+)", args)
        r = dict(id=pid, sid=None, cwd=cwd, bg=False, status="working", model=(mm.group(1) if mm else "") + (f"·{me.group(1)}" if me else ""), ctx=-1, role="",
                 pane=None, tab=None, via=own["name"], owner_sid=own["sid"])
        if x:
            mc = re.search(r"--cwd\s+(\S+)", rest)
            r.update(kind=ms.group(1), name=ms.group(2) if ms.group(2) != "exec" else f"{ms.group(1)} exec {pid}",
                     acpx=dict(agent=ms.group(1), session=ms.group(2), cwd=mc.group(1) if mc else cwd))
        else:
            r.update(kind="codex", name=f"codex {m.group(1) or m.group(2)} {pid}")
        out.append(r)
    return out


def job_log(r):
    """无头 codex 的输出文件: codex exec 的 stdout 重定向到的文件; Codex 插件的任务 stdout 是管道, 退到插件给这个会话记的、还在跑的任务日志"""
    pid = r["id"]
    if os.path.isdir(f"/proc/{pid}"):
        out = os.path.realpath(f"/proc/{pid}/fd/1")
    else:  # macOS 没有 /proc
        out = next((ln[1:] for ln in run("lsof", "-a", "-p", pid, "-d", "1", "-Fn").splitlines() if ln.startswith("n")), "")
    if os.path.isfile(out):
        return out
    jobs = []
    for f in glob.glob(os.path.join(HOME, ".claude/plugins/data/codex-openai-codex/state/*/jobs/*.json")):
        j = jload(f)
        if r.get("owner_sid") and j.get("sessionId") == r["owner_sid"] and j.get("status") in ("running", "queued") and os.path.isfile(j.get("logFile") or ""):
            jobs.append((str(j.get("pid")) == pid, j.get("startedAt") or "", j["logFile"]))
    return max(jobs)[2] if jobs else ""


def launched_by():
    """后台会话 id → 起它的会话 id (逗号分隔): Claude Code daemon 的 roster 里每个 worker 的 dispatch.env 记着"""
    ws = jload(os.path.join(HOME, ".claude/daemon/roster.json")).get("workers") or {}
    return {w.get("sessionId"): (w.get("dispatch") or {}).get("env", {}).get("CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS") or "" for w in ws.values()}


_sid_names = {}


def sid_name(sid, names):
    """会话 id → 名字: 先查当前在跑的; /clear 过的老 id 不在了, 从它 transcript 开头的 agent-name / custom-title 取"""
    if names.get(sid):
        return names[sid]
    if sid not in _sid_names:
        p = next(iter(glob.glob(os.path.join(HOME, ".claude/projects/*", sid + ".jsonl"))), "")
        try:
            with open(p, "rb") as f:
                m = re.search(rb'"(?:agentName|customTitle)":"([^"]+)"', f.read(16384))
        except OSError:
            m = None
        _sid_names[sid] = m.group(1).decode() if m else ""
    return _sid_names[sid]


def env_of(pid, key):
    """另一个进程启动时的环境变量: Linux 读 /proc/<pid>/environ, macOS 用 ps -E (同用户的进程才读得到)"""
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            env = f.read().decode(errors="replace").split("\0")
    except OSError:
        env = run("ps", "-Eww", "-o", "command=", "-p", str(pid)).split()
    return next((e.split("=", 1)[1] for e in env if e.startswith(key + "=")), "")


_cx = {}


def codex_stats(sid):
    """codex 会话 → (模型·档位, 上下文 %): 读它的 rollout (~/.codex/sessions/**/rollout-*-<id>.jsonl) 尾巴上最后一条
    turn_context (model / effort) 和 token_count (上一轮输入 / 窗口)。按 mtime 缓存"""
    p = next(iter(glob.glob(os.path.join(HOME, f".codex/sessions/*/*/*/rollout-*-{sid}.jsonl")))) if sid else ""
    try:
        mt = os.path.getmtime(p)
        if _cx.get(p, (None,))[0] == mt:
            return _cx[p][1]
        with open(p, "rb") as f:
            f.seek(max(0, os.path.getsize(p) - 1048576))
            tail = f.read().splitlines()
    except (OSError, StopIteration):
        return "", -1
    model, ctx = "", -1
    for line in reversed(tail):
        if not model and b'"type":"turn_context"' in line:
            pl = json.loads(line).get("payload") or {}
            model = (pl.get("model") or "") + (f"·{pl['effort']}" if pl.get("effort") else "")
        elif ctx < 0 and b'"type":"token_count"' in line:
            info = (json.loads(line).get("payload") or {}).get("info") or {}
            win, used = info.get("model_context_window"), (info.get("last_token_usage") or {}).get("input_tokens")
            ctx = min(100, used * 100 // win) if win and used is not None else -1
        if model and ctx >= 0:
            break
    _cx[p] = (mt, (model, ctx))
    return model, ctx


def codex_sid(pid, title):
    """交互 codex 进程 → 会话 id: `codex resume <id>` 直接有; 否则按终端标题 ("<线程名> | <目录>") 去 session_index 里找同名线程 (取最后一条)"""
    m = re.search(r"\bresume\s+([0-9a-f-]{36})", run("ps", "-o", "args=", "-p", str(pid)))
    if m:
        return m.group(1)
    name = (title or "").split(" | ")[0]
    sid = ""
    try:
        with open(os.path.join(HOME, ".codex/session_index.jsonl")) as f:
            for ln in f:
                if f'"thread_name":{json.dumps(name, ensure_ascii=False)}' in ln.replace(", ", ","):
                    sid = json.loads(ln).get("id") or sid
    except OSError:
        pass
    return sid


def fetch(cwd, herdr_bin="herdr", workspace=None):
    """面板所在 herdr workspace 里的 agent + 不在 herdr pane 里的会话 (后台 / 别的终端里开的), 后者只要它的 worktree 是这个
    workspace 里某个 agent 的 worktree (或面板自己的), 或嵌在这些 worktree 目录里, 就算这个 workspace 的 (后台会话本身不属于任何 workspace)。
    前台在前、后台在后, 各自置顶的在最前。前台的带 herdr pane id (点了跳过去); 后台的带 attach 用的短 id。
    后台会话还有两条: 从本 workspace 的 pane 里起的 (进程环境里的 HERDR_WORKSPACE_ID), 或本 workspace 的 agent 给它发过消息 (编排者派到别的仓库的 worker)。
    不传 workspace (面板拿不到) 就只按 worktree 算"""
    trees = {tree_key(cwd)}

    def mine(a, c):  # 在 herdr pane 里: 按 workspace; 不在: 按 worktree
        if a and workspace:
            return a.get("workspace_id") == workspace
        t = tree_key(c or "")  # 也算嵌在里面的 worktree: claude --worktree / 派出去的后台 agent 落在 <repo>/.claude/worktrees/<名字>
        return t in trees or any(t.startswith(x.rstrip("/") + "/") for x in trees)
    panes, herd = {}, []
    try:
        herd = json.loads(run(herdr_bin, "agent", "list") or "{}")["result"].get("agents", [])
    except (ValueError, KeyError):
        pass
    for a in herd:
        tk = a.get("tokens") or {}
        if tk.get("kind") == "bg":
            continue
        title = a.get("terminal_title_stripped") or ""
        if a.get("agent") == "codex":  # codex 的标题是 "<线程名> | <目录>", 目录卡片上另有分支行, 只留线程名
            title = title.split(" | ")[0]
        if re.match(r"^\S+@\S+:", title):  # 标题还是 shell 的 "user@host: ~/dir" (agy 不改标题): 不是名字, 用 "agent · pane"
            title = f"{a.get('agent') or 'agent'} · {a['pane_id']}"
        a["_name"] = tk.get("name") or title or a.get("agent") or a["pane_id"]
        # 名字两处来: claude-hud 报的 token 和终端标题。token 可能被从这个 pane 起的后台会话顶掉 (它继承了 HERDR_PANE_ID), 标题不会, 两个都登记
        for n in {a["_name"], a.get("terminal_title_stripped")} - {None, ""}:
            panes[(n, a.get("cwd"))] = a
            panes.setdefault((n, repo_key(a.get("cwd") or "")), a)  # herdr 报进程当前 cwd (会话里 cd 过就变), claude 报启动目录: 退到同仓库同名
    trees |= {tree_key(a.get("cwd") or "") for a in herd if workspace and a.get("workspace_id") == workspace and a.get("cwd")}
    ours = {a["_name"] for a in herd if "_name" in a and workspace and a.get("workspace_id") == workspace}
    rows, used = [], set()
    byid = {a["pane_id"]: a for a in herd if "_name" in a}
    try:
        sessions = json.loads(run("claude", "agents", "--json", t=20) or "[]")
    except ValueError:
        sessions = []
    names = {s.get("sessionId"): s.get("name") for s in sessions}
    launchers = {sid: [x for x in v.split(",") if x] for sid, v in launched_by().items()}
    for s in sessions:
        if not s.get("cwd") or (s.get("pid") and jload(os.path.join(HOME, ".claude/sessions", f"{s['pid']}.json")).get("entrypoint") == "sdk-cli"):
            continue  # sdk-cli = 别的程序用 claude -p 驱动的无头进程 (如 magpie 网关拿它当订阅通道, 回放调用方的对话), 不是 agent, 也没有终端可 attach
        bg = s.get("kind") == "background"
        name = s.get("name") or (s.get("sessionId") or "")[:8]
        # 最准的是会话进程自己环境里的 HERDR_PANE_ID (在哪个 pane 里起的); 名字匹配兜底 (裸 claude 的名字是 derived 的, pane 上报的是 "claude")
        a = None if bg else (byid.get(env_of(s["pid"], "HERDR_PANE_ID")) if s.get("pid") else None) or panes.get((name, s["cwd"])) or panes.get((name, repo_key(s["cwd"])))
        # 后台会话归本 workspace 的另两条: 是本 workspace 的 agent 起的 (daemon 登记的 CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS), 或给它发过消息。
        # 别看后台会话进程里的 HERDR_*: 它是从 daemon 预热的 bg-spare 进程领的, 环境是当初起 daemon 的那个 pane 的, 和谁派的无关
        if not mine(a, s["cwd"]) and not (bg and ours & ({sid_name(x, names) for x in launchers.get(s.get("sessionId"), ())} | peers_of(s.get("sessionId"), s["cwd"]))):
            continue
        r = dict(id=s.get("id") or s.get("sessionId"), sid=s.get("sessionId"), pid=s.get("pid"), name=name, cwd=s["cwd"], bg=bg, kind="claude",
                 status=STATUS.get(s.get("status") or s.get("state"), s.get("status") or s.get("state") or ""), model="", ctx=-1, role="", pane=None, tab=None)
        if a:
            used.add(a["pane_id"])
            r.update(pane=a["pane_id"], tab=a.get("tab_id"), status=a.get("agent_status") or r["status"])
        rows.append((r, a))
    for a in herd:  # herdr 里有、claude 列表里没有的 (别的 agent, 比如 pi)
        if "_name" in a and a["pane_id"] not in used and a["_name"] not in {r["name"] for r, _ in rows} and mine(a, a.get("cwd")):
            rows.append((dict(id=a["pane_id"], sid=None, name=a["_name"], cwd=a.get("cwd"), bg=False, kind=a.get("agent") or "?", status=a.get("agent_status") or "",
                              model="", ctx=-1, role="", pane=a["pane_id"], tab=a.get("tab_id")), a))
    rows += [(r, None) for r in codex_jobs({str(r["pid"]): r for r, _ in rows if r.get("pid")}, {r["sid"]: r for r, _ in rows if r["sid"]}, workspace)]
    pins, avail = jload(PINS_JSON), sets()
    out = []
    for r, a in rows:
        tk = (a or {}).get("tokens") or {}
        if tk.get("name") and tk["name"] != r["name"]:  # token 是别的会话报的 (见上), 模型/上下文不能用
            tk = {}
        r["model"], r["ctx"] = tk.get("model") or r["model"], pct(tk.get("ctx"))
        if r["kind"] == "codex" and r.get("pane") and not r["model"]:  # 交互 codex 不往 herdr 报 token: 读它自己的 rollout
            info = (json.loads(run(herdr_bin, "pane", "process-info", "--pane", r["pane"]) or "{}").get("result") or {}).get("process_info") or {}
            pid = next((p.get("pid") for p in info.get("foreground_processes") or [] if "codex" in (p.get("name") or "")), None)
            if pid:
                r["model"], r["ctx"] = codex_stats(codex_sid(pid, (a or {}).get("terminal_title_stripped")))
        if not r["model"] or r["ctx"] < 0:
            m_, c_, role = transcript_stats(r["sid"], r["cwd"])
            r["model"], r["ctx"], r["role"] = r["model"] or m_, r["ctx"] if r["ctx"] >= 0 else c_, role
        else:
            r["role"] = transcript_stats(r["sid"], r["cwd"])[2]
        r["role"] = r.get("via") and "← " + r["via"] or r["role"]
        r["branch"] = branch_of(r["cwd"])
        r["pinned"] = r["name"] in pins
        r["pin_at"] = pins.get(r["name"], "")
        r["avatar"] = avatar_of(r["name"], avail)
        out.append(r)
    return sort_rows(out)


# ── kitty 图片 ──
def write_all(data):
    fd, view = 1, memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.002)
            continue
        view = view[n:]


PNG_SIG = b"\x89PNG\r\n\x1a\n"


def crop_square(raw):
    """PNG 居中裁成正方形 (横图裁左右, 竖图裁上下); 只认 8 位 RGB / RGBA 非交错 (agmux 的头像集都是), 别的原样返回。
    kitty 对 Unicode 占位符的虚拟放置不认裁剪参数, 所以得自己裁像素 (agmux 也是这样)。没有 PIL, 手写: 解 filter → 切 → 不压缩 filter 重新编码"""
    if raw[:8] != PNG_SIG:
        return raw
    chunks, pos = [], 8
    while pos + 8 <= len(raw):
        n, typ = struct.unpack(">I4s", raw[pos:pos + 8])
        chunks.append((typ, raw[pos + 8:pos + 8 + n]))
        pos += 12 + n
    ihdr = next((d for t, d in chunks if t == b"IHDR"), None)
    if not ihdr:
        return raw
    w, h, bd, ct, _, _, il = struct.unpack(">IIBBBBB", ihdr)
    if bd != 8 or ct not in (2, 6) or il or w == h:
        return raw
    bpp = 3 if ct == 2 else 4
    data = zlib.decompress(b"".join(d for t, d in chunks if t == b"IDAT"))
    stride, rows, prev = w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        f, line = data[y * (stride + 1)], bytearray(data[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b_ = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b_) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b_) // 2) & 255
            elif f == 4:
                p = a + b_ - c
                pa, pb, pc = abs(p - a), abs(p - b_), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b_ if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    if bpp == 4 and rows[0][3] == 0:  # 带框的头像 (四角透明, 8:9): 补透明边成正方形 (裁的话框会被切掉), 放进 6×3 显得修长
        side = max(w, h)
        px, py = (side - w) // 2, (side - h) // 2
        blank = bytes(side * 4)
        pad = [blank] * py + [bytes(px * 4) + bytes(r) + bytes((side - w - px) * 4) for r in rows] + [blank] * (side - h - py)
        body = b"".join(b"\x00" + r for r in pad)
    else:
        side = min(w, h)
        x0, y0 = (w - side) // 2, (h - side) // 2
        body = b"".join(b"\x00" + bytes(r[x0 * bpp:(x0 + side) * bpp]) for r in rows[y0:y0 + side])

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return PNG_SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, ct, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(body, 6)) + chunk(b"IEND", b"")


def squared(path):
    """裁好的正方形 PNG 字节; 磁盘缓存 (按路径 + 修改时间), 解码不快, 每张只做一次"""
    cache = os.path.join(os.environ.get("HERDR_PLUGIN_STATE_DIR") or "/tmp", "avatar-square")
    key = hashlib.sha1(f"{path}|{os.path.getmtime(path)}|v4".encode()).hexdigest()[:16] + ".png"
    p = os.path.join(cache, key)
    try:
        return open(p, "rb").read()
    except OSError:
        pass
    out = crop_square(open(path, "rb").read())
    try:
        os.makedirs(cache, exist_ok=True)
        open(p, "wb").write(out)
    except OSError:
        pass
    return out


class Images:
    """图片上传一次, 之后只画占位符。id 取 1..250 (用 256 色索引当前景色, curses 能设; agmux 用 24 位 id, 两边撞上的可能很小)"""

    def __init__(self):
        self.ids, self.nxt = {}, 1  # path → (id, 列数)

    def id_for(self, path):
        """-> (id, 列数) 或 None; 图统一裁成正方形, 列数恒为 SLOT"""
        if path in self.ids:
            return self.ids[path]
        if self.nxt > 250:
            return None
        try:
            raw = squared(path)
        except (OSError, zlib.error, struct.error):
            return None
        cols = SLOT
        b64 = base64.b64encode(raw).decode()
        i, self.nxt = self.nxt, self.nxt + 1
        chunks = [b64[o:o + 4096] for o in range(0, len(b64), 4096)] or [""]
        for n, c in enumerate(chunks):
            more = 0 if n == len(chunks) - 1 else 1
            head = f"a=T,U=1,f=100,q=2,i={i},c={cols},r={ROWS},m={more}" if n == 0 else f"m={more}"
            write_all(f"\x1b_G{head};{c}\x1b\\".encode())
        self.ids[path] = (i, cols)
        return self.ids[path]

    def draw(self, cells):
        """cells: [(x, y, id, 列数)] 槽左上角的屏幕位置 (0 起), 图在槽里居中; 在 curses refresh 之后调。
        DECSC/DECRC 保存还原光标, 免得 curses 的光标记账错位"""
        if not cells:
            return
        out = ["\x1b7"]
        for x, y, i, cols in cells:
            out.append(f"\x1b[38;5;{i}m")
            for r in range(ROWS):
                out.append(f"\x1b[{y + r + 1};{x + (SLOT - cols) // 2 + 1}H" + "".join(chr(0x10EEEE) + chr(DIAC[r]) + chr(DIAC[c]) for c in range(cols)))
        out.append("\x1b[39m\x1b8")
        write_all("".join(out).encode())


def state_of(status):
    """会话状态 → 头像用的状态目录"""
    return "think" if status == "working" else "idle" if status in ("idle", "", "done") else "hi"


def frame_path(set_dir, status, tick):
    fs = frames(set_dir, state_of(status)) or frames(set_dir, "idle")
    return fs[(tick % len(fs)) if len(fs) > 1 and state_of(status) != "idle" else 0] if fs else None
