#!/usr/bin/env python3
"""Feishu (Lark) bot <-> Claude Code Agent, via WebSocket long connection.

把飞书机器人接到本机的 Claude Code agent：消息从飞书长连接进来，交给
claude-agent-sdk 驱动的 Claude Code 处理（可用工具 / skill / 读写文件 /
执行命令），再把结果回复到飞书。无需公网域名。

⚠️ 安全：agent 以 bypassPermissions 运行——任何能在飞书与机器人对话的人，
都能驱动这台机器执行命令、读写文件。请只把应用开放给可信的人。

认证：本程序不直接处理 Claude 的认证，而是复用本机 `claude` CLI 已配置的
认证方式（claude login 订阅 / Anthropic API Key / Vertex AI / Bedrock）。
如需为服务注入额外环境变量（如 Vertex），用 config.json 的 "env" 字段。
"""

import asyncio
import json
import os
import threading
from collections import OrderedDict

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
    GetMessageResourceRequest,
)
from claude_agent_sdk import (
    ClaudeSDKClient,
    ClaudeAgentOptions,
    AssistantMessage,
    TextBlock,
    ResultMessage,
)

# ---------- 配置 ----------
def _load_config():
    cfg = {}
    path = os.path.join(os.path.dirname(__file__), "config.json")
    if os.path.exists(path):
        with open(path) as f:
            cfg = json.load(f)

    # 可选：把 config.json 里的 env 注入进程环境（用于 Vertex/Bedrock 等认证）
    for k, v in (cfg.get("env") or {}).items():
        os.environ.setdefault(k, str(v))

    app_id = os.environ.get("FEISHU_APP_ID") or cfg.get("app_id")
    app_secret = os.environ.get("FEISHU_APP_SECRET") or cfg.get("app_secret")
    if not app_id or not app_secret:
        raise SystemExit("缺少飞书凭证：请设置 FEISHU_APP_ID / FEISHU_APP_SECRET 或填写 config.json")
    return {
        "app_id": app_id,
        "app_secret": app_secret,
        "cwd": cfg.get("cwd") or os.path.expanduser("~"),  # agent 的工作目录
        "default_model": cfg.get("default_model", "opus"),
        "system": cfg.get(
            "system",
            "你是接入飞书的本地助手，可使用工具与 skill 操作这台机器。"
            "直接执行用户指令，完成后用简洁中文汇报结果。",
        ),
    }

CFG = _load_config()

lark_client = (
    lark.Client.builder().app_id(CFG["app_id"]).app_secret(CFG["app_secret"]).build()
)

# 下载的图片/文件存这里，绝对路径会喂给 agent 的 Read 工具
_MEDIA_DIR = os.path.join(os.path.dirname(__file__), "media")
os.makedirs(_MEDIA_DIR, exist_ok=True)

# ---------- 模型 ----------
# 用别名，Claude Code CLI 会映射到本机实际配置/可用的模型
MODELS = ("opus", "sonnet", "haiku")
DEFAULT_MODEL = CFG["default_model"] if CFG["default_model"] in MODELS else "opus"

# ---------- 会话状态 ----------
_sessions = {}               # chat_id -> claude session_id（用于续接上下文）
_chat_models = {}            # chat_id -> 模型别名
_chat_locks = {}             # chat_id -> Lock（同一会话串行，避免 session 错乱）
_locks_guard = threading.Lock()
_seen_msgs = OrderedDict()   # message_id 去重（飞书可能重发）
_seen_lock = threading.Lock()

def _chat_lock(chat_id: str) -> threading.Lock:
    with _locks_guard:
        lock = _chat_locks.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _chat_locks[chat_id] = lock
        return lock

def _already_seen(message_id: str) -> bool:
    with _seen_lock:
        if message_id in _seen_msgs:
            return True
        _seen_msgs[message_id] = True
        while len(_seen_msgs) > 2000:
            _seen_msgs.popitem(last=False)
        return False

# ---------- 调用 Claude Code agent ----------
async def _agent_chat(text: str, session_id, model: str):
    opts = ClaudeAgentOptions(
        resume=session_id,                       # None=新会话
        model=model,
        permission_mode="bypassPermissions",     # 无审批，工具直接执行
        cwd=CFG["cwd"],
        system_prompt={"type": "preset", "preset": "claude_code", "append": CFG["system"]},
    )
    client = ClaudeSDKClient(options=opts)
    await client.connect()
    try:
        await client.query(text)
        texts, new_sid = [], session_id
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, TextBlock):
                        texts.append(b.text)
            elif isinstance(msg, ResultMessage):
                new_sid = msg.session_id
        return "\n".join(t for t in texts if t).strip(), new_sid
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001  SDK 的 anyio/asyncio 兼容性问题，忽略
            pass

def _ask_claude(chat_id: str, text: str) -> str:
    with _chat_lock(chat_id):
        sid = _sessions.get(chat_id)
        model = _chat_models.get(chat_id, DEFAULT_MODEL)
        try:
            reply, new_sid = asyncio.run(_agent_chat(text, sid, model))
        except Exception as e:  # noqa: BLE001
            return f"⚠️ 调用 Claude 出错：{e}"
        if new_sid:
            _sessions[chat_id] = new_sid
        return reply or "（已完成，无文本输出）"

# ---------- 飞书收发 ----------
def _reply(message_id: str, text: str) -> None:
    req = (
        ReplyMessageRequest.builder()
        .message_id(message_id)
        .request_body(
            ReplyMessageRequestBody.builder()
            .content(json.dumps({"text": text}))
            .msg_type("text")
            .build()
        )
        .build()
    )
    res = lark_client.im.v1.message.reply(req)
    if not res.success():
        lark.logger.error(f"回复失败 code={res.code} msg={res.msg}")

def _download_resource(message_id: str, file_key: str, kind: str, suggested: str = "") -> str:
    """下载消息里的图片/文件，存到本地，返回绝对路径。"""
    req = (
        GetMessageResourceRequest.builder()
        .message_id(message_id).file_key(file_key).type(kind).build()
    )
    res = lark_client.im.v1.message_resource.get(req)
    if not res.success():
        raise RuntimeError(f"下载资源失败 code={res.code} msg={res.msg}")
    ext = os.path.splitext(suggested or "")[1] or (".png" if kind == "image" else ".bin")
    safe = "".join(ch for ch in file_key if ch.isalnum() or ch in "-_")[:60]
    path = os.path.join(_MEDIA_DIR, f"{safe}{ext}")
    with open(path, "wb") as f:
        f.write(res.file.read())
    return path

def _clean_mentions(text: str, message) -> str:
    for m in message.mentions or []:
        text = text.replace(m.key, "")
    return text.strip()

def _parse_message(message):
    """把飞书消息解析成 (给 agent 的 prompt, 图片路径列表)。无法处理返回 (None, [])。"""
    mt = message.message_type
    try:
        content = json.loads(message.content)
    except Exception:  # noqa: BLE001
        return None, []

    if mt == "text":
        return _clean_mentions(content.get("text", ""), message), []

    if mt == "image":
        path = _download_resource(message.message_id, content["image_key"], "image")
        return "用户发来一张图片（无文字）。", [path]

    if mt == "post":  # 富文本：可能图文混排
        texts, imgs = [], []
        for line in content.get("content", []):
            for el in line:
                if el.get("tag") == "text":
                    texts.append(el.get("text", ""))
                elif el.get("tag") == "img" and el.get("image_key"):
                    imgs.append(_download_resource(message.message_id, el["image_key"], "image"))
        caption = _clean_mentions(" ".join(t for t in texts if t), message)
        return (caption or "用户发来图文消息。"), imgs

    return None, []

def _handle_model_cmd(chat_id: str, text: str) -> str:
    cur = _chat_models.get(chat_id, DEFAULT_MODEL)
    parts = text.split()
    if len(parts) < 2:
        return f"当前模型：{cur}\n可切换：{'、'.join(MODELS)}\n用法：/model sonnet"
    choice = parts[1].lower()
    if choice not in MODELS:
        return f"未知模型「{choice}」。可选：{'、'.join(MODELS)}"
    _chat_models[chat_id] = choice
    return f"✅ 已切换到 {choice}（下一条消息起生效，上下文保留）"

HELP_TEXT = (
    "🤖 我是接入飞书的 Claude Code Agent，能对话、用工具、操作这台机器，也能看图。\n\n"
    "本机指令：\n"
    "· /help 显示本帮助\n"
    "· /model [opus|sonnet|haiku] 查看/切换模型\n"
    "· /clear 清空当前会话上下文\n\n"
    "Claude Code 命令（直接发即可）：\n"
    "· /init  /review  /security-review  /simplify  /run  /loop 等\n\n"
    "也可以直接发图片，或图文一起发，我会看图后回应。"
)

def _process(msg) -> None:
    """耗时处理（调用 agent + 回复）。在子线程里跑，避免阻塞 ws 事件循环。"""
    try:
        if msg.chat_type == "group" and not msg.mentions:
            return

        # 文本类的本机指令优先处理（图片消息不会命中这些）
        if msg.message_type == "text":
            text = _clean_mentions(json.loads(msg.content).get("text", ""), msg)
            if text in ("/help", "帮助"):
                _reply(msg.message_id, HELP_TEXT)
                return
            if text in ("/clear", "/reset", "清空", "重置"):
                _sessions.pop(msg.chat_id, None)
                _reply(msg.message_id, "🧹 已清空本会话上下文。")
                return
            if text.startswith("/model"):
                _reply(msg.message_id, _handle_model_cmd(msg.chat_id, text))
                return

        prompt, images = _parse_message(msg)
        if prompt is None:
            _reply(msg.message_id, "目前支持文字和图片消息～")
            return
        if images:
            paths = "\n".join(f"- {p}" for p in images)
            prompt = (
                f"{prompt}\n\n[系统提示] 用户随消息发来 {len(images)} 张图片，"
                f"已保存到本地，请用 Read 工具查看后再回应：\n{paths}"
            )
        if not prompt.strip():
            _reply(msg.message_id, "目前支持文字和图片消息～")
            return

        answer = _ask_claude(msg.chat_id, prompt)
        _reply(msg.message_id, answer)
    except Exception:  # noqa: BLE001
        lark.logger.exception("处理消息时异常")
        try:
            _reply(msg.message_id, "⚠️ 处理出错了，请重试或换个说法。")
        except Exception:  # noqa: BLE001
            pass

def on_message(data: P2ImMessageReceiveV1) -> None:
    msg = data.event.message
    if _already_seen(msg.message_id):
        return
    lark.logger.info(f"收到消息 id={msg.message_id} chat_type={msg.chat_type} type={msg.message_type}")
    # 立即返回让 SDK 回 ACK，耗时处理丢到子线程，避免飞书因超时重发
    threading.Thread(target=_process, args=(msg,), daemon=True).start()

def main():
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )
    ws = lark.ws.Client(
        CFG["app_id"], CFG["app_secret"], event_handler=handler, log_level=lark.LogLevel.INFO
    )
    print(f"启动飞书机器人（Agent SDK / 长连接）｜cwd={CFG['cwd']}｜默认模型={DEFAULT_MODEL}")
    ws.start()

if __name__ == "__main__":
    main()
