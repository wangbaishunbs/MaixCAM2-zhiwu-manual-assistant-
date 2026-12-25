"""板上本地说明书检索 HTTP 工具（仅 127.0.0.1，供 O5 Harness 自定义工具调用）。

遵循开发手册 03「自定义工具」约定：Harness 以 JSON POST 把模型生成的参数发到 URL，
响应正文回填给模型；因此 POST /manual_search 接收
  {"query": "怎么开机", "manual": "可选书名", "topk": 3}
返回 {"query", "manual", "count", "chunks", "text"}，正文控制在 4000 字符内。
纯本地关键词检索，无需 API Key、不联网、不暴露到局域网。
"""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import manual_store


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[manual_http] %s\n" % msg)
    except OSError:
        pass


def search(query, manual=None, topk=None):
    chunks = manual_store.retrieve(query or "", topk=topk, manual=manual or None)
    text = "\n\n".join("【%s】\n%s" % (c["source"], c["text"]) for c in chunks)
    if not text:
        scope = "「%s」" % manual if manual else "全部说明书"
        text = "在%s中未检索到相关内容。" % scope
    return {
        "query": query or "",
        "manual": manual or "",
        "count": len(chunks),
        "chunks": chunks,
        "text": text[:3600],
    }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        # 本地高频工具调用，静默；异常由 start/stop 记录
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send({"ok": True, "manuals": len(manual_store.list_manuals()),
                        "photos": manual_store.photo_count()})
            return
        if parsed.path == "/manual_search":
            qs = urllib.parse.parse_qs(parsed.query)
            res = search((qs.get("q") or qs.get("query") or [""])[0],
                         (qs.get("manual") or [""])[0],
                         topk=int((qs.get("topk") or [0])[0]) or None)
            self._send(res)
            return
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/manual_search":
            self._send({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(min(length, 65536)).decode("utf-8"))
            if not isinstance(payload, dict):
                payload = {}
        except Exception:                  # noqa: BLE001
            payload = {}
        res = search(payload.get("query") or payload.get("q") or "",
                     payload.get("manual") or "",
                     topk=payload.get("topk"))
        self._send(res)


def start(port=None):
    """启动本地检索服务；返回 (server, thread) 或 None（关闭/端口占用）。"""
    port = config.MANUAL_HTTP_PORT if port is None else int(port)
    if port <= 0:
        return None
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    except OSError as e:
        _log("start failed port=%d: %s" % (port, e))
        return None
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2},
                         daemon=True, name="manual_http")
    t.start()
    _log("listening 127.0.0.1:%d" % port)
    return (srv, t)


def stop(handle):
    if not handle:
        return
    srv, t = handle
    try:
        srv.shutdown()
        srv.server_close()
    except Exception as e:                 # noqa: BLE001
        _log("stop failed: %s" % e)
    if t.is_alive():
        t.join(timeout=1.5)
    _log("stopped")
