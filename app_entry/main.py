"""MaixPy 应用入口：从松果CAM 菜单图标启动。

日志：/maixapp/tmp/manual_assistant.log
"""
import faulthandler
import os
import signal
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)                # 设备 cwd 可能不是应用目录

# native 段错误（signal 11）Python traceback 捕获不到，这里落盘调用栈便于定位
try:
    _FH = open("/maixapp/tmp/fh_crash.log", "a", encoding="utf-8")
    faulthandler.enable(file=_FH, all_threads=True)
except Exception:                          # noqa: BLE001
    _FH = None

import config  # noqa: E402
from manual_assistant_ui import ManualAssistantUI  # noqa: E402

LOG_PATH = config.LOG_PATH

try:
    from maix import app as _maix_app
except ImportError:
    _maix_app = None


def _need_exit():
    """系统/Func 键退出请求（开发手册 04 硬约束，禁止无法退出的 while True）。"""
    if _maix_app is None:
        return False
    try:
        return bool(_maix_app.need_exit())
    except Exception:                      # noqa: BLE001
        return False


def _on_term(signum, _frame):
    """系统 SIGTERM/SIGINT 时走 finally，释放摄像头、语音与 busy 标记。"""
    raise SystemExit(signum)


try:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
except Exception:                          # noqa: BLE001
    pass


def _log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except OSError:
        pass


def run():
    ui = None
    svc = None
    try:
        # 不要杀 launcher：launcher_daemon 由 systemd 管理且负责桌面与菜单 app 生命周期，
        # 杀它会导致桌面失活黑屏，并反手 SIGTERM 本应用。
        ui = ManualAssistantUI(on_exit=lambda: setattr(ui, "keep_running", False))
        # UI 构造时已完成首帧绘制，这里连续 tick 刷出画面，消除花屏
        for _ in range(6):
            ui.tick()
            time.sleep(0.03)

        # 后台服务（含摄像头懒加载、任务线程），UI 已就绪后才启动
        from manual_assistant import AppService
        svc = AppService()
        ui.service = svc
        ui.refresh_home()

        last_preview = 0.0
        preview_warned = False
        while ui.keep_running and not _need_exit():
            # 后台任务结果 → UI（只在主线程碰控件；批量应用后只刷一次界面）
            results = svc.poll()
            if results:
                for res in results:
                    ui.apply_result(res)
                ui.tick()
            # 实时语音问答事件 → 字幕与状态（同样只在主线程更新控件）
            events = svc.poll_voice()
            if events:
                for ev in events:
                    ui.apply_voice_event(ev)
                ui.tick()

            # 拍照/实时问答页低频预览：原始 BGRA 帧直接喂 LVGL（无 JPEG 解码器）
            now = time.time()
            if ui.current_page in ("photo", "ask") and svc.camera is not None \
                    and now - last_preview >= config.PREVIEW_INTERVAL:
                fr = svc.camera.preview_frame()
                if fr:
                    ui.set_preview_frame(fr[0], fr[1], fr[2])
                    if ui.wants_product_match():
                        svc.offer_match_frame(ui.current_page, fr[0], fr[1], fr[2])
                elif not preview_warned and not getattr(svc.camera, "_hold", False):
                    # 只记录一次，避免刷日志；失败原因多半在 camera.err
                    preview_warned = True
                    _log("preview unavailable: cam_ok=%s cam_err=%r" %
                         (svc.camera.ok, svc.camera.err))
                last_preview = now

            ui.tick()
            time.sleep(0.02)
    except Exception:
        from manual_assistant import diag_header
        _log(diag_header())
        _log(traceback.format_exc())
    finally:
        if svc is not None:
            svc.close()                  # 停语音/后台线程/摄像头、释放 busy 标记
        if ui is not None:
            ui.close()


if __name__ == "__main__":
    run()
