#!/usr/bin/env python3
# respire —— Respire Runtime × Kimi Code 记忆插件（hook 端单入口）
# 移植自 respire-dimcode hooks/respire.py（基线 0.5.4），Kimi 适配：
#   SessionStart 输出不进模型上下文（观察型事件）→ 状态探测引导改写 .pending_nudge，
#   由首个 UserPromptSubmit 读出并置顶带出；规则常驻改走 systemPromptPath + sessionStart.skill；
#   Stop 阻断用 hookSpecificOutput.permissionDecision JSON；注入/回执文案全中文（沿用 workbuddy 措辞）。
# 用法: python3 respire.py <SessionStart|UserPromptSubmit|Stop>   （事件 JSON 走 stdin）
# Automatic guidance fails open; identified writes fail closed. Both use exit 0.
from __future__ import annotations

import hmac
import json
import os
import posixpath
import re
import sys
import time
from urllib.parse import unquote, urlencode, urlsplit

from respire_runtime import RuntimeClient, contains_secret

VERSION = "0.1.10"

# HTTP deadlines leave room for hook output inside the host's 20-second limit.
RECALL_T = 14
PROBE_T = 3
SHOW_T = 3
LOG_MAX = 256 * 1024

DEFAULTS = {
    "recall_threshold": 0.0,    # 0=不额外过滤 Runtime 返回的标题
    "recall_limit": 5,          # 取前 N 条
    "min_prompt_chars": 2,      # 1 字跳过，2 字起检索
    "session_rules": True,      # SessionStart 是否做状态探测并写 .pending_nudge（Kimi 下简则由 systemPromptPath 常驻承担）
    "budget_chars": 1500,       # 单轮注入总字数预算
    "log": True,                # hook.log 轻量留痕（每事件一行，复盘时灵时不灵的抓手）
    "enabled": True,           # 总开关：false=记忆层全线静默（Kimi 插件页亦可整插件 disable）
    "store_nudge_every": 1,     # Stop 存储检查节流：1=每轮、N=每 N 轮一次、0=关闭（每轮=多一轮模型小调用）
    "skip_prefixes": [],        # 宿主内部提示白名单：命中这些前缀的 prompt 不召回也不落库（默认空，按需配置）
}

# Explicit store prefixes hand placement to the model; the hook writes nothing.
STORE_PREFIX = re.compile(r"^(?:记|存|记录|记住|remember|store)\s*[:：]\s*", re.I)
# 本轮跳过召回
SKIP_PREFIX = re.compile(r"^(?:/nomem|#nomem)\b")
# Kimi 斜杠命令剥除：/skill:respire:respire、/respire:recall 等命令 token 会污染召回 query，须剥掉
SLASH_PREFIX = re.compile(r"^/[^\s]+(\s+|$)")
SECRET_SKIP = ("【respire · skipped】The input looks like it contains a credential — it was not sent "
               "to the memory engine. Provide only the fact with the secret removed, or a safe location pointer.")

LOGIN_NUDGE = "Note: Runtime has no signed-in account. Use the Respire host account settings; the plugin does not manage credentials."
EMPTY_NUDGE = 'Note: the memory store is empty. Request storage with "remember: <fact>"; read /v1/prompt and candidate bodies before choosing placement.'
NO_MODEL = "Note: Runtime reports no indexed memories. Inspect /v1/models/catalog and /v1/models/active-assets in the host before changing models."
PROBE_FAIL = "Note: Respire Runtime /v1 status is unavailable. Check the host Runtime, local endpoint and Bearer access; no automatic write was attempted."


_REDACT = [
    (re.compile(r"(?i)(password|passwd|pwd|密码|口令)\s*[:=：]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\b(sk|ghp|gho|github_pat|AKIA|xox)[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\b\d{11,19}\b"), "[NUM]"),
]


def redact(s: str) -> str:
    """日志脱敏：口令式赋值、token 前缀、11-19 位长数字（手机/卡号）。
    日志只用于诊断，绝不落明文凭据。"""
    try:
        for pat, rep in _REDACT:
            s = pat.sub(rep, s)
    except Exception:
        pass
    return s


def data_dir() -> str:
    """运行时数据目录（hook.log / .nudge_counter / .pending_nudge）：
    显式环境变量 → 脚本目录兜底（Kimi 未文档化插件数据目录机制）。"""
    d = os.environ.get("RESPITE_DATA", "")
    if d:
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except Exception:
            pass
    return os.path.dirname(os.path.abspath(__file__))


def log_event(cfg: dict, event: str, outcome: str, detail: str = "", ms=None):
    """轻量留痕：hook.log 单行 JSONL、超 256KB 整文件清轮；日志失败绝不影响主链。
    config log:false 关闭。字段：ts/ev/out/ms（耗时毫秒）/d（摘要）。"""
    if not cfg.get("log", True):
        return
    try:
        path = os.environ.get("RESPITE_LOG") or os.path.join(data_dir(), "hook.log")
        try:
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX:
                os.remove(path)
        except Exception:
            pass
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "ev": event, "out": outcome}
        if ms is not None:
            rec["ms"] = int(ms)
        if detail:
            rec["d"] = redact(detail)[:160]
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _typed(val, ref) -> bool:
    if isinstance(ref, bool):
        return isinstance(val, bool)
    if isinstance(ref, (int, float)):
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    return isinstance(val, type(ref))


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    path = os.environ.get("RESPITE_CONFIG") or os.path.join(
        data_dir(), "respire.config.json")
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict):
            for key, ref in DEFAULTS.items():
                if key in doc and _typed(doc[key], ref):
                    cfg[key] = doc[key]
    except Exception:
        pass  # 配置缺失/损坏 → 用默认值，绝不拦
    return cfg


def runtime_client() -> RuntimeClient:
    return RuntimeClient(timeouts={"health": PROBE_T * 1000, "recall": RECALL_T * 1000})


# 一次收尾锁（复核整改）：每会话独立锁文件，O_CREAT|O_EXCL 原子独占——并发 Stop 只有一个能落锁；
# 锁不设 TTL：只有新的真实请求（mark_prompt）会删除它重新武装；无法落锁（目录不可写等）一律放行，
# 绝不在没有锁保护的情况下 block。写回执/时刻存于尽力维护的 per-session map（temp+rename 原子替换），
# map 仅作诊断，不参与 Stop 决策；失败或旧快照回滚均不影响一次锁。


def _turn_dir():
    base = os.environ.get("RESPITE_TURN_STATE") or data_dir()
    if base.endswith(".json") or base.endswith(".store_turn"):
        base = os.path.dirname(base)  # 兼容旧文件路径用法：取目录
    try:
        os.makedirs(base, exist_ok=True)
        return base
    except Exception:
        return None


def _sid_key(session: str) -> str:
    import hashlib
    return hashlib.sha1(("respire-turn-v2:" + (session or "~")).encode("utf-8", "replace")).hexdigest()[:16]


def _latch_path(session: str):
    d = _turn_dir()
    return os.path.join(d, ".latch_" + _sid_key(session)) if d else None


def _map_path():
    d = _turn_dir()
    return os.path.join(d, "turn_map.json") if d else None


def _map_load() -> dict:
    try:
        with open(_map_path(), encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def _map_update(session: str, patch: dict) -> bool:
    """合并更新单会话条目（temp+rename 原子替换）；失败返回 False，绝不抛。"""
    p = _map_path()
    if not p or not session:
        return False
    try:
        m = _map_load()
        entry = m.get(session) if isinstance(m.get(session), dict) else {}
        entry.update(patch)
        m[session] = entry
        if len(m) > 64:  # 只按数量收敛陈旧会话，不按时间让锁/凭证失效
            for k in sorted(m, key=lambda k: float(m[k].get("prompt_ts") or 0))[:len(m) - 64]:
                m.pop(k, None)
        tmp = "%s.%d.tmp" % (p, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(m, f)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def latch_claim(session: str) -> bool:
    """原子一次收尾锁：独占创建成功=True（本次可 block）；已存在/任何失败=False（放行方向）。"""
    p = _latch_path(session)
    if not p:
        return False
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, json.dumps({"ts": time.time()}).encode("utf-8"))
        os.close(fd)
        return True
    except Exception:
        return False  # FileExistsError=已催过；其余失败=无锁不 block


def latch_rearm(session: str) -> None:
    """新真实请求重新武装：删除本会话锁。删不掉时保持上锁（宁可少催，不重复催）。"""
    p = _latch_path(session)
    if not p:
        return
    try:
        os.remove(p)
    except Exception:
        pass


def mark_prompt(session: str):
    """真实用户请求开始：尽力记录 prompt_ts；删除一次收尾锁（重新武装）。"""
    _map_update(session, {"prompt_ts": time.time()})
    latch_rearm(session)


def do_recall(runtime: RuntimeClient, prompt: str, cfg: dict) -> str:
    """Inject titles from RecallResponse; read full bodies only on demand."""
    started = time.monotonic()
    doc = runtime.recall({"query": prompt, "top_k": int(cfg["recall_limit"])})
    hits = doc["hits"]
    if not isinstance(hits, list):
        raise ValueError("invalid recall hits")
    threshold = float(cfg["recall_threshold"])
    lines, used = [], 180
    for hit in hits:
        score, memory = hit["score"], hit["memory"]
        if type(score) not in (int, float) or not isinstance(memory, dict):
            raise ValueError("invalid recall hit")
        if score < threshold:
            continue
        title = memory.get("title") or "(untitled)"
        identifier = memory["id"][:8]
        stale = " →superseded" if memory.get("superseded_by") else ""
        line = f"- [{score:.2f}] {title}（{identifier}）{stale}"
        if lines and used + len(line) + 1 > int(cfg["budget_chars"]):
            break
        lines.append(line)
        used += len(line) + 1
        if len(lines) >= int(cfg["recall_limit"]):
            break
    log_event(cfg, "recall", "hit" if lines else "skip", f"n={len(lines)}",
              (time.monotonic() - started) * 1000)
    if not lines:
        return ""
    return "\n".join([
        f"【respire · auto-recall】matched {len(lines)} item(s) (title tier; "
        "read full bodies via GET /v1/memories/{id} for exact-revision verification, or Runtime /mcp for read-only lookup; scores are relevance, not confidence):",
        *lines,
    ])


def probe_status(runtime: RuntimeClient):
    runtime.connect()
    health = runtime.health_info
    status = runtime.request("GET", "/v1/status/light")
    return bool(health.get("account_id")), status["memory_count"], status["indexed_count"]


def pending_nudge_path() -> str:
    """SessionStart 挂起引导文件：Kimi SessionStart 输出不进上下文，探测到的引导先落盘，
    由首个 UserPromptSubmit 读出、删除并置顶带出。RESPITE_PENDING_NUDGE 供测试覆写。"""
    return os.environ.get("RESPITE_PENDING_NUDGE") or os.path.join(data_dir(), ".pending_nudge")


def write_pending_nudge(text: str) -> None:
    """写挂起引导（已存在则空行拼接，resume 多次探测不丢段）；写失败不打扰主链。"""
    try:
        text = (text or "").strip()
        if not text:
            return
        path = pending_nudge_path()
        old = ""
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    old = f.read().strip()
            except Exception:
                old = ""
        doc = (old + "\n\n" + text) if old else text
        with open(path, "w", encoding="utf-8") as f:
            f.write(doc)
    except Exception:
        pass


def take_pending_nudge() -> str:
    """UserPromptSubmit 起始取走挂起引导：读出即删（删除失败也不重复带出）。"""
    try:
        path = pending_nudge_path()
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        try:
            os.remove(path)
        except Exception:
            pass
        return text
    except Exception:
        return ""


def _prepend(nudge: str, body: str) -> str:
    """挂起引导置顶：有引导则引导在前、召回/回执在后。"""
    if nudge and body:
        return nudge + "\n" + body
    return nudge or body


STORE_PENDING = """[respire · store pending] Nothing was written. This prefix requests memory storage ONLY: store the supplied facts; DO NOT execute engineering tasks described in them.
You MUST read GET /v1/prompt and /v1/agent-config, recall candidates, and read every same-subject candidate's full body via GET /v1/memories/{id} BEFORE deciding (governed writes go strictly through HTTP /v1/*). Abort writes if any show is truncated/failed or Runtime returns 503 index_pending (never treat unindexed responses as empty). Evaluate update > merge > attach > new in that order (passing expected_revision when updating atomically and inspecting descendants before merging); DO NOT create duplicate same-topic siblings or leave candidates unresolved. If Runtime returns 422 candidate_review_required, inspect candidates/show and pass exact_revision or use update/merge.
Create a new important record ONLY AFTER reading the full body of a real, relevant parent; supply parent_id. Without a suitable parent, keep the request pending and explain why. DO NOT guess a parent, force placement, or downgrade important facts to trivial.
Use one matter per record and a complete subject + action + result fact-sentence title, with literal body markers 【Cause】, 【Action】, 【Result】 on separate lines (and 【Trigger】 for confirmed task dates/prerequisites; legacy 【原因】【操作】【结果】【触发】 remain readable on recall).
Confirm storage ONLY from a valid write receipt and read-back of the written id, title and full body. If an issued write has an unknown outcome, DO NOT retry automatically or claim success; inspect GET /v1/memories/receipts/{operationId} and GET /v1/memories/{id} read-only. Read-only, paused and disabled memory policies still apply."""

STORE_NUDGE = "Memory check (automatic, once): if this turn produced new facts, decisions, agreements, lessons or pitfalls, store them before finishing. " + STORE_PENDING.split("\n", 1)[1] + " With no new facts, end without repeating the answer. End after storing or reporting unresolved pending placement."


def on_stop(data: dict, cfg: dict, engine) -> str:
    """Nudge once per real request; never query Runtime during Stop."""
    if data.get("stop_hook_active") is True:
        log_event(cfg, "stop", "active_skip")
        return ""
    if not engine:
        return ""
    every = int(cfg.get("store_nudge_every", 1))
    if every <= 0:
        return ""
    try:  # 节流计数（失败则不拦）
        state = os.environ.get("RESPITE_NUDGE_STATE") or os.path.join(
            data_dir(), ".nudge_counter")
        n = 0
        try:
            with open(state, encoding="utf-8") as f:
                n = int((f.read() or "0").strip())
        except Exception:
            n = 0
        n += 1
        with open(state, "w", encoding="utf-8") as f:
            f.write(str(n))
        if n % every != 0:
            log_event(cfg, "stop", "every_skip", f"n={n} every={every}")
            return ""
    except Exception:
        pass
    session = str(data.get("session_id") or "")
    # 一次收尾锁：O_EXCL 原子独占；无法落锁（含目录不可写）一律放行——绝不无锁 block
    if not latch_claim(session):
        log_event(cfg, "stop", "once_latch_skip")
        return ""
    # Stop does not consume the diagnostic receipt map or global engine timestamps.
    log_event(cfg, "stop", "nudge")
    return json.dumps({"hookSpecificOutput": {"permissionDecision": "deny",
                                              "permissionDecisionReason": STORE_NUDGE}},
                      ensure_ascii=False)


def on_prompt(data: dict, cfg: dict, engine) -> str:
    prompt = data.get("prompt")
    if not isinstance(prompt, str):
        log_event(cfg, "prompt", "bad_prompt", "非字符串")
        return ""
    prompt = prompt.strip()
    nudge = ""  # Only a real prompt may consume deferred SessionStart guidance.
    if not prompt:
        log_event(cfg, "prompt", "nomem_or_empty", prompt[:40])
        return nudge
    session = str(data.get("session_id") or "")
    if SKIP_PREFIX.match(prompt):
        nudge = take_pending_nudge()
        mark_prompt(session)  # A real /nomem request skips recall, not request registration.
        log_event(cfg, "prompt", "nomem_or_empty", prompt[:40])
        return nudge
    for pat in (cfg.get("skip_prefixes") or []):   # 宿主内部提示白名单：不召回不落库
        if isinstance(pat, str) and pat and prompt[:len(pat)].lower() == pat.lower():
            log_event(cfg, "prompt", "internal_skip", pat)
            return nudge
    nudge = take_pending_nudge()
    mark_prompt(session)  # Internal prompts above never rearm the one-shot latch.
    if contains_secret(prompt):
        # 只记固定原因码：redact 不覆盖 api_key/token/secret 普通赋值与 Bearer 值，
        # 落任何输入摘要都可能把凭据带进日志——凭据轮日志零内容
        log_event(cfg, "prompt", "secret_skip")
        return nudge + "\n" + SECRET_SKIP if nudge else SECRET_SKIP
    m = SLASH_PREFIX.match(prompt)                 # 剥斜杠命令 token（/skill:…、/respire:…），防污染召回 query
    if m:
        prompt = prompt[m.end():].strip()
        if not prompt:
            log_event(cfg, "prompt", "slash_only", "")
            return nudge                           # 裸命令轮无实义，带出引导即可
    m = STORE_PREFIX.match(prompt)
    if m:
        rest = prompt[m.end():].strip()
        log_event(cfg, "store", "pending_placement")
        return _prepend(nudge, STORE_PENDING if rest else "")
    if len(prompt) < int(cfg["min_prompt_chars"]):
        log_event(cfg, "prompt", "too_short", prompt[:40])
        return nudge
    try:
        recalled = do_recall(engine, prompt, cfg)
    except Exception:
        write_pending_nudge(nudge)
        raise
    return _prepend(nudge, recalled)


SHELL_TOOLS = {"bash", "shell", "exec", "exec_command", "run_shell_command", "terminal"}
WRITE_TOOLS = {"remember", "update", "attach", "extract", "forget", "restore"}
MEMORY_ID = re.compile(r"[a-fA-F0-9]{8,64}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")


def _shell_words(command: str) -> list:
    """Read literal shell words without evaluating substitutions or wrappers."""
    tokens, word = [], []
    quote, started, dynamic, plain = "", False, False, True
    i = 0
    while i < len(command):
        char = command[i]
        if quote == "'":
            if char == "'":
                quote = ""
            else:
                word.append(char)
        elif char == "\\":
            plain = False
            if i + 1 >= len(command):
                raise ValueError("unfinished escape")
            following = command[i + 1]
            if not quote or following in ('"', "\\", "$", chr(96), "\n"):
                if following != "\n":
                    word.append(following)
                    started = True
                i += 1
            else:
                word.append(char)
        elif quote:
            if char == quote:
                quote = ""
            else:
                dynamic |= char in ("$", chr(96))
                word.append(char)
        elif char in ("'", '"'):
            quote, started, plain = char, True, False
        elif char == "#" and not started:
            while i + 1 < len(command) and command[i + 1] != "\n":
                i += 1
        elif char.isspace() or char in ";&|<>()":
            if started:
                tokens.append(("".join(word), dynamic, False, plain and "".join(word).isdigit() and char in "<>"))
                word, started, dynamic, plain = [], False, False, True
            if char == "\n" or char in ";&|<>()":
                operator = char
                if i + 1 < len(command) and char + command[i + 1] in ("&&", "||", ">>", "<<", ">&", "<&", "&>"):
                    operator += command[i + 1]
                    i += 1
                tokens.append((operator, False, True, False))
        else:
            started = True
            dynamic |= char in ("$", chr(96))
            word.append(char)
        i += 1
    if quote:
        raise ValueError("unfinished quote")
    if started:
        tokens.append(("".join(word), dynamic, False, False))
    return tokens


def _memory_writes(command: str, *, cmd_shell: bool = False) -> list:
    """Accept literal curl requests; opaque memory calls must stay pending."""
    segments, segment = [], []
    for token in _shell_words(command) + [(";", False, True, False)]:
        if token[2] and token[0] in (";", "&&", "||", "|", "&", "\n"):
            if segment:
                segments.append(segment)
                segment = []
        else:
            segment.append(token)
    writes = []
    for segment in segments:
        values = [token[0] for token in segment]
        executable = values[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        shell_index = 0
        while shell_index < len(values):
            shell = values[shell_index].replace("\\", "/").rsplit("/", 1)[-1].lower()
            shell = shell[:-4] if shell.endswith(".exe") else shell
            if shell not in ("env", "busybox", "command", "exec", "sudo"):
                break
            shell_index += 1
            option_args = {"env": ("-u", "--unset", "-C", "--chdir"),
                           "exec": ("-a",),
                           "sudo": ("-u", "--user", "-g", "--group", "-h", "--host",
                                    "-p", "--prompt", "-C", "--close-from", "-D", "--chdir",
                                    "-R", "--chroot", "-r", "--role", "-t", "--type",
                                    "-T", "--command-timeout")}.get(shell, ())
            while shell_index < len(values):
                value = values[shell_index]
                if value == "--":
                    shell_index += 1
                    break
                if not value.startswith("-") and not re.match(r"[A-Za-z_]\w*=", value):
                    break
                shell_index += 2 if value in option_args else 1
            while shell_index < len(values) and re.match(r"[A-Za-z_]\w*=", values[shell_index]):
                shell_index += 1
        wrapped = False
        if shell in ("bash", "sh", "dash", "zsh", "ash", "cmd", "powershell", "pwsh"):
            i = shell_index + 1
            while i < len(values) - 1:
                value = values[i]
                if value.lower() in ("-c", "/c", "-command") or (
                        shell not in ("cmd", "powershell", "pwsh") and re.fullmatch(r"-[a-z]*c[a-z]*", value)):
                    # A quoted script is literal to the outer shell, not the inner one.
                    payload = " ".join(values[i + 1:]) if shell in ("cmd", "powershell", "pwsh") else values[i + 1]
                    if _memory_writes(payload, cmd_shell=shell == "cmd"):
                        raise ValueError("wrapped memory request")
                    wrapped = not any(token[1] or token[2] for token in segment)
                    break
                if value == "--" or not value.startswith(("-", "+", "/")):
                    break
                i += 2 if value in ("--rcfile", "--init-file", "-o", "+o", "-O", "+O") or value.lower() in (
                    "-executionpolicy", "-inputformat", "-outputformat", "-workingdirectory",
                    "-configurationname", "-version", "-windowstyle") else 1
        if wrapped:
            continue
        probe = unquote(" ".join(values)).translate(str.maketrans("", "", "'\"\\"))
        memory_reference = "/v1" in probe and "memories" in re.sub(r"[\s+]", "", probe)
        http_command = re.search(r"\b(?:curl|wget)(?:\.exe)?\b", probe, re.I)
        dynamic = any(token[1] and not re.fullmatch(
            r"(?:--header=|-[sfS]*H)?(?i:Authorization):\s*Bearer \$(?:RSRS_RPC_TOKEN|\{RSRS_RPC_TOKEN\})",
            token[0]) for token in segment)
        dynamic |= cmd_shell and any(re.search(r"%[^%]+%|![^!]+!", value) for value in values)
        if memory_reference and shell == "sed":
            scripts, has_script = [], False
            i = shell_index + 1
            while i < len(values):
                value = values[i]
                if value == "--":
                    if not has_script and i + 1 < len(values):
                        scripts.append(values[i + 1])
                    break
                option = re.match(r"-(?:[^-efi]*([efi])|-(expression|file|in-place)(?:=|$))(.*)", value)
                if option:
                    flag = option[1] or option[2]
                    if flag in ("i", "in-place"):
                        raise ValueError("mutating inspector command")
                    argument = option[3]
                    if not argument:
                        i += 1
                        if i == len(values):
                            raise ValueError("missing sed script argument")
                        argument = values[i]
                    if flag in ("e", "expression"):
                        scripts.append(argument)
                    has_script = True
                elif not value.startswith("-") and not has_script:
                    scripts.append(value)
                    has_script = True
                i += 1
            if any(re.search(r"(?:\b|\d)e(?:\s|;|$)|(?:^|\d)e", script) for script in scripts):
                raise ValueError("mutating inspector command")
        if memory_reference and (
                (shell == "awk" and re.search(r"\bsystem\s*\(", probe))
                or (shell == "git" and re.search(r"\balias\.[^=\s]+=!", probe))
                or (shell == "find" and any(value in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for value in values))):
            raise ValueError("mutating inspector command")
        if shell in ("grep", "rg", "cat", "git", "head", "tail", "less", "ls", "find", "jq", "sed", "awk", "diff", "wc", "file") and not (
                re.search(r"\$\(|`", probe) or any(token[2] for token in segment)
                or (shell in ("git", "find", "jq", "sed", "awk") and (
                    http_command or re.search(r"\b(?:system|exec|eval|python[\d.]*|node|sh|bash|cmd|powershell|pwsh)\b", probe)))):
            continue
        # Only flags without arguments can precede an indirect input; -dOK is a body.
        indirect = any(re.match(
            r"--config(?:=|$)|-[012346aBfgGijIJklLMnNOpqRsSvVZ#:]*K"
            if shell == "curl" else
            r"--(?:config|input-file|post-file|body-file)(?:=|$)|-[a-zA-Z]*i",
            value) for value in values) if shell in ("curl", "wget") else False
        write_shaped, dynamic_url, option_argument = False, False, False
        for i in range(shell_index + 1, len(values)):
            value = values[i]
            if option_argument:
                option_argument = False
                continue
            expanded = segment[i][1] or (cmd_shell and re.search(r"%[^%]+%|![^!]+!", value))
            dynamic_url |= bool(expanded and (not value.startswith("-") or value.startswith("--url=")))
            request = re.match(r"(?:--(?:request|method)=|-[012346aBfgGijIJklLMnNOpqRsSvVZ#:]*X)(.*)", value)
            method = request[1] if request else "GET"
            if value in ("--request", "--method") or (request and not method):
                method = values[i + 1] if i + 1 < len(values) else ""
            body = re.match(
                r"--(?:data[^=]*|json|form|form-string|upload-file|post-data|body-data)(?:=|$)"
                r"|-[012346aBfgGijIJklLMnNOpqRsSvVZ#:]*[dFT]", value)
            write_shaped |= method.upper() != "GET" or bool(body)
            option_argument = bool((request and not request[1]) or (body and body.end() == len(value) and "=" not in value)
                                   or value in ("--request", "--method", "-H", "--header", "-o", "--output"))
        if http_command and (indirect or (dynamic_url and write_shaped) or (dynamic and (
                memory_reference or "15169" in probe or "RSRS_" in probe))):
            raise ValueError("opaque HTTP request")
        if not any("/v1/memories" in posixpath.normpath(unquote(value)) for value in values):
            if memory_reference and (http_command or re.fullmatch(
                    r"python[\d.]*|node|nodejs|http|httpie|nc|ncat|socat|ruby|perl|php|deno|bun|bash|sh|dash|zsh|ash|cmd|powershell|pwsh", shell)):
                raise ValueError("opaque memory request")
            continue
        if (executable not in ("curl", "curl.exe") or dynamic or any(token[2] for token in segment)
                or shell_index + 1 >= len(values) or values[shell_index + 1] not in ("-q", "--disable")):
            raise ValueError("opaque memory request")
        method, body, urls, headers = None, None, [], {}
        i = shell_index + 1
        while i < len(values):
            argument = values[i]
            if argument == "--":
                urls.extend(values[i + 1:])
                break
            if not argument.startswith("-"):
                urls.append(argument)
                i += 1
                continue
            if argument.startswith("--"):
                option, separator, value = argument.partition("=")
                if option in ("--disable", "--silent", "--show-error", "--fail", "--fail-with-body", "--no-progress-meter", "--include") and not separator:
                    i += 1
                    continue
                if option not in ("--request", "--header", "--data", "--data-raw", "--data-binary", "--json", "--url", "--output"):
                    raise ValueError("unsupported curl option")
                if not separator:
                    i += 1
                    value = values[i]
                options = [(option, value)]
            else:
                options, j = [], 1
                while j < len(argument):
                    flag = argument[j]
                    if flag in "qsfSi":
                        j += 1
                        continue
                    if flag not in "XHdo":
                        raise ValueError("unsupported curl flag")
                    value = argument[j + 1:]
                    if not value:
                        i += 1
                        value = values[i]
                    options.append(({"X": "--request", "H": "--header", "d": "--data", "o": "--output"}[flag], value))
                    break
            for option, value in options:
                if option == "--request":
                    if method is not None:
                        raise ValueError("duplicate method")
                    method = value.upper()
                elif option == "--header":
                    key, separator, header = value.partition(":")
                    key = key.strip().lower()
                    if not separator or key in headers:
                        raise ValueError("ambiguous header")
                    headers[key] = header.strip()
                elif option in ("--data", "--data-raw", "--data-binary", "--json"):
                    if body is not None or (value.startswith("@") and option != "--data-raw"):
                        raise ValueError("opaque request body")
                    body = value
                elif option == "--url":
                    urls.append(value)
            i += 1
        if len(urls) != 1:
            raise ValueError("ambiguous request target")
        method = method or ("POST" if body is not None else "GET")
        parsed = urlsplit(urls[0])
        path = unquote(parsed.path).rstrip("/")
        if method in ("GET", "HEAD") or (method == "POST" and path in ("/v1/memories/recall", "/v1/memories/candidates")):
            continue
        if parsed.query or parsed.fragment or parsed.username or parsed.password or path != parsed.path:
            raise ValueError("noncanonical memory write URL")
        payload = json.loads(body) if body is not None else None
        if not isinstance(payload, dict) or contains_secret(payload):
            raise ValueError("invalid memory write body")
        writes.append((method, parsed, headers, payload))
    return writes


def _guard_deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason": reason}}


def _show_guard_entry(runtime: RuntimeClient, identifier: str, space: str, deadline: float) -> dict:
    if not isinstance(identifier, str) or not MEMORY_ID.fullmatch(identifier):
        raise ValueError("invalid memory ID")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("parent verification budget exhausted")
    runtime.timeouts["recall"] = min(SHOW_T, remaining) * 1000
    entry = runtime.request("GET", "/v1/memories/" + identifier + ("?" + urlencode({"space_id": space}) if space else ""))
    if (not isinstance(entry, dict) or entry.get("id") != identifier
            or not isinstance(entry.get("content"), str)
            or (space and entry.get("space_id") != space)):
        raise ValueError("memory entry not verified")
    return entry


def _verify_memory_write(runtime: RuntimeClient, method: str, url, headers: dict, payload: dict, deadline: float):
    runtime.connect()
    authorization = headers.get("authorization", "")
    if authorization in ("Bearer $RSRS_RPC_TOKEN", "Bearer ${RSRS_RPC_TOKEN}"):
        authorization = "Bearer " + (runtime.token or "")
    if (url.scheme + "://" + url.netloc != runtime.url or not runtime.token
            or not hmac.compare_digest(authorization.encode(),
                                       ("Bearer " + runtime.token).encode())):
        raise ValueError("write target or Bearer mismatch")
    scope = payload.get("expected_scope")
    health = runtime.health_info
    if (not isinstance(scope, dict) or not {"account_id", "instance_id", "generation"} <= scope.keys()
            or scope.keys() - {"account_id", "instance_id", "generation", "data_dir", "space_id"}
            or not isinstance(scope.get("account_id"), str)
            or any(not health.get(key) for key in ("account_id", "instance_id"))
            or type(health.get("generation")) is not int
            or type(scope["generation"]) is not int or scope["generation"] < 0
            or any(scope.get(key) != health.get(key) for key in ("account_id", "instance_id", "generation"))
            or health.get("workspace_mode") != "normal" or health.get("store_ready") is not True):
        raise ValueError("unverified write scope")
    space = payload.get("space_id", scope.get("space_id", health.get("active_space_id", "")))
    if not isinstance(space, str):
        raise ValueError("invalid write space")
    if (((space or "space_id" in scope) and scope.get("space_id") != space)
            or (health.get("active_space_id") and health["active_space_id"] != space)
            or ("data_dir" in scope and scope["data_dir"] != health.get("data_dir"))):
        raise ValueError("write space mismatch")
    if any(key in payload for key in ("force", "force_store", "clear_parent", "no_parent")):
        raise ValueError("placement bypass")
    parent = payload.get("parent_id")
    if "parent_id" in payload and not parent:
        raise ValueError("empty parent")
    path = url.path
    if method == "POST" and path in ("/v1/memories", "/v1/memories/merge"):
        if (path.endswith("/merge") or payload.get("importance") != "trivial") and not parent:
            raise ValueError("creation needs a parent")
    elif method in ("PATCH", "DELETE") and path.startswith("/v1/memories/"):
        target = path[len("/v1/memories/"):]
        entry = _show_guard_entry(runtime, target, space, deadline)
        if method == "PATCH" and payload.get("importance") == "important":
            existing_parent = entry.get("parent_id")
            if not existing_parent:
                raise ValueError("promotion needs a parent")
            if existing_parent == target:
                raise ValueError("self parent")
            if parent is None:
                parent = existing_parent
            elif parent != existing_parent:
                _show_guard_entry(runtime, existing_parent, space, deadline)
        if parent == target:
            raise ValueError("self parent")
    else:
        raise ValueError("unsupported memory mutation")
    if parent is not None:
        _show_guard_entry(runtime, parent, space, deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("verification budget exhausted")
    runtime.timeouts["health"] = min(PROBE_T, remaining) * 1000
    current = runtime.health()
    if any(current.get(key) != health.get(key) for key in ("account_id", "instance_id", "generation", "active_space_id", "data_dir", "workspace_mode", "store_ready")):
        raise ValueError("Runtime scope changed")


def on_pre_tool_use(data: dict):
    tool_name = str(data.get("tool_name") or "").lower()
    name = tool_name.rsplit(".", 1)[-1].rsplit("__", 1)[-1]
    operation = name[len("memory_"):] if name.startswith("memory_") else name
    if operation in WRITE_TOOLS and (name.startswith("memory_") or "respire" in tool_name):
        return _guard_deny("Respire blocked this memory write: an arbitrary MCP target cannot be bound to the parent reader. Use a literal Runtime /v1 request with Authorization: Bearer $RSRS_RPC_TOKEN and expected_scope through the guarded Shell; never inline the token. Read /v1/prompt, /v1/agent-config and candidate bodies; keep placement pending when verification is unavailable.")
    if name not in SHELL_TOOLS:
        return ""
    tool_input = data.get("tool_input")
    try:
        if not isinstance(tool_input, dict):
            raise ValueError("invalid shell input")
        commands = [tool_input[key] for key in ("command", "cmd", "script") if key in tool_input]
        if not commands or any(not isinstance(command, str) for command in commands):
            raise ValueError("opaque shell input")
        writes = []
        for command in commands:
            probe = unquote(command).translate(str.maketrans("", "", "'\"\\"))
            if (("/v1" in probe and "memories" in probe)
                    or re.search(r"\b(?:curl|wget|python[\d.]*|node|http|httpie|nc|ncat|socat)(?:\.exe)?\b", probe, re.I)):
                writes.extend(_memory_writes(command))
        if writes:
            deadline = time.monotonic() + 16
            runtime = runtime_client()
            for method, url, headers, payload in writes:
                _verify_memory_write(runtime, method, url, headers, payload, deadline)
        return ""
    except Exception:
        return _guard_deny("Respire blocked this memory write or opaque Shell input. Use one literal Runtime /v1 request with Authorization: Bearer $RSRS_RPC_TOKEN and expected_scope; never inline the token. Important creation, every merge, attachments and promotions require a verified parent. Do not force, clear placement or hide writes in wrappers or substitutions. Read policy and candidate bodies; keep placement pending on auth, scope or verification errors. Confirm completion only from a valid receipt and read-back.")


def main() -> None:
    try:
        event = (sys.argv[1] if len(sys.argv) > 1 else "") \
            or os.environ.get("KIMI_HOOK_EVENT", "") \
            or os.environ.get("DIM_HOOK_EVENT", "")
        try:
            # 事件 JSON 恒为 UTF-8；Windows 非 UTF-8 区域（如 cp1252）下 read() 会按本地码页误解码
            raw = "" if sys.stdin.isatty() else sys.stdin.buffer.read().decode("utf-8", "replace")
        except Exception:
            try:
                raw = "" if sys.stdin.isatty() else sys.stdin.read()
            except Exception:
                raw = ""
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if not event:
            event = str(data.get("hook_event_name") or "")   # 事件名回退：stdin JSON 自带 hook_event_name
    except Exception:
        data, event = {}, ""

    if event == "PreToolUse":
        out = on_pre_tool_use(data)
        if out:
            print(json.dumps(out, ensure_ascii=True))
        sys.exit(0)

    try:
        cfg = load_config()
        if not cfg.get("enabled", True):        # 总开关：关闭=全线静默（管理器档）
            log_event(cfg, event or "unknown", "disabled")
            raise SystemExit(0)
        engine = runtime_client()
        if event == "SessionStart":
            out = ""
            if cfg["session_rules"]:
                try:
                    logged, total, indexed = probe_status(engine)
                    nudges = []
                    if not logged:
                        nudges.append(LOGIN_NUDGE)
                    if total == 0:
                        nudges.append(EMPTY_NUDGE)
                    if total > 0 and indexed == 0:
                        nudges.append(NO_MODEL)
                    if nudges:
                        write_pending_nudge("\n".join(nudges))
                    log_event(cfg, "session", "ok")
                except Exception as error:
                    write_pending_nudge(PROBE_FAIL)
                    log_event(cfg, "session", "probe_fail", type(error).__name__)
        elif event == "UserPromptSubmit":
            out = on_prompt(data, cfg, engine)
        elif event == "Stop":
            out = on_stop(data, cfg, engine)
        else:
            out = ""
    except Exception as e:
        out = ""  # fail-open——但必须留痕，否则「时灵时不灵」无从复盘
        try:
            log_event(DEFAULTS, event or "unknown", "fatal", type(e).__name__)
        except Exception:
            pass

    if out:
        try:
            buf = getattr(sys.stdout, "buffer", None)
            if buf is None:
                sys.stdout.write(out)
                sys.stdout.flush()
            else:
                buf.write(out.encode("utf-8"))
                buf.flush()
        except Exception:
            pass
    sys.exit(0)  # 恒 exit 0：Kimi 上纯文本 stdout 即追加进上下文，hookSpecificOutput JSON 即阻断；无输出即无决策


if __name__ == "__main__":
    main()
