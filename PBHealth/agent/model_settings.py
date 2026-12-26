"""Owner-only model form. The paired HTTPS handler authenticates each request first."""
from contextlib import nullcontext
from html import escape
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qsl

import insights
from model_provider import ModelError, ModelProvider, _validate


_PATH = "/settings/model"
_LOCK = threading.Lock()
_TOKENS = {}
_MESSAGES = {
    "configuration_busy": "配置正在变更，请稍后重新打开页面。",
    "authentication": "网关认证失败，请核对密钥。",
    "forbidden": "网关未授权这个模型。",
    "invalid_configuration": "配置无效，请检查模型名称和密钥格式。",
    "invalid_input": "请求字段不符合要求。",
    "timeout": "等待超时，网关可能已接收请求，未自动重发。",
    "network": "无法连接网关，请稍后核对网络。",
    "rate_limit": "网关限流，请稍后再试。",
    "unavailable": "网关暂不可用。",
    "invalid_review": "回复没有通过证据或内容检查。",
    "invalid_response": "网关回复不完整。",
    "tls": "安全连接失败，请管理员核对证书和地址。",
    "unconfirmed": "上次请求结果未确认，未重复发送。",
    "configuration_changed": "配置已变更，请重新试连并启用。",
    "ok": "通过",
}


def _reply(handler, status, content):
    payload = content.encode("utf-8")
    handler.close_connection = True
    handler.send_response(status)
    for name, value in {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": str(len(payload)),
        "Cache-Control": "private, no-store, max-age=0",
        "Pragma": "no-cache",
        "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                   "script-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        "Connection": "close",
    }.items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(payload)


def _stamp(home):
    # A previous form cannot rotate the key on a newly selected destination.
    def stat(name):
        try:
            info = (home / name).lstat()
            return info.st_ino, info.st_ctime_ns, info.st_mtime_ns
        except FileNotFoundError:
            return None
    return home, stat("model-private.json"), stat("model-ca.pem"), stat("web.token")


def _token(stamp):
    with _LOCK:
        while len(_TOKENS) >= 128:
            _TOKENS.pop(next(iter(_TOKENS)))
        token = secrets.token_urlsafe(32)
        _TOKENS[token] = (time.monotonic() + 600, stamp)
        return token


def _consume(token, stamp):
    with _LOCK:
        expiry, original = _TOKENS.pop(token, (0, None))
    if time.monotonic() > expiry:
        return 403
    if original != stamp:
        return 409
    return None


def _page(home, notice=""):
    stamp = _stamp(home)
    config = ModelProvider(home)._read()
    for attempt in range(3):
        try:
            state = insights.status(home)
            break
        except sqlite3.OperationalError:
            if attempt == 2:
                return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                        '<title>模型设置 · 三康 Hub</title><p>正在准备分析数据，暂时无法读取配置状态。</p>'
                        '<a href="/settings/model">重新查看设置</a></html>')
            time.sleep(.05)
    enabled = state["enabled"]
    csrf = _token(stamp)
    status = "已启用" if enabled else "已暂停"
    last = _MESSAGES.get(state.get("last"), "尚无结果" if not state.get("last") else "上次未通过")
    summary = f'<p role="status">{escape(notice)}</p>' if notice else ""

    def form(action, label, fields=""):
        return f'''<form method="post" action="{_PATH}" autocomplete="off">
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="action" value="{action}">{fields}
<button type="submit">{label}</button></form>'''

    if not config or "text" not in config["capabilities"]:
        details = "<p>请管理员先在这台主机上指定服务地址、模型和文字能力。</p>"
    else:
        model = config["model"]
        if config["key"] and config["key"] in model:
            raise ModelError("invalid_configuration")
        target = "本机模型" if config["mode"] == "local" else "指定网关"
        if enabled and state.get("error"):
            status = "配置已变更，等待重新启用"
        credential = "已有密钥" if config["key"] else "未填密钥"
        inputs = f'''<label>模型名称<input type="text" name="model" value="{escape(model)}"
maxlength="128" required autocapitalize="off" spellcheck="false"></label>
<label>替换接口密钥<input type="password" name="key" maxlength="4096"
autocomplete="new-password" autocapitalize="off" spellcheck="false"></label>
<small>{credential}，留空保留原值。保存后暂停模型对话和自动解读，请先试连，再启用。</small>'''
        details = f'<p>{target} · 地址由主机管理员固定</p>' + form("save", "保存并暂停", inputs)
        details += "<hr><p>试连只发一份合成样例，可能计费。网关响应等待时间为 90 秒，请勿重复点击。试连通过后仍需手动启用。</p>"
        details += form("probe", "合成试连")
        details += ("<p>启用后会向指定服务发送当天记录的有无、自述类别、各时段有效日数和相对变化。"
                    "不发送原文、音频或绝对读数。网关可能转发。自动请求每 24 小时最多 4 次，可能计费。</p>")
        details += ("<p>点「发送并提问」或开启「实时对话」后，每轮会把当前文字、近期获准对话、相关历史自述摘要、已确认目标和必要的趋势摘要发给模型。"
                    "只记录的原文不发给模型。发送后的原声保存在三康 Hub，不发给模型。每次主动提问单独调用，可能计费。</p>")
        details += form("enable", "启用每日解读与对话")
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>模型设置 · 三康 Hub</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f6f4;color:#173c39;font:16px/1.65 system-ui,sans-serif}}
main{{max-width:38rem;margin:auto;padding:1.2rem}}section{{background:white;padding:1.25rem;border-radius:1rem}}
h1{{font-size:1.6rem;margin:.75rem 0}}small,p{{display:block;color:#435f5c}}
a{{color:#126654}}input,button{{display:block;padding:.7rem;font:inherit;border-radius:.5rem}}
input{{width:100%;border:1px solid #7c9690;margin:.3rem 0 1rem}}
button{{margin:.8rem 0;background:#125f56;color:white;border:0;cursor:pointer}}
hr{{border:0;border-top:1px solid #d7e1de;margin:1.2rem 0}}
[role=status]{{padding:.7rem;background:#e2eee6;border-radius:.4rem;color:#123b31}}
</style><main><a href="/">返回今天</a><h1>模型设置</h1>{summary}
<section><strong>每日解读与对话 · {status}</strong><p>最近一次自动请求 · {last}</p>
{form("disable", "暂停每日解读与对话") if enabled else ""}
{details}<small>暂停后本地统计继续，在途请求可能已经发送。</small></section></main></html>'''


def _fields(handler):
    headers = handler.headers
    hosts = headers.get_all("Host", [])
    if len(hosts) != 1 or headers.get_all("Origin", []) != ["https://" + hosts[0]]:
        return 403, {}
    if any(h in headers for h in ("Transfer-Encoding", "Content-Encoding", "X-PB-Compression")):
        return 400, {}
    types = headers.get_all("Content-Type", [])
    if len(types) != 1 or not re.fullmatch(
            r"application/x-www-form-urlencoded(?:;[ \t]*charset=utf-8)?", types[0], re.I | re.ASCII):
        return 415, {}
    lengths = headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not re.fullmatch("[0-9]{1,6}", lengths[0]):
        return 400, {}
    size = int(lengths[0])
    if not 0 < size <= 16384:
        return 413, {}
    raw = handler.rfile.read(size)
    if len(raw) != size or re.search(rb"%(?![0-9a-fA-F]{2})", raw):
        return 400, {}
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          max_num_fields=4, errors="strict")
        data = dict(pairs)
    except ValueError:
        return 400, {}
    action = data.get("action")
    fields = {"csrf", "action"} | ({"model", "key"} if action == "save" else set())
    if len(data) != len(pairs) or set(data) != fields or action not in ("save", "enable", "disable", "probe"):
        return 400, {}
    return None, data


def _apply(home, data):
    action = data["action"]
    if action == "disable":
        insights.disable(home)
        return "已暂停。历史统计继续在本地更新。"
    client = ModelProvider(home)
    old = client._read()
    if not old or "text" not in old["capabilities"]:
        raise ModelError("unconfigured")
    if action == "save":
        config = dict(old, model=data["model"].strip(), key=data["key"] or old["key"])
        _validate(config)
        if any(key and key in config["model"] for key in (old["key"], config["key"])):
            raise ModelError("invalid_configuration")
        insights.disable(home)
        client._save(config)
        return "已保存，自动解读已暂停。"
    if action == "probe":
        insights.probe(home)
        return "合成试连通过，已验证回复格式与证据引用。"
    insights.enable(home)
    return "已启用。下一轮后台任务会检查可用记录。"


def handle(handler, home):
    """Called only after paired_handler's owner authentication and origin checks."""
    home = Path(home)
    try:
        if handler.path != _PATH or handler.command not in ("GET", "POST"):
            return _reply(handler, 404, "页面不存在。")
        if handler.command == "GET":
            return _reply(handler, 200, _page(home))
        error, data = _fields(handler)
        if error:
            return _reply(handler, error, '表单格式不正确。<a href="/settings/model">重新打开设置</a>')
        try:
            # A pause must remain available even during a synthetic probe.
            lock = nullcontext() if data["action"] == "disable" else ModelProvider(home).editing()
            with lock:
                error = handler.owner_status() or _consume(data["csrf"], _stamp(home))
                if error:
                    return _reply(handler, error, '页面或权限已失效。<a href="/settings/model">重新打开设置</a>')
                notice = _apply(home, data)
                code = 200
        except ModelError as exc:
            notice = _MESSAGES.get(str(exc), "操作未完成，请核对服务配置。")
            code = 502 if data["action"] == "probe" else 400
            if str(exc) == "configuration_busy":
                code = 409
        return _reply(handler, code, _page(home, notice))
    except Exception:
        return _reply(handler, 503, '设置暂不可用。<a href="/settings/model">返回模型设置</a>')
