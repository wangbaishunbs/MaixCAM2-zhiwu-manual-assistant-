"""语音输入（录音 → 本地中文 ASR 转写为文字），供所有文本输入框共用。

设计要点：
- 录音放独立子进程：maix.audio.Recorder(block=True).record(1000) 占 GIL 1 秒，
  绝不在 UI 主线程调用；读管道与识别都在后台线程完成；
- 识别使用设备本地 sherpa-onnx Paraformer-zh-small int8（完全离线、不脑补）：
  模型 /maixapp/apps/manual_assistant/asr_model/{model.int8.onnx,tokens.txt}，
  4.8 秒人声实测约 1.5 秒，识别结果稳定；启动时后台预热，避免首次点击等待；
- 低电平人声先做静音门槛 + 自动增益，避免设备麦克风拾音偏弱导致漏识；
- 离线（无 sherpa_onnx 或模型缺失）时安全降级，发 error 事件而不是崩溃。
"""
import os
import subprocess
import sys
import threading
import time

import config

try:
    from voice_engine import _REC_CHILD_CODE
except Exception:                          # noqa: BLE001
    _REC_CHILD_CODE = ""

ASR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asr_model")
ASR_MODEL = os.path.join(ASR_DIR, "model.int8.onnx")
ASR_TOKENS = os.path.join(ASR_DIR, "tokens.txt")
MAX_RECORD_SEC = 8.0                       # 单次语音输入最长录音时长
SLICE_BYTES = 32000                        # 16kHz S16_LE mono = 1 秒
MIN_RMS = 0.006                            # 低于此值视为没说话
TARGET_RMS = 0.14                          # 自动增益目标电平
MAX_GAIN = 30.0

_MODEL_LOCK = threading.Lock()
_RECOGNIZER = None
_MODEL_ERROR = ""


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[dictation] " + str(msg) + "\n")
    except OSError:
        pass


def _get_recognizer():
    """单例加载本地 Paraformer 模型（首次约 14 秒，仅加载一次）。"""
    global _RECOGNIZER, _MODEL_ERROR
    if _RECOGNIZER is not None:
        return _RECOGNIZER
    with _MODEL_LOCK:
        if _RECOGNIZER is not None:
            return _RECOGNIZER
        if not (os.path.isfile(ASR_MODEL) and os.path.isfile(ASR_TOKENS)):
            _MODEL_ERROR = "本地语音识别模型缺失（asr_model/）"
            raise RuntimeError(_MODEL_ERROR)
        try:
            import sherpa_onnx
        except Exception as e:              # noqa: BLE001
            _MODEL_ERROR = "本地语音组件不可用：" + str(e)[:80]
            raise RuntimeError(_MODEL_ERROR)
        t0 = time.monotonic()
        rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
            paraformer=ASR_MODEL,
            tokens=ASR_TOKENS,
            num_threads=2,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
        )
        _RECOGNIZER = rec
        _MODEL_ERROR = ""
        _log("asr model loaded in %.2fs" % (time.monotonic() - t0))
        return rec


def warmup():
    """后台预热模型，不阻塞 UI 启动。"""
    try:
        _get_recognizer()
    except Exception as e:                  # noqa: BLE001
        _log("warmup fail: " + str(e)[:140])


def _gain_pcm(pcm):
    """静音门槛 + 自动增益：把设备麦克风的低电平人声抬到可识别范围。"""
    import numpy as np
    s = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype="<i2").astype("<f4") / 32768.0
    if len(s) < 3200:
        raise RuntimeError("录音时间太短，请说话后再点停止")
    # 取最强 1 秒窗口判断是否有有效人声
    win = 16000
    best = s if len(s) < win else None
    best_rms = 0.0
    for i in range(0, max(1, len(s) - win + 1), 1600):
        w = s[i:i + win]
        if len(w) < win:
            break
        r = float(np.sqrt(np.mean(w * w)))
        if r > best_rms:
            best_rms, best = r, w
    if best is None:
        best = s
        best_rms = float(np.sqrt(np.mean(s * s)))
    _log("vad win_rms=%.4f" % best_rms)
    if best_rms < MIN_RMS:
        raise RuntimeError("没听到声音，请靠近麦克风再试一次")
    # 拦截持续纯音（否则本地模型会输出无意义音节）
    spec = np.abs(np.fft.rfft(best * np.hanning(len(best))))
    power = spec * spec
    if float(np.max(power)) / (float(np.sum(power)) + 1e-12) > 0.55:
        raise RuntimeError("只检测到持续纯音，没听清说话")
    gain = min(TARGET_RMS / best_rms, MAX_GAIN)
    s = np.clip(s * gain, -0.98, 0.98)
    _log("agc gain=%.2f out_rms=%.4f peak=%.4f"
         % (gain, float(np.sqrt(np.mean(s * s))), float(np.max(np.abs(s)))))
    return s


def transcribe_pcm(pcm, timeout=25.0):
    """把 16kHz S16_LE PCM 转写为文字（本地 Paraformer，无网络幻觉）。"""
    import numpy as np
    rec = _get_recognizer()
    s = _gain_pcm(pcm)
    t0 = time.monotonic()
    stream = rec.create_stream()
    stream.accept_waveform(16000, s.tolist())
    rec.decode_stream(stream)
    text = (stream.result.text or "").strip()
    cost = time.monotonic() - t0
    if not text:
        raise RuntimeError("没听清，请靠近麦克风再试一次")
    _log("ok bytes=%d cost=%.2fs text=%r" % (len(pcm), cost, text[:120]))
    return text


class VoiceInput:
    """一次仅允许一个语音输入任务；结果通过 on_result(target, ok, text) 回传。"""

    def __init__(self, on_result):
        self.on_result = on_result
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._target = ""
        self._recording = False

    def running(self):
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def current_target(self):
        with self._lock:
            return self._target

    def start(self, target):
        if self.running():
            return False
        self._stop.clear()
        self._target = target
        self._recording = True
        self._thread = threading.Thread(target=self._run, args=(target,), daemon=True)
        self._thread.start()
        _log("start target=%s" % target)
        return True

    def stop(self):
        """用户提前结束录音：停止录音子进程，立刻进入转写。"""
        if self._recording:
            self._stop.set()
            _log("stop requested target=%s" % self._target)

    def close(self):
        self._stop.set()
        self._recording = False
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)

    def _run(self, target):
        pcm = bytearray()
        proc = None
        try:
            if not _REC_CHILD_CODE:
                raise RuntimeError("设备语音组件不可用")
            proc = subprocess.Popen([sys.executable, "-c", _REC_CHILD_CODE],
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + MAX_RECORD_SEC
            while time.monotonic() < deadline and not self._stop.is_set():
                # 子进程 1 秒吐一包；read 在后台线程，不阻塞 UI
                raw = proc.stdout.read(SLICE_BYTES)
                if not raw:
                    break
                pcm += raw
                try:
                    import numpy as np
                    a = np.frombuffer(raw[:len(raw) // 2 * 2],
                                      dtype="<i2").astype("<f4") / 32768.0
                    if len(a):
                        _log("rec sec rms=%.4f peak=%.4f"
                             % (float(np.sqrt(np.mean(a * a))),
                                float(np.max(np.abs(a)))))
                except Exception:          # noqa: BLE001
                    pass
            self._recording = False
        except Exception as e:             # noqa: BLE001
            _log("record fail: " + str(e)[:160])
            self._finish(target, False, "录音失败：" + str(e)[:80])
            return
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:          # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:      # noqa: BLE001
                        pass
        if len(pcm) < SLICE_BYTES // 2:
            self._finish(target, False, "录音时间太短，请说话后再点停止")
            return
        try:
            text = transcribe_pcm(bytes(pcm))
            self._finish(target, True, text)
        except Exception as e:             # noqa: BLE001
            _log("transcribe fail: " + str(e)[:160])
            self._finish(target, False, "语音识别失败：" + str(e)[:100])

    def _finish(self, target, ok, text):
        self._recording = False
        try:
            self.on_result(target, ok, text)
        except Exception as e:             # noqa: BLE001
            _log("callback error: " + str(e)[:160])
        finally:
            self._target = ""
