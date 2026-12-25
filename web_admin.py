"""PC 端网页管理台后端（stdlib，无第三方依赖）。

提供局域网 HTTP 服务：浏览器打开 http://<设备IP>:18766/ 即可导入、编辑、
重命名、删除说明书，并管理产品照片与说明书的绑定关系、查看脱敏诊断信息。

- 仅监听 TCP，绑定到 config.WEB_ADMIN_PORT（默认 18766，0=关闭）；
- 可选 config.WEB_ADMIN_TOKEN：非空时 API 需带 X-Admin-Token 或 ?token=；
- 所有文件名严格清洗，禁止路径穿越；Key 写入自动 0600 且日志绝不输出明文。
- 可独立运行：python /maixapp/apps/manual_assistant/web_admin.py
  也可由 AppService 随应用启停。
"""
import base64
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import manual_assistant  # noqa: E402
import manual_store  # noqa: E402
import qa_engine  # noqa: E402

HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "assets", "admin.html")
MAX_BODY = 12 * 1024 * 1024
_PHOTO_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]+\.jpg$", re.I)
_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg",
               ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[web] %s\n" % msg)
    except OSError:
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "ManualAdmin/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------- 响应工具 ----------

    def _raw(self, data, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._raw(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                  "application/json; charset=utf-8", code)

    def _err(self, msg, code=400):
        self._json({"ok": False, "error": str(msg)[:220]}, code)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0:
            return {}
        if n > MAX_BODY:
            raise ValueError("内容超过 12MB 上限（请分批导入）")
        raw = self.rfile.read(n)
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}

    def _auth(self, parsed):
        token = config.WEB_ADMIN_TOKEN
        if not token:
            return True
        got = (self.headers.get("X-Admin-Token")
               or urllib.parse.parse_qs(parsed.query).get("token", [""])[0])
        return got == token

    def _save_image_batch(self, imgs, limit=40, default_project=""):
        """批量保存 base64 配图到各自项目文件夹，返回 (路径映射, 已保存相对路径, 跳过项)。"""
        if not isinstance(imgs, list):
            raise ValueError("images 字段格式不正确")
        saved_map, saved_list, skipped = {}, [], []
        for item in imgs[:limit]:
            if not isinstance(item, dict):
                continue
            key = str(item.get("path") or item.get("name") or "")
            raw = str(item.get("data") or "")
            if raw.lstrip().startswith("data:") and "," in raw:
                raw = raw.split(",", 1)[1]
            try:
                blob = base64.b64decode(raw, validate=True)
            except Exception:                  # noqa: BLE001
                skipped.append(key or "<unknown>")
                continue
            proj = item.get("project") or default_project or ""
            fn = manual_store.save_image(
                item.get("name") or item.get("path") or "image.png", blob,
                project=proj)
            if not fn:
                skipped.append(key or "<unknown>")
                continue
            if key:
                saved_map[key] = fn
                if not key.startswith("__inline__"):
                    saved_map.setdefault(
                        os.path.basename(key.replace("\\", "/")), fn)
            saved_list.append(fn)
        return saved_map, saved_list, skipped

    # ---------- GET ----------

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._auth(parsed):
                self._err("访问令牌错误（在页面设置中填写 admin_token）", 401)
                return
            if path in ("/", "/index.html"):
                self._page()
            elif path == "/api/health":
                self._json({"ok": True, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
            elif path == "/api/state":
                self._json(self._state())
            elif path == "/api/manual":
                name = (urllib.parse.parse_qs(parsed.query).get("name") or [""])[0]
                det = manual_store.manual_detail(name)
                if det is None:
                    self._err("说明书不存在", 404)
                else:
                    self._json({"ok": True, "manual": det})
            elif path == "/api/diag":
                r = qa_engine.check_api()
                di = manual_assistant.device_info()
                self._json({"ok": True, "api": r, "device": di,
                            "request_id": qa_engine.LAST_REQUEST_ID})
            elif path.startswith("/photo/"):
                self._photo(path[len("/photo/"):])
            elif path.startswith("/manual_image/"):
                self._manual_image(path[len("/manual_image/"):])
            else:
                self._err("未找到接口", 404)
        except Exception as e:              # noqa: BLE001
            _log("GET %s error: %s" % (self.path, e))
            self._err(e, 500)

    def _page(self):
        try:
            with open(HTML_PATH, "rb") as f:
                self._raw(f.read(), "text/html; charset=utf-8")
        except OSError:
            self._raw(b"<h1>admin.html missing</h1>", "text/html; charset=utf-8", 500)

    def _state(self):
        # 幂等整理：已绑定照片移入 photos/<说明书名>/，根目录散图按引用归入各项目
        org = None
        try:
            moved_photos = manual_store.organize_photos()
            org = manual_store.organize_images()
            if moved_photos or (org and (org[0] or org[1])):
                _log("organize photos moved=%d images=%s" % (moved_photos, org))
        except Exception as e:              # noqa: BLE001
            _log("organize failed: %s" % e)
        di = manual_assistant.device_info()
        manuals = [{"name": n, "chars": c, "mtime": m,
                    "photos": len(manual_store.photos_of(n))}
                   for n, c, m in manual_store.list_manuals()]
        return {
            "ok": True,
            "current": manual_store.current_manual(),
            "manuals": manuals,
            "photos": manual_store.photo_list(),
            "images": manual_store.image_list(),
            "device": di,
            "key": {"status": qa_engine.key_hint(),
                    "perm": qa_engine.key_perm_hint(),
                    "has_api": qa_engine.has_api()},
            "settings": {"port": config.WEB_ADMIN_PORT,
                         "token_required": bool(config.WEB_ADMIN_TOKEN),
                         "app_dir": config.APP_DIR,
                         "manual_dir": config.MANUAL_DIR,
                         "photo_dir": config.PHOTO_DIR},
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _photo(self, name):
        fn = os.path.basename(urllib.parse.unquote(name))
        if not _PHOTO_RE.match(fn) or ".." in fn:
            self._err("非法照片名", 400)
            return
        p = manual_store.photo_path(fn)
        if not p:
            self._err("照片不存在", 404)
            return
        with open(p, "rb") as f:
            self._raw(f.read(), "image/jpeg")

    def _manual_image(self, name):
        rel = urllib.parse.unquote(name)
        p = manual_store.image_path(rel)
        if not p or not os.path.isfile(p):
            self._err("配图不存在或路径不合法", 404)
            return
        ext = os.path.splitext(p)[1].lower()
        with open(p, "rb") as f:
            self._raw(f.read(), _IMAGE_MIME.get(ext, "application/octet-stream"))

    # ---------- POST ----------

    def do_POST(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            if not self._auth(parsed):
                self._err("访问令牌错误（在页面设置中填写 admin_token）", 401)
                return
            body = self._body()
            path = parsed.path
            if path == "/api/manual":
                name = manual_store.import_text(
                    body.get("name", ""), body.get("text", ""),
                    append=bool(body.get("append", False)))
                _log("import manual=%r chars=%d append=%s" %
                     (name, len(str(body.get("text", ""))), bool(body.get("append"))))
                self._json({"ok": True, "name": name,
                            "manual": manual_store.manual_detail(name)})
            elif path == "/api/manual/images":
                # 分批上传配图：返回 {原始路径: 项目/保存后文件名}，供前端分批导入大量图片
                saved_map, saved_list, skipped = self._save_image_batch(
                    body.get("images") or [], limit=40,
                    default_project=body.get("project") or "")
                _log("images batch saved=%d skipped=%d" %
                     (len(saved_list), len(skipped)))
                self._json({"ok": True, "map": saved_map, "saved": saved_list,
                            "skipped": skipped})
            elif path == "/api/manual/images/organize":
                moved, orphan = manual_store.organize_images()
                self._json({"ok": True, "moved": moved, "orphan": orphan})
            elif path == "/api/manual/import":
                saved_map, saved_list, skipped = self._save_image_batch(
                    body.get("images") or [], limit=60,
                    default_project=body.get("name") or "")
                text = manual_store.rewrite_md_images(
                    str(body.get("text", "") or ""), saved_map)
                name = manual_store.import_text(body.get("name", ""), text)
                _log("import bundle=%r images=%d chars=%d skipped=%d" %
                     (name, len(saved_list), len(text), len(skipped)))
                self._json({"ok": True, "name": name, "images": saved_list,
                            "skipped": skipped,
                            "manual": manual_store.manual_detail(name)})
            elif path == "/api/manual/image/delete":
                ok = manual_store.delete_image(body.get("name", ""))
                self._json({"ok": ok, "error": "" if ok else "配图不存在或删除失败"})
            elif path == "/api/manual/rename":
                new = manual_store.rename_manual(body.get("old", ""), body.get("new", ""))
                if not new:
                    self._err("重命名失败：目标已存在或名称不合法")
                else:
                    _log("rename -> %r" % new)
                    self._json({"ok": True, "name": new})
            elif path == "/api/manual/delete":
                name = body.get("name", "")
                ok = manual_store.delete_manual(name)
                self._json({"ok": ok, "error": "" if ok else "删除失败"})
            elif path == "/api/current":
                manual_store.set_current_manual(body.get("name", ""))
                self._json({"ok": True, "current": manual_store.current_manual()})
            elif path == "/api/bind":
                photo = os.path.basename(str(body.get("photo", "")))
                manual = str(body.get("manual", "") or "")
                if manual:
                    ok = manual_store.bind_photo(photo, manual)
                    msg = "已绑定" if ok else "绑定失败：说明书不存在或名称不合法"
                else:
                    ok = manual_store.unbind_photo(photo)
                    msg = "已解绑" if ok else "该照片原本未绑定"
                self._json({"ok": ok, "error": "" if ok else msg})
            elif path == "/api/photo/delete":
                photo = str(body.get("photo") or body.get("name") or "")
                ok = manual_store.delete_photo(photo)
                if ok:
                    _log("delete photo %r" % os.path.basename(photo))
                self._json({"ok": ok,
                            "error": "" if ok else "照片不存在或删除失败"})
            elif path == "/api/photo/import":
                # 导入产品图片（浏览器选择或拖入）：服务端转 JPEG，可顺便绑定到指定说明书
                photo = str(body.get("name") or body.get("photo") or "")
                manual = str(body.get("manual") or "").strip()
                raw = str(body.get("data") or "")
                if raw.lstrip().startswith("data:") and "," in raw:
                    raw = raw.split(",", 1)[1]
                try:
                    blob = base64.b64decode(raw, validate=True)
                except Exception:              # noqa: BLE001
                    blob = b""
                if not blob:
                    self._json({"ok": False, "error": "图片数据为空或 base64 非法"})
                    return
                if len(blob) > manual_store.MAX_PHOTO_BYTES:
                    self._json({"ok": False,
                                "error": "图片超过 8MB 上限（请压缩后再导入）"})
                    return
                safe_manual = manual_store.safe_name(manual) if manual else ""
                if manual and (not safe_manual or not os.path.isfile(
                        manual_store.manual_path(safe_manual))):
                    self._json({"ok": False, "error": "归属说明书不存在"})
                    return
                fn = manual_store.save_photo(blob, manual=safe_manual, name=photo)
                if not fn:
                    self._json({"ok": False,
                                "error": "图片无法识别（支持 jpg/png/webp/bmp/gif）"})
                    return
                _log("import photo %r manual=%r" % (fn, safe_manual))
                self._json({"ok": True, "name": fn,
                            "manual": manual_store.photo_manual(fn)})
            elif path == "/api/key":
                key = str(body.get("key", "")).strip().strip('"').strip("'")
                if not key or len(key) < 8 or "\n" in key or "\r" in key:
                    self._err("Key 格式不合法")
                    return
                with open(config.API_KEY_PATH, "w", encoding="utf-8") as f:
                    f.write(key + "\n")
                if os.name != "nt":
                    os.chmod(config.API_KEY_PATH, 0o600)
                _log("api key updated %s" % qa_engine.key_hint())
                self._json({"ok": True, "key": qa_engine.key_hint(),
                            "perm": qa_engine.key_perm_hint()})
            elif path == "/api/key/clear":
                ok = qa_engine.clear_api_key()
                self._json({"ok": ok, "key": qa_engine.key_hint()})
            else:
                self._err("未找到接口", 404)
        except Exception as e:              # noqa: BLE001
            _log("POST %s error: %s" % (self.path, e))
            self._err(e, 400 if isinstance(e, (ValueError, KeyError)) else 500)


def start(port=None):
    port = config.WEB_ADMIN_PORT if port is None else int(port)
    if port <= 0:
        return None
    try:
        srv = ThreadingHTTPServer(("", port), _Handler)
    except OSError as e:
        _log("start failed port=%d: %s" % (port, e))
        return None
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2},
                         daemon=True, name="web_admin")
    t.start()
    _log("web admin listening 0.0.0.0:%d token=%s" %
         (port, "ON" if config.WEB_ADMIN_TOKEN else "OFF"))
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
    _log("web admin stopped")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else config.WEB_ADMIN_PORT
    print("松果CAM 说明书管理台：http://<设备IP>:%d/" % port)
    h = start(port)
    if h is None:
        sys.exit(1)
    try:
        h[1].join()
    except KeyboardInterrupt:
        stop(h)
