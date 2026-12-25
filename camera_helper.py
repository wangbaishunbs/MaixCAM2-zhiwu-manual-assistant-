"""摄像头封装：预览帧 / 拍照保存 / 清晰度评估 / 单次上传前释放。

- 预览与实时语音上传复用单实例，所有 read() 由 _lock 串行，避免 AX_POOL 冲突。
- 单次拍照上传云端前调用 close(hold=True) 完全释放摄像头，等请求结束后
  resume() 再重新 init（开发手册 04：未完全关闭就重新 init 易触发 AX_POOL）。
- 所有失败统一返回 None 并写入日志（同类失败 5s 限流，避免刷屏）。
"""
import os
import threading
import time

import config


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[camera] %s\n" % msg)
    except OSError:
        pass


class Camera:
    def __init__(self):
        self.ok = False
        self.err = ""
        self.last_sharpness = 0.0
        self._cam = None
        self._hold = False                 # True=已主动释放，禁止后台重开
        self._closed = False               # 应用退出后置位，禁止再 init
        self._last_fail = {}               # method -> 上次写日志时间
        self._lock = threading.Lock()      # 预览与语音上传线程串行 read()
        try:
            from maix import camera  # noqa: F401
            self._maix = True
        except ImportError:
            self._maix = False
            self.err = "无 maix 摄像头（PC 预览模式）"

    def _fail(self, method, e):
        self.err = "%s: %s" % (type(e).__name__, str(e)[:160])
        now = time.time()
        if now - self._last_fail.get(method, 0) >= 5.0:
            self._last_fail[method] = now
            _log("%s fail: %s" % (method, self.err))
        return None

    def _ensure(self):
        if self._cam is not None:
            return True
        if self._closed or self._hold or not self._maix:
            return False
        try:
            from maix import camera
            self._cam = camera.Camera(config.SCREEN_W, config.SCREEN_H)
            self.ok = True
            self.err = ""
            return True
        except Exception as e:             # noqa: BLE001
            return self._fail("_ensure", e)

    def close(self, hold=False):
        """释放摄像头。hold=True 时暂停自动重开，直到 resume() 调用。"""
        self._hold = bool(hold)
        with self._lock:
            cam, self._cam = self._cam, None
        self.ok = False
        if cam is not None:
            try:
                cam.close()
                _log("close() ok hold=%s" % self._hold)
            except Exception as e:         # noqa: BLE001
                self._fail("close", e)
            time.sleep(0.05)                # 给 VO/AX_POOL 释放留出时间

    def resume(self):
        """结束单次上传的暂停态，允许后续预览/拍摄重新初始化。"""
        if self._closed:
            return
        if self._hold:
            _log("resume()")
        self._hold = False

    def shutdown(self):
        """应用退出：永久释放摄像头，后台线程不可再打开。"""
        self._closed = True
        self.close(hold=False)

    def _sharpness_of(self, img):
        """灰度 Laplacian 方差，用于拦截明显失焦/遮挡的模糊帧（纯本地，零网络）。"""
        try:
            import numpy as np
            from maix import image as maix_image
            if img.format() != maix_image.Format.FMT_BGRA8888:
                img = img.to_format(maix_image.Format.FMT_BGRA8888)
            raw = img.to_bytes()
            arr = np.frombuffer(raw, dtype=np.uint8)
            n = img.width() * img.height() * 4
            if arr.size < n:
                return 0.0
            a = arr[:n].reshape((img.height(), img.width(), 4))[::4, ::4]
            g = (0.114 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.299 * a[:, :, 2])
            c = g[1:-1, 1:-1]
            lap = 4 * c - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
            return float(np.var(lap))
        except Exception:                  # noqa: BLE001
            return 0.0

    def frame_to(self, path, quality=85):
        """读一帧并保存为 JPEG。成功返回 path，失败返回 None。"""
        if not self._ensure():
            return None
        try:
            with self._lock:
                img = self._cam.read()
            if img is None:
                self.err = "read() 返回空帧"
                return None
            self.last_sharpness = self._sharpness_of(img)
            try:
                img.save(path, quality=quality)
            except TypeError:
                img.save(path)
            return path
        except Exception as e:             # noqa: BLE001
            return self._fail("frame_to", e)

    def preview_frame(self, scale=1.0):
        """返回 (w, h, BGRA bytes) 原始帧，供 LVGL image_dsc 直接渲染。

        maix_lvgl 无 JPEG 文件解码器，文件路径 set_src 不显示，
        必须喂原始像素。用原生 640x480 帧：宽度正好铺满 640 屏幕
        容器（binding 的 image set_scale 不可靠，缩小帧会留右侧黑边）。
        注意：to_bytes() 可能返回底层缓冲视图，必须拷贝一份，
        否则图像对象回收后内存被复用，LVGL 渲染出雪花噪点。
        """
        if not self._ensure():
            return None
        try:
            from maix import image as maix_image
            with self._lock:
                img = self._cam.read()
            if img is None:
                self.err = "read() 返回空帧"
                return None
            w, h = img.width(), img.height()
            if scale and scale != 1:
                img = img.resize(int(w * scale), int(h * scale))
            if img.format() != maix_image.Format.FMT_BGRA8888:
                img = img.to_format(maix_image.Format.FMT_BGRA8888)
            self._last_img = img                      # 保活底层缓冲
            raw = img.to_bytes()
            data = bytes(raw)                         # 独立拷贝，彻底避开缓冲复用
            return (img.width(), img.height(), data)
        except Exception as e:             # noqa: BLE001
            return self._fail("preview_frame", e)

    def frame_jpeg(self, quality=60, scale=1.0):
        """取一帧 JPEG bytes（供实时语音问答随音频上传，复用同一摄像头实例）。

        缩小到 320x240 再编码可明显降低实时链路 CPU 与 WSS 上传体积，
        对识别「用户对着哪个产品」足够清晰。
        """
        if not self._ensure():
            return None
        try:
            with self._lock:
                img = self._cam.read()
            if img is None:
                self.err = "read() 返回空帧"
                return None
            if scale and scale != 1:
                img = img.resize(int(img.width() * scale), int(img.height() * scale))
            try:
                return bytes(img.to_jpeg(quality).to_bytes())
            except TypeError:
                return bytes(img.to_jpeg().to_bytes())
        except Exception as e:             # noqa: BLE001
            return self._fail("frame_jpeg", e)

    def capture_photo(self):
        """拍产品照片存入 photos/，返回路径或 None。"""
        os.makedirs(config.PHOTO_DIR, exist_ok=True)
        path = os.path.join(config.PHOTO_DIR,
                            "IMG_" + time.strftime("%Y%m%d_%H%M%S") + ".jpg")
        return self.frame_to(path, quality=92)

    def capture_tmp(self, name="scan.jpg", close_after=False):
        """拍一帧存临时目录（用于 OCR），返回路径或 None。

        close_after=True：拍完立即 close(hold=True)，供随后云端 OCR 请求期间
        完全释放摄像头，请求结束后由 AppService 调 resume() 恢复。
        """
        path = config.tmp_path(name)
        got = self.frame_to(path, quality=92)
        if got and close_after:
            self.close(hold=True)
        return got

    def photo_count(self):
        """统计 photos/ 根目录与各项目子文件夹下的产品照片数。"""
        n = 0
        try:
            for e in os.scandir(config.PHOTO_DIR):
                if e.is_file() and e.name.lower().endswith(".jpg"):
                    n += 1
                elif e.is_dir() and not e.name.startswith("."):
                    for s in os.scandir(e.path):
                        if s.is_file() and s.name.lower().endswith(".jpg"):
                            n += 1
        except OSError:
            pass
        return n
