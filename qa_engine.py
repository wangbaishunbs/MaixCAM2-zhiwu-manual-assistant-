"""问答引擎：OCR 识别 + 基于说明书的检索问答（OpenAI 兼容接口，stdlib 实现）。

- 有 api_key.txt：调用视觉模型做 OCR / 带产品照片问答，答案基于检索到的说明书片段。
- 无 api_key.txt：离线模式，OCR 不可用；问答直接返回检索到的说明书原文片段。
"""
import base64
import json
import os
import urllib.error
import urllib.request

import config
import manual_store

SYS_PROMPT = (
    "你是产品说明书助手。只根据用户提供的说明书内容回答问题，"
    "语言简洁、分点清晰；如果说明书中没有相关内容，明确说明"
    "「说明书中未找到相关内容」，不要编造。如果用户同时提供了产品照片，"
    "可以结合照片信息辅助判断产品型号或状态，但功能描述仍以说明书为准。"
)
OCR_PROMPT = "提取这张图片中的全部文字，按原有顺序输出纯文本，不要添加解释。"
NAME_PROMPT = (
    "请为下面这份产品说明书起一个简短、准确的中文名称，用于文件列表显示。"
    "要求：只输出名称本身，不要引号、书名号、解释或多余标点；"
    "优先包含产品型号与品类（如「TMP-610S 数字万用表使用说明书」），不超过 24 个字。"
)

LAST_REQUEST_ID = ""          # 最近一次接口调用的 X-Request-Id（群内反馈定位必需）


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[qa] %s\n" % msg)
    except OSError:
        pass


def _note_request(resp_or_err, tag):
    """记录 X-Request-Id 与状态，绝不输出 Key / 请求体。"""
    global LAST_REQUEST_ID
    rid = ""
    try:
        rid = (resp_or_err.headers.get("X-Request-Id")
               or resp_or_err.headers.get("x-request-id") or "")
    except Exception:                      # noqa: BLE001
        pass
    code = getattr(resp_or_err, "code", getattr(resp_or_err, "status", "?"))
    if rid:
        LAST_REQUEST_ID = rid
    _log("%s http=%s x-request-id=%s" % (tag, code, rid or "-"))


def api_key():
    try:
        with open(config.API_KEY_PATH, "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    if not raw:
        return ""
    # 兼容各种来源的编码：UTF-8 / UTF-8 BOM / UTF-16(LE/BE，Windows 记事本、
    # PowerShell "echo >" 的默认输出都是 UTF-16)。解码失败按 utf-8 忽略错误兜底。
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16", errors="ignore")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="ignore")
    key = text.strip().strip('"').strip("'").strip()
    if key and not key.startswith("\x00"):
        # 个人 Key 属敏感凭据：Linux 上自动收紧为 0600（开发手册安全约定）
        if os.name != "nt":
            try:
                if os.stat(config.API_KEY_PATH).st_mode & 0o077:
                    os.chmod(config.API_KEY_PATH, 0o600)
            except OSError:
                pass
        return key
    return ""


def clear_api_key():
    """诊断页清除已保存的个人 API Key（返回是否确实删除）。"""
    try:
        os.remove(config.API_KEY_PATH)
        _log("api key cleared")
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        _log("api key clear failed: %s" % e)
        return False


def key_perm_hint():
    try:
        mode = os.stat(config.API_KEY_PATH).st_mode & 0o777
        return "%04o" % mode if not (mode & 0o077) else "%04o(建议0600)" % mode
    except OSError:
        return "-"


def has_api():
    return bool(api_key()) and bool(config.API_BASE)


def key_hint():
    """脱敏展示 Key（仅前缀 4 字符与长度，绝不输出完整凭据）。"""
    k = api_key()
    if not k:
        return "未配置"
    prefix = "sk-" if k.startswith("sk-") else "***"
    return "%s***…(%d字符)" % (prefix, len(k))


def friendly_error(e):
    """把网络/接口异常转成简短、可自助排查的中文提示（群内反馈三要素导向）。"""
    import socket
    name = type(e).__name__
    if isinstance(e, urllib.error.HTTPError):
        code = getattr(e, "code", "?")
        if code in (401, 403):
            return "鉴权失败(%s)：请用 MAP 平台个人 API Key，勿用设备绑定凭证" % code
        if code == 404:
            return "模型不可用(404)：请在 /v1/models 核对账号可见模型 ID"
        if code == 429:
            return "请求受限(429)：额度不足或频率过高，请稍后重试"
        return "接口返回 HTTP %s" % code
    if isinstance(e, urllib.error.URLError):
        reason = str(getattr(e, "reason", e)).lower()
        if "ssl" in reason or "eof" in reason:
            return "SSL 连接中断：确认接口为 api.modelbest.cn，勿直连境外网关"
        return "网络不可达：优先手机热点；IPv6 无路由时可临时关闭 IPv6"
    if isinstance(e, (TimeoutError, socket.timeout)) or "timed out" in str(e).lower():
        return "请求超时：检查 WiFi/热点；IPv6 无默认路由也会导致超时"
    return "%s：%s" % (name, str(e)[:100])


def check_api():
    """服务自检：GET /v1/models 验证连通性、Key 与目标模型可见性。"""
    res = {
        "ok": False, "has_key": has_api(), "key_hint": key_hint(),
        "base": config.API_BASE, "chat_model": config.CHAT_MODEL,
        "vision_model": config.VISION_MODEL, "models": [],
        "chat_visible": False, "vision_visible": False,
        "error": "", "suggestion": "",
    }
    if not res["has_key"]:
        res["error"] = "未配置个人 API Key"
        res["suggestion"] = "在 MAP 平台申请 Key，存到应用目录 api_key.txt 后重开应用"
        return res
    req = urllib.request.Request(
        config.API_BASE.rstrip("/") + "/models",
        headers={"Authorization": "Bearer " + api_key()},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _note_request(resp, "models")
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        _note_request(e, "models")
        res["error"] = friendly_error(e)
        res["suggestion"] = "反馈请附系统版本号、报错日志与已尝试操作"
        return res
    except Exception as e:                       # noqa: BLE001
        res["error"] = friendly_error(e)
        res["suggestion"] = "反馈请附系统版本号、报错日志与已尝试操作"
        return res
    ids = [m["id"] for m in (data.get("data") or [])
           if isinstance(m, dict) and m.get("id")]
    res["models"] = ids[:12]
    res["chat_visible"] = config.CHAT_MODEL in ids
    res["vision_visible"] = config.VISION_MODEL in ids
    if not ids:
        res["error"] = "/v1/models 返回空列表"
        res["suggestion"] = "检查 MAP 平台账号绑定与模型白名单"
    elif not (res["chat_visible"] and res["vision_visible"]):
        missing = [m for m, ok in ((config.CHAT_MODEL, res["chat_visible"]),
                                   (config.VISION_MODEL, res["vision_visible"])) if not ok]
        res["error"] = "账号不可见模型：" + "、".join(missing)
        res["suggestion"] = "在 api_config.json 改为 /v1/models 中可见的模型 ID"
    else:
        res["ok"] = True
    return res


def _post(url, payload, key, timeout):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _note_request(resp, "chat")
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as e:
        _note_request(e, "chat")
        raise RuntimeError(friendly_error(e)) from None
    except Exception as e:                       # noqa: BLE001
        raise RuntimeError(friendly_error(e)) from None


def _image_part(path):
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return {"type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + b64}}


def ocr_image(img_path):
    """识别图片中的文字，返回纯文本。"""
    if not has_api():
        raise RuntimeError("未配置 API Key（离线模式不支持扫描识别）")
    content = [{"type": "text", "text": OCR_PROMPT},
               _image_part(img_path)]
    return _post(
        config.API_BASE.rstrip("/") + "/chat/completions",
        {"model": config.VISION_MODEL, "messages": [{"role": "user", "content": content}]},
        api_key(), config.OCR_TIMEOUT)


def suggest_name(text):
    """按说明书正文让视觉/文本模型生成一个简短书名；失败抛异常由调用方降级。"""
    if not has_api():
        raise RuntimeError("未配置 API Key（无法使用 AI 命名）")
    sample = (text or "")[:2500].strip()
    if not sample:
        raise RuntimeError("说明书内容为空，无法生成名称")
    content = [{"type": "text",
                "text": NAME_PROMPT + "\n\n说明书内容：\n" + sample}]
    out = _post(
        config.API_BASE.rstrip("/") + "/chat/completions",
        {"model": config.CHAT_MODEL,
         "messages": [{"role": "user", "content": content}],
         "temperature": 0.1},
        api_key(), min(12, config.HTTP_TIMEOUT))
    return str(out or "").strip().strip("\"'《》「」【】 \t\r\n")


def answer(question, photo_path=None, topk=None, manual=None):
    """基于说明书回答问题。返回 (answer_text, [来源片段])。

    关联规则：传入 manual，或照片已绑定说明书时，优先只检索对应说明书；
    该书无命中时再回退全库，避免答非所问。
    """
    topk = topk or config.RETRIEVE_TOPK
    if manual is None and photo_path:
        manual = manual_store.photo_manual(photo_path)
    ctx = manual_store.retrieve(question, topk, manual=manual)
    fallback = False
    if not ctx and manual:
        ctx = manual_store.retrieve(question, topk)
        fallback = True
    ctx_text = "\n\n".join("[%s]\n%s" % (c["source"], c["text"]) for c in ctx)

    if not has_api():
        if not ctx:
            return ("（离线检索模式）还没有说明书。请先扫描说明书页面，"
                    "或在「说明书」页查看导入方法。", [])
        joined = "\n\n".join("【%s】\n%s" % (c["source"], c["text"]) for c in ctx)
        scope = "「%s」" % manual if (manual and not fallback) else "全部说明书"
        head = "（离线检索模式 · 范围：%s）" % scope
        if fallback:
            head += "「%s」未命中，已扩大检索：" % manual
        return (head + "\n\n" + joined, ctx)

    if not ctx:
        ctx_text = "（说明书中未检索到明显相关内容）"
    elif fallback:
        ctx_text = ("（注：照片绑定的「%s」中未命中，以下为全库检索结果）\n" % manual
                    + ctx_text)
    elif manual:
        ctx_text = ("（依据产品对应的「%s」）\n" % manual + ctx_text)

    content = [{"type": "text",
                "text": "说明书内容：\n" + ctx_text + "\n\n用户问题：" + question}]
    if photo_path and os.path.isfile(photo_path):
        content.append(_image_part(photo_path))
    text = _post(
        config.API_BASE.rstrip("/") + "/chat/completions",
        {"model": config.CHAT_MODEL,
         "messages": [{"role": "system", "content": SYS_PROMPT},
                      {"role": "user", "content": content}]},
        api_key(), config.HTTP_TIMEOUT)
    return (text, ctx)


def status_text():
    return ("AI 在线 · ModelBest " + config.CHAT_MODEL if has_api()
            else "AI 离线检索 · 上传 MAP 个人 Key 启用 OCR/问答")
