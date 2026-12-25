"""应用服务层：后台任务队列（OCR / 问答），结果通过 poll() 回传主线程。

UI 线程绝不直接调网络接口；所有耗时操作都由这里的 daemon 线程完成。
"""
import json
import os
import socket
import subprocess
import threading
import time
import traceback

import busy_marker
import config
import manual_http
import manual_store
import product_match
import qa_engine
import web_admin
from camera_helper import Camera
from voice_engine import RealtimeVoiceSession
from voice_input import VoiceInput, warmup as warmup_asr

LOG = config.LOG_PATH


def _log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except OSError:
        pass


def _conn_iface():
    """当前默认路由网卡（wlan0=WiFi / usb0=USB RNDIS / eth0=有线）。"""
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0] or "未知"
    except OSError:
        pass
    return "离线"


def _mask_sn(sn):
    if not sn:
        return "未知"
    if len(sn) <= 8:
        return sn[:2] + "***"
    return sn[:4] + "*" * (len(sn) - 8) + sn[-4:]


def device_info():
    """收集设备标识与版本（仅用于诊断/反馈，全部失败时安全降级）。"""
    info = {"host": socket.gethostname(), "ver": "", "ota": "",
            "device_id": "", "sn": "", "sn_mask": "未知", "conn": _conn_iface()}
    try:
        with open("/boot/ver", "r", encoding="utf-8", errors="replace") as f:
            info["ver"] = f.readline().strip()
    except OSError:
        pass
    try:
        out = subprocess.check_output(
            ["python3", "/maixapp/modelbest/boot.py", "status"],
            timeout=5, stderr=subprocess.DEVNULL)
        st = json.loads(out.decode("utf-8", errors="replace"))
        info["ota"] = str(st.get("current", ""))
        did = str(st.get("device_id", ""))
        info["device_id"] = did[:8]
        info["sn"] = str(st.get("sn") or st.get("serial") or did or "")
    except Exception:                          # noqa: BLE001
        pass
    if not info["sn"]:
        for p in ("/sys/class/sunxi_info/serial_number", "/etc/machine-id"):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    info["sn"] = f.readline().strip()
                break
            except OSError:
                pass
    info["sn_mask"] = _mask_sn(info["sn"])
    return info


def diag_header():
    """启动日志头：按群内反馈要素记录时间/版本/SN/连接方式/接口与脱敏 Key 状态。"""
    di = device_info()
    return ("=== 启动 %s | host=%s ver=%s ota=%s id=%s sn=%s conn=%s | "
            "API=%s chat=%s vision=%s key=%s font=%s ===" %
            (time.strftime("%Y-%m-%d %H:%M:%S"), di["host"], di["ver"],
             di["ota"], di["device_id"], di["sn_mask"], di["conn"],
             config.API_BASE, config.CHAT_MODEL, config.VISION_MODEL,
             qa_engine.key_hint(),
             "OK" if os.path.isfile(config.FONT_PATH) else "MISSING"))


class AppService:
    def __init__(self):
        manual_store.ensure_dirs()
        self._busy_owned = busy_marker.claim("manual_assistant")
        self._stop = threading.Event()
        self.camera = Camera()
        self.voice = RealtimeVoiceSession(self.camera)
        self.dictation = VoiceInput(self._on_dictation_result)
        self.font_ok = os.path.isfile(config.FONT_PATH)
        self._q = []
        self._q_lock = threading.Lock()
        self._results = {}
        self._r_lock = threading.Lock()
        self._busy = None                          # 当前任务描述（用于 UI 状态）
        self._http = manual_http.start()
        self._web = web_admin.start()
        self.matcher = product_match.ProductMatcher(self._push)
        _log(diag_header())
        _log("local tool http=%s web_admin=%s busy_owned=%s" %
             ("127.0.0.1:%d" % config.MANUAL_HTTP_PORT if self._http else "OFF",
              "0.0.0.0:%d" % config.WEB_ADMIN_PORT if self._web else "OFF",
              self._busy_owned))
        self._worker_thread = threading.Thread(target=self._worker, daemon=True)
        self._worker_thread.start()
        # 后台预热本地语音识别模型，避免与启动阶段的摄像头/UI 初始化抢资源
        def _warmup_asr():
            time.sleep(2.0)
            warmup_asr()
        threading.Thread(target=_warmup_asr, daemon=True).start()

    def close(self):
        """系统退出 / Func 键 / 异常收尾：释放所有硬件与标记，绝不遗留守护线程。"""
        self._stop.set()
        if getattr(self, "matcher", None):
            self.matcher.close()
        self.stop_voice()
        if getattr(self, "dictation", None):
            self.dictation.close()
        if getattr(self, "_worker_thread", None):
            self._worker_thread.join(timeout=2.0)
        manual_http.stop(getattr(self, "_http", None))
        web_admin.stop(getattr(self, "_web", None))
        self.camera.shutdown()
        busy_marker.release(self._busy_owned)
        _log("service closed")

    # ---------- 主线程 API ----------

    def submit(self, task, desc=""):
        with self._q_lock:
            self._q.append(task)
        self._busy = desc

    def is_busy(self):
        with self._q_lock:
            return bool(self._q)

    def poll(self):
        """取出本轮完成的结果列表（每项是 dict）。"""
        with self._r_lock:
            out = self._results
            self._results = {}
            return list(out.values())

    def status_line(self):
        return "手册 %d 本 · 照片 %d 张 · %s" % (
            len(manual_store.list_manuals()),
            self.camera.photo_count() if self.camera else 0,
            "AI在线" if qa_engine.has_api() else "AI离线")

    # ---------- 实时语音问答（主线程 API） ----------

    def start_voice(self, manual):
        text = manual_store.load_manual(manual) if manual else ""
        _log("voice start: manual=%r chars=%d" % (manual, len(text)))
        return self.voice.start(manual, text)

    def stop_voice(self):
        _log("voice stop")
        self.voice.stop()

    def voice_running(self):
        return self.voice.is_running()

    def poll_voice(self):
        return self.voice.poll_events()

    # ---------- 语音输入（文本框通用，主线程 API） ----------

    def start_dictation(self, target):
        """开始录音并转写为文字；target 用于区分不同输入框。"""
        if not qa_engine.has_api():
            self._push({"type": "dictation", "target": target, "ok": False,
                        "text": "缺少 API Key，无法使用语音输入"})
            return False
        if self.voice_running():
            self.stop_voice()             # 麦克风同一时刻只能被一个子进程占用
        return self.dictation.start(target)

    def stop_dictation(self):
        self.dictation.stop()

    def dictation_running(self):
        return self.dictation.running()

    def dictation_target(self):
        return self.dictation.current_target()

    def _on_dictation_result(self, target, ok, text):
        _log("dictation done target=%s ok=%s text=%r" % (target, ok, text[:80]))
        self._push({"type": "dictation", "target": target, "ok": ok, "text": text})

    def offer_match_frame(self, page, w, h, raw_bgra):
        """主线程投递当前预览帧给异步产品识别器（零 camera.read 额外开销）。"""
        if getattr(self, "matcher", None):
            return self.matcher.offer_frame(page, w, h, raw_bgra)
        return False

    def clear_key(self):
        ok = qa_engine.clear_api_key()
        self._push({"type": "key_clear", "ok": ok,
                    "text": "已清除 API Key，重开后进入离线检索模式" if ok
                    else "未找到已保存的 API Key"})
        return ok

    # ---------- 后台线程 ----------

    def _worker(self):
        while not self._stop.is_set():
            task = None
            with self._q_lock:
                if self._q:
                    task = self._q.pop(0)
            if task is None:
                self._stop.wait(0.05)
                continue
            try:
                kind = task.get("type")
                if kind == "ocr":
                    self._do_ocr(task)
                elif kind == "ask":
                    self._do_ask(task)
                elif kind == "ask_photo":
                    self._do_ask_photo(task)
                elif kind == "diag":
                    self._do_diag(task)
                elif kind == "name_suggest":
                    self._do_name_suggest(task)
            except Exception:                      # noqa: BLE001
                _log("worker error:\n" + traceback.format_exc())
                self._push({"type": task.get("type", "?"), "ok": False,
                            "text": "内部错误，详见日志 " + LOG})
            finally:
                self._busy = None

    def _push(self, res):
        with self._r_lock:
            self._results[len(self._results)] = res

    def _do_diag(self, task):
        """服务自检：模型可见性 + 设备版本，输出便于群内反馈的脱敏摘要。"""
        r = qa_engine.check_api()
        di = device_info()
        _log("diag: ok=%s key=%s base=%s chat=%s vision=%s err=%s" %
             (r["ok"], r["key_hint"], r["base"], r["chat_model"],
              r["vision_model"], r["error"]))
        head = "✓ 自检通过 · 模型可见" if r["ok"] else "✗ 自检失败：" + r["error"]
        lines = [
            head,
            "Key %s · 权限 %s · %s" % (r["key_hint"], qa_engine.key_perm_hint(),
                                     r["chat_model"]),
            "设备 %s · 系统 %s" % (di["host"], di["ota"] or di["ver"] or "未知"),
            "SN %s · 连接 %s · %s" % (di["sn_mask"], di["conn"],
                                     time.strftime("%Y-%m-%d %H:%M:%S")),
            "X-Request-Id: %s" % (qa_engine.LAST_REQUEST_ID or "-"),
        ]
        if not r["ok"]:
            lines.append("建议：" + r["suggestion"])
        lines.append("求助附：版本号 + SN + 连接方式 + 日志 " +
                     os.path.basename(LOG) + " + 已尝试操作")
        self._push({"type": "diag", "ok": r["ok"], "text": "\n".join(lines)})

    def _do_name_suggest(self, task):
        """依据说明书正文用 AI 生成简短书名；失败时回退本地规则名。"""
        manual = task.get("manual", "")
        text = manual_store.load_manual(manual) if manual else ""
        fallback = manual_store.suggest_manual_name(text, manual or None)
        try:
            ai_name = qa_engine.suggest_name(text)
            name = manual_store.unique_name(ai_name)
            if not name:
                raise RuntimeError("AI 名称不合法")
            _log("name_suggest: manual=%r ai=%r -> %r" % (manual, ai_name, name))
            self._push({"type": "name_suggest", "ok": True, "name": name,
                        "manual": manual,
                        "text": "已根据说明书内容生成名称：" + name})
        except Exception as e:                      # noqa: BLE001
            _log("name_suggest fallback: %s" % e)
            self._push({"type": "name_suggest", "ok": False,
                        "name": fallback, "manual": manual,
                        "text": "AI 命名不可用，已使用内容建议：" + fallback})

    def _do_ocr(self, task):
        img, manual = task["img"], task["manual"]
        try:
            _log("ocr start: manual=%r sharpness=%.1f" %
                 (manual, getattr(self.camera, "last_sharpness", 0.0)))
            text = qa_engine.ocr_image(img)
        except Exception as e:                     # noqa: BLE001
            msg = "识别失败：" + str(e)
            _log("ocr fail: " + msg)
            self._push({"type": "ocr", "ok": False, "manual": manual, "text": msg})
            return
        finally:
            self.camera.resume()                   # 云端请求结束，恢复摄像头供后续预览
        if not text.strip():
            self._push({"type": "ocr", "ok": False, "manual": manual,
                        "text": "未识别到文字，请重拍并保证页面清晰、光线充足。"})
            return
        manual_store.append_text(manual, text)
        manual_store.set_current_manual(manual)     # 录完即设为当前说明书，便于接着拍对应产品
        self._push({"type": "ocr", "ok": True, "manual": manual,
                    "text": "已识别 %d 字并保存到「%s」" % (len(text), manual)})

    def _do_ask(self, task):
        try:
            text, ctx = qa_engine.answer(task["q"], task.get("photo"),
                                         manual=task.get("manual"))
        except Exception as e:                     # noqa: BLE001
            msg = "问答失败：" + str(e)
            _log("ask fail: " + msg)
            self._push({"type": "ask", "ok": False, "q": task["q"], "text": msg})
            return
        self._push({"type": "ask", "ok": True, "q": task["q"],
                    "text": text, "manual": task.get("manual", ""),
                    "sources": [c["source"] for c in ctx]})

    def _do_ask_photo(self, task):
        """拍照提问：拍完先释放摄像头，再按对应说明书检索问答。"""
        try:
            path = (self.camera.capture_tmp("ask.jpg", close_after=True)
                    if self.camera else None)
            photo = task.get("photo") or path
            # 依优先级确定对应说明书：照片已绑定 > UI 锁定 > 当前说明书
            manual = (manual_store.photo_manual(photo)
                      or task.get("manual")
                      or manual_store.current_manual())
            _log("ask_photo: photo=%s manual=%r sharpness=%.1f" %
                 (photo, manual, getattr(self.camera, "last_sharpness", 0.0)))
            self._do_ask({"q": task["q"], "photo": photo, "manual": manual})
        finally:
            if self.camera:
                self.camera.resume()
