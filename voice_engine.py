"""MiniCPM-o Harness 形式实时语音问答：摄像头画面 + 语音同时上传，语音与文字同步回答。

链路：WSS /v1/realtime?mode=video&model=minicpm-o5-realtime
鉴权：WebSocket 子协议 ["map.realtime", "map-api-key.<个人 API Key>"]（不是 Bearer 头）。
会话：等 session.queue_done → session.init(payload.system_prompt 注入说明书) → session.created；
      每秒一个 Unit（16kHz float32 PCM + 一帧 JPEG），静音也要发；
      接收 response.output.delta(kind=listen|text|audio)。

流畅度要点（真机实测，2026-12-24）：
- `maix.audio.Player(block=True)` 每次 play() 阻塞约 141ms 且占用 GIL；更致命的是
  `maix.audio.Recorder(block=True).record(1000)` 每秒阻塞 1s 且占 GIL，会把 UI 主线程
  20ms 循环直接拖成 1s/帧（真机 perf_run.log 实测），是「画面+语音同时卡顿」的最终根因。
  两者都必须解除 GIL 占用：Player 用 block=False，Recorder 放独立子进程通过管道回传 PCM
  （arecord 采样率失真不可用，必须用 maix.audio.Recorder）。
- o5 下行流式 audio 实测约 1.33s 音频 / 1.65s 到达（0.8 倍速，天然欠载），无论怎么调
  起播延迟都会周期性断音；因此主路径改为：o5 实时出字幕，listen 句边界用 VoxCPM2
  一次性合成整句后连续播报（实测合成 0.61s），o5 流式音频仅作 TTS 失败时的兜底。
- 音频采集与视频采集解耦：音频进有界队列，视频只留最新一帧；
- 播放期间与播完 0.8s 内上行静音，规避板载扬声器回声自触发。
- 2026-12-24 流水线优化（按分段计时方法论）：
  * 链路打点 t0 取帧/采音 → t1 视觉推理 → t2 LLM 首字/整句 → t3 TTS 首包/整句(RTF)
    → t4 首帧播出/播放结束，统一写 /maixapp/tmp/voice_dbg.log 的 TIMELINE 行；
  * o5 流式 text delta 按标点实时切句，首句成句立即送 TTS，不等 listen 或 1s 静默；
  * TTS 生产者线程（HTTPS 长连接 + SSE 增量边收边产出 24kHz PCM）与播放消费者线程
    彻底解耦，播放线程只从有界 PCM 队列取分片，预取 1~2 句，句间无静默断层；
  * 播报期间降低视觉上传帧率与重复帧去重，避免视觉推理抢占 TTS 所需 CPU；
  * 记录欠载(UNDERRUN)与 RTF，便于区分「开口前慢」与「说着说着断」。
所有事件放线程安全队列，由主循环取出去更新 LVGL 控件。
"""
import base64
import http.client
import json
import os
import queue
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

import config
import qa_engine

try:
    import numpy as np
    from websockets.sync.client import connect
    from maix import audio as maix_audio, camera as maix_camera
    # 设备 Python 默认 capath 缺 DigiCert/GeoTrust 证书链，必须显式加载系统 CA 文件
    _CA_FILE = "/etc/ssl/certs/ca-certificates.crt"
    _SSL_CTX = ssl.create_default_context(
        cafile=_CA_FILE if os.path.isfile(_CA_FILE) else None)
    HAS_REALTIME = True
except Exception:                          # noqa: BLE001
    ssl = np = connect = maix_audio = maix_camera = _SSL_CTX = None
    HAS_REALTIME = False


PLAY_RATE = 24000                  # o5 下行音频固定 24kHz
PLAY_SLICE = 4800                  # 0.1s @24kHz S16_LE mono（4800 字节），分片喂播放器
SILENCE_UP = base64.b64encode(b"\x00" * (16000 * 4)).decode("ascii")
SENT_END = "。！？；!?;\n"          # 流式分句的强终止标点
SENT_SOFT = "，、,:,"              # 长句兜底切分标点

# 录音放独立进程：maix.audio.Recorder(block=True).record(1000) 会占住 GIL 整整 1 秒，
# 在主进程内调用会把 LVGL 主线程与播放线程一起冻结（≈1 FPS）。
# 子进程只输出 16kHz S16_LE 裸 PCM，主进程从管道读，GIL 完全不受影响。
_REC_CHILD_CODE = r'''
import sys
from maix import audio
r = audio.Recorder(sample_rate=16000, format=audio.Format.FMT_S16_LE,
                   channel=1, block=True)
try:
    r.volume(90)
except Exception:
    pass
try:
    while True:
        b = bytes(r.record(1000))
        if len(b) < 32000:
            continue
        sys.stdout.buffer.write(b)
        sys.stdout.buffer.flush()
finally:
    try:
        r.reset()
    except Exception:
        pass
'''

SYS_HEAD = (
    "You are a helpful assistant. 你是松果CAM说明书助手。用户会用中文对着产品语音提问，"
    "同时摄像头实时拍摄该产品画面。请只依据下面这本说明书的内容，用简洁、自然的口语中文回答，"
    "一次不超过3句话；可以结合画面判断用户指的是哪个部件，但功能说明必须以说明书为准。"
    "说明书中没有的内容，直接说「说明书中未找到相关内容」，不要编造。\n\n"
)


def build_prompt(manual_name, manual_text, limit=2400):
    """把当前关联说明书注入 o5 实时会话的 system_prompt。"""
    body = (manual_text or "").strip().replace("\r", "")
    if len(body) > limit:
        body = body[:limit] + "\n…（说明书已截断）"
    if not body:
        return SYS_HEAD + "目前还没有录入说明书，请提示用户先扫描说明书。"
    return SYS_HEAD + "说明书《%s》内容：\n%s" % (manual_name or "未命名", body)


def _f32_b64_to_pcm16_slices(b64):
    """24kHz float32 PCM base64 → 若干 0.1s 的 S16_LE 分片，供播放器流式消费。"""
    raw = base64.b64decode(b64)
    if raw.startswith(b"RIFF") and b"WAVE" in raw[:12]:
        idx = raw.find(b"data")
        if idx >= 0:
            raw = raw[idx + 8:]
    if len(raw) >= 4 and len(raw) % 4 == 0:
        f = np.frombuffer(raw, dtype="<f4")
        if len(f) and float(np.max(np.abs(f))) <= 2.0:
            pcm = np.clip(f * 32767.0, -32768, 32767).astype("<i2").tobytes()
        else:
            pcm = raw
    else:
        pcm = raw
    # 对齐到 2 字节，按 0.1s 切片
    if len(pcm) % 2:
        pcm = pcm[:-1]
    return [pcm[i:i + PLAY_SLICE] for i in range(0, len(pcm), PLAY_SLICE)]


_REF_URI = None
_REF_TRIED = False


def _ref_audio_uri():
    """固定音色参考音频（data URI）。VoxCPM2 无预置音色表，voice 字段会被忽略；
    不传 ref_audio 时每次请求都会即兴生成不同音色，必须复用同一段参考音频锁定声线。"""
    global _REF_URI, _REF_TRIED
    if _REF_TRIED:
        return _REF_URI
    _REF_TRIED = True
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "assets", "voice_ref.wav")
    try:
        with open(path, "rb") as f:
            _REF_URI = "data:audio/wav;base64," + base64.b64encode(f.read()).decode("ascii")
    except OSError:
        _REF_URI = None
    return _REF_URI


def _vdbg_global(msg):
    try:
        with open(config.tmp_path("voice_dbg.log"), "a", encoding="utf-8") as f:
            f.write("%.2f %s\n" % (time.time(), msg))
    except Exception:                          # noqa: BLE001
        pass


# 首次尝试关闭服务端音频生成；若网关拒绝该 init 字段则自动降级后重试。
_SERVER_TTS_DISABLE = [True]


def _raw_evt(ev):
    """原始下行事件脱敏落盘（去掉长 base64 与凭据），用于核对 listen / ACK / 无响应。"""
    if not getattr(config, "REALTIME_RAW_EVENT_LOG", True):
        return
    try:
        def clean(obj, depth=0):
            if depth > 6:
                return "<deep>"
            if isinstance(obj, dict):
                return {k: ("<redacted>" if any(s in str(k).lower()
                                                for s in ("key", "prompt", "token"))
                            else clean(v, depth + 1)) for k, v in obj.items()}
            if isinstance(obj, list):
                return [clean(x, depth + 1) for x in obj[:8]]
            if isinstance(obj, str):
                # base64 音频/视频帧只保留长度，其余字段原样留存
                return obj if len(obj) <= 180 else "<str:%d>" % len(obj)
            return obj

        line = json.dumps(clean(ev), ensure_ascii=False, separators=(",", ":"))
        with open(config.tmp_path("voice_events.log"), "a", encoding="utf-8") as f:
            f.write("%.2f %s\n" % (time.time(), line))
    except Exception:                          # noqa: BLE001
        pass


def _timeline(tag, t0=None, **kv):
    """链路分段计时：t0 取帧/采音 → t1 视觉 → t2 LLM → t3 TTS → t4 播放。"""
    now = time.monotonic()
    parts = ["TIMELINE %s" % tag]
    if t0 is not None:
        parts.append("dt=%.2fs" % (now - t0))
    for k, v in kv.items():
        parts.append("%s=%s" % (k, v))
    _vdbg_global(" ".join(parts))


def split_sentences(text, max_chars=None):
    """流式分句：返回 (可立即播报的完整句列表, 未成句尾部)。

    o5 的 text delta 逐段到达，按强标点立刻成句；超过 max_chars 时按逗号或长度硬切，
    避免等整段 LLM 生成完才送 TTS（首句延迟的主要来源）。
    """
    max_chars = max_chars or getattr(config, "REALTIME_SENTENCE_MAX_CHARS", 24)
    buf = (text or "").strip()
    out = []
    while buf:
        cut = -1
        for i, ch in enumerate(buf):
            if ch in SENT_END:
                cut = i + 1
                break
        if cut < 0 and len(buf) > max_chars:
            soft = -1
            for i in range(min(len(buf), max_chars + 6) - 1, -1, -1):
                if buf[i] in SENT_SOFT:
                    soft = i + 1
                    break
            cut = soft if soft > 0 else max_chars
        if cut < 0:
            break
        piece = buf[:cut].strip()
        if len(piece) >= 2:
            out.append(piece)
        buf = buf[cut:].strip()
    return out, buf


_TTS_CONN = None
_TTS_CONN_KEY = None
_TTS_CACHE = {}                    # 固定话术短句缓存，避免重复合成


def _tts_conn_get(parsed):
    global _TTS_CONN, _TTS_CONN_KEY
    key = (parsed.hostname, parsed.port or 443)
    if _TTS_CONN is None or _TTS_CONN_KEY != key:
        _tts_conn_close()
        if parsed.scheme == "http":
            _TTS_CONN = http.client.HTTPConnection(parsed.hostname,
                                                   parsed.port or 80, timeout=30)
        else:
            _TTS_CONN = http.client.HTTPSConnection(parsed.hostname,
                                                    parsed.port or 443,
                                                    timeout=30,
                                                    context=_SSL_CTX)
        _TTS_CONN_KEY = key
    return _TTS_CONN


def _tts_conn_close():
    global _TTS_CONN, _TTS_CONN_KEY
    if _TTS_CONN is not None:
        try:
            _TTS_CONN.close()
        except Exception:                      # noqa: BLE001
            pass
    _TTS_CONN = None
    _TTS_CONN_KEY = None


def _tts_stream_pcm24(text, ref_uri=None, on_first=None, on_done=None):
    """流式 TTS 生成器：复用 HTTPS 长连接，边收 SSE 增量边产出 0.1s 24kHz PCM 分片。

    与旧版整句合成相比：首个 audio delta 到达即开始产出数据，播放器无需等整句返回；
    同一 host 复用连接省去每句 TLS 建连耗时。
    """
    text = (text or "").strip()[:300]
    if not text:
        return
    key = qa_engine.api_key()
    if not key:
        raise RuntimeError("未配置 API Key")
    parsed = urllib.parse.urlparse(config.API_BASE.rstrip("/"))
    path = (parsed.path.rstrip("/") or "") + "/audio/speech"
    body = {"model": config.TTS_MODEL, "input": text, "voice": "default"}
    if ref_uri:
        body["ref_audio"] = ref_uri
    payload = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + key}
    t_start = time.monotonic()
    first_at = None
    total24 = 0
    chunks = 0
    raw = bytearray()
    tail = bytearray()
    conn = _tts_conn_get(parsed)
    try:
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError("TTS http=%s" % resp.status)
        for line in resp:
            s = line.decode("utf-8", errors="replace").strip()
            if not s.startswith("data:"):
                continue
            d = s[5:].strip()
            if d == "[DONE]":
                break
            try:
                o = json.loads(d)
            except Exception:                  # noqa: BLE001
                continue
            if o.get("type") != "speech.audio.delta":
                continue
            chunk = o.get("audio") or o.get("data") or ""
            if not chunk:
                continue
            try:
                b = base64.b64decode(chunk)
            except Exception:                  # noqa: BLE001
                continue
            if not b:
                continue
            chunks += 1
            if first_at is None:
                first_at = time.monotonic()
                if on_first:
                    on_first(first_at - t_start)
            raw.extend(b)
            # VoxCPM2 返回 48kHz S16_LE -> 每 4 字节取前 2 字节，得 24kHz S16_LE
            use = len(raw) - (len(raw) % 4)
            if use >= 4:
                src = np.frombuffer(bytes(raw[:use]), dtype="<i2")
                pcm24 = src[::2].tobytes()
                del raw[:use]
                tail.extend(pcm24)
                while len(tail) >= PLAY_SLICE:
                    piece = bytes(tail[:PLAY_SLICE])
                    del tail[:PLAY_SLICE]
                    total24 += len(piece)
                    yield piece
        if len(tail) >= 960:                   # 尾片 >=20ms，避免吞字
            piece = bytes(tail)
            tail.clear()
            total24 += len(piece)
            yield piece
        if on_done:
            on_done(total24, time.monotonic() - t_start, chunks)
    except Exception:
        _tts_conn_close()
        raise


def _tts_request(text, ref_uri=None):
    """单次 /v1/audio/speech 请求，返回 48kHz S16_LE 裸 PCM。"""
    key = qa_engine.api_key()
    if not key:
        return b""
    base = config.API_BASE.rstrip("/")
    body = {"model": config.TTS_MODEL, "input": text, "voice": "default"}
    if ref_uri:
        body["ref_audio"] = ref_uri
    req = urllib.request.Request(
        base + "/audio/speech", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key},
        method="POST")
    parts = []
    done_seen = False
    with urllib.request.urlopen(req, timeout=30) as r:
        for line in r:
            s = line.decode("utf-8", errors="replace").strip()
            if s.startswith("data:"):
                d = s[5:].strip()
                if d == "[DONE]":
                    done_seen = True
                    break
                try:
                    o = json.loads(d)
                except Exception:              # noqa: BLE001
                    continue
                typ = o.get("type")
                if typ == "speech.audio.delta":
                    chunk = o.get("audio") or o.get("data") or ""
                    if chunk:
                        try:
                            parts.append(base64.b64decode(chunk))
                        except Exception:      # noqa: BLE001
                            pass
                elif typ == "speech.audio.done":
                    done_seen = True
                    break
    raw = b"".join(parts)
    _vdbg_global("TTS_SSE bytes=%d chunks=%d done=%d" % (len(raw), len(parts), done_seen))
    if not done_seen:
        _vdbg_global("TTS_NO_DONE (stream ended without speech.audio.done)")
    return raw


def _tts_to_pcm24(text):
    """整句云端 TTS → 24kHz S16_LE 裸 PCM，一次合成连续播报，零断续、固定音色。

    实测 VoxCPM2 返回 48kHz S16_LE SSE 增量，一句约 0.6s 完成。
    """
    text = (text or "").strip()[:300]
    if not text:
        return b""
    ref = _ref_audio_uri()
    raw = b""
    if ref:
        try:
            raw = _tts_request(text, ref)
        except Exception as e:                 # noqa: BLE001
            _vdbg_global("TTS_REF_FALLBACK %s" % str(e)[:80])
    if len(raw) < 4:
        raw = _tts_request(text)
    if len(raw) < 4:
        return b""
    # 48kHz S16_LE → 24kHz S16_LE（每隔 1 个采样点取 1 个）
    src = np.frombuffer(raw[:len(raw) - len(raw) % 2], dtype="<i2")
    if len(src) < 2:
        return b""
    pcm24 = src[::2].tobytes()
    if len(pcm24) < 960:                   # <20ms @24kHz，视作空包/半包
        _vdbg_global("TTS_TOO_SHORT bytes=%d" % len(pcm24))
        return b""
    return pcm24


class RealtimeVoiceSession:
    """后台实时会话；回调统一转成事件队列供 UI 主线程消费。"""

    def __init__(self, cam_helper=None):
        self.cam_helper = cam_helper   # 复用 AppService 的摄像头，避免重复占用
        self.events = queue.Queue(maxsize=64)
        self._running = False
        self._speaking = False
        self._listen_seen = False
        self._last_audio_at = 0.0
        self._last_speak_end = 0.0
        self._echo_hold = float(getattr(config, "REALTIME_ECHO_HOLD", 0.8))
        self._audio_up_q = queue.Queue(maxsize=3)   # 上行：每秒 1 个音频 Unit
        self._video_up_q = queue.Queue(maxsize=1)   # 上行：只保留最新一帧 JPEG
        self._play_q = queue.Queue(maxsize=32)      # 兜底：o5 流式 0.1s 音频分片
        self._tts_q = queue.Queue(maxsize=8)        # 生产者：待流式合成的文本句
        self._pcm_q = queue.Queue(maxsize=80)       # 消费者：已合成 0.1s PCM 分片（预取 1~2 句）
        self._tts_failed = 0                        # 连续失败次数，>=2 回退流式音频
        self._turn_text = ""                        # 本轮 o5 流式字幕未成句尾部
        self._last_text_at = 0.0                    # 最近一次 text delta 时间
        self._ws_thread = None
        self._cap_thread = None
        self._video_thread = None
        self._tts_thread = None
        self._player_thread = None
        self._cap_stop = False
        self._ws = None
        self._player = None
        self._full_text = ""
        self._last_status = ""
        self._t0_turn = 0.0                         # 本轮起点（采音/取帧）
        self._first_text_seen = False               # 本轮是否已记录 t2 首字
        self._underrun = 0                          # 播放侧欠载次数（供给断指标）
        self._last_jpg_sig = 0                      # 画面去重：上一帧长度签名
        self._last_jpg_at = 0.0
        self._pending_sent = 0                      # 已入队未播完句数（预取上限）

    # ---------- 主线程 API ----------

    def start(self, manual_name, manual_text):
        if not HAS_REALTIME:
            self._emit("error", "设备端不支持实时语音（缺少 websockets/numpy/maix.audio）")
            return False
        key = qa_engine.api_key()
        if not key:
            self._emit("error", "未配置 API Key，无法使用实时语音问答")
            return False
        if self._running:
            return True
        self._running = True
        self._speaking = False
        self._listen_seen = False
        self._last_audio_at = 0.0
        self._last_speak_end = 0.0
        self._full_text = ""
        self._audio_up_q = queue.Queue(maxsize=3)
        self._video_up_q = queue.Queue(maxsize=1)
        self._play_q = queue.Queue(maxsize=32)
        self._tts_q = queue.Queue(maxsize=8)
        self._pcm_q = queue.Queue(maxsize=80)
        self._tts_failed = 0
        self._turn_text = ""
        self._last_text_at = 0.0
        self._t0_turn = 0.0
        self._first_text_seen = False
        self._underrun = 0
        self._last_jpg_sig = 0
        self._last_jpg_at = 0.0
        self._pending_sent = 0
        self._prompt = build_prompt(manual_name, manual_text)
        self._key = key
        self._ws_thread = threading.Thread(target=self._ws_loop, daemon=True)
        self._ws_thread.start()
        self._status("连接实时语音服务…")
        return True

    def stop(self):
        if not self._running:
            return
        self._running = False
        self._cap_stop = True
        if self._ws is not None:
            try:
                self._ws.send(json.dumps({"type": "session.close"}))
            except Exception:                  # noqa: BLE001
                pass
        for t in (self._cap_thread, self._video_thread,
                  self._tts_thread, self._player_thread, self._ws_thread):
            if t and t.is_alive():
                t.join(timeout=2.5)

    def is_running(self):
        return self._running

    def poll_events(self):
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def _emit(self, kind, text=""):
        try:
            self.events.put_nowait({"type": kind, "text": text})
        except queue.Full:
            pass

    def _vdbg(self, msg):
        _vdbg_global(msg)

    def _status(self, text):
        """状态去重：full_duplex 每秒都会推 listen，避免刷爆 UI 事件队列。"""
        if text != self._last_status:
            self._last_status = text
            self._emit("status", text)

    def _sys_snapshot(self):
        """会话开始记录一次 CPU/内存/温度，便于排除降频、内存吃紧与欠压。"""
        info = []
        try:
            with open("/proc/loadavg", "r", encoding="ascii") as f:
                info.append("load=" + f.read().split()[0])
        except Exception:                      # noqa: BLE001
            pass
        try:
            with open("/proc/meminfo", "r", encoding="ascii") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        info.append("avail=%dMB" % (int(line.split()[1]) // 1024))
                        break
        except Exception:                      # noqa: BLE001
            pass
        try:
            import glob
            for p in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp"))[:2]:
                with open(p, "r", encoding="ascii") as f:
                    info.append("temp=%.1fC" % (int(f.read().strip()) / 1000.0))
        except Exception:                      # noqa: BLE001
            pass
        if info:
            _vdbg_global("SYS_SNAPSHOT " + " ".join(info))

    def _queue_tts(self, sentence):
        """把成句交给流式 TTS 生产者；短固定话术命中缓存时直接入 PCM 队列。"""
        sentence = (sentence or "").strip()
        if not sentence or self._tts_failed >= 2:
            return
        cached = _TTS_CACHE.get(sentence) if len(sentence) <= 24 else None
        if cached:
            self._pending_sent += 1
            _timeline("T3_TTS_CACHE_HIT", self._t0_turn, chars=len(sentence))
            for i in range(0, len(cached), PLAY_SLICE):
                try:
                    self._pcm_q.put_nowait(cached[i:i + PLAY_SLICE])
                except queue.Full:
                    break
            try:
                self._pcm_q.put_nowait(None)
            except queue.Full:
                pass
            return
        try:
            self._tts_q.put_nowait(sentence)
        except queue.Full:
            pass

    def _flush_turn(self, reason):
        """句边界/静默超时：把未成句尾部送 TTS，并按分段计时记录 t2 整句完成。"""
        tail = self._turn_text.strip()
        self._turn_text = ""
        self._last_text_at = 0.0
        if tail:
            _timeline("T2_LLM_DONE_" + reason, self._t0_turn, chars=len(tail))
            self._queue_tts(tail)

    # ---------- 后台线程 ----------

    def _ws_url(self):
        base = config.API_BASE.rstrip("/")
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        return base + "/realtime?mode=video&model=" + config.REALTIME_MODEL

    def _ws_loop(self):
        """偶发 TLS/网络抖动时自动重试 2 次，避免用户手动重开。"""
        for attempt in range(3):
            if not self._running:
                break
            try:
                self._ws_session()
                break
            except Exception as e:                  # noqa: BLE001
                if attempt < 2 and self._running:
                    time.sleep(1.0)
                    continue
                if self._running:
                    prefix = ("证书校验失败（检查设备时间/网络）："
                              if "CERTIFICATE_VERIFY_FAILED" in str(e) else "")
                    msg = prefix + (qa_engine.friendly_error(e)
                                    if "SSL" in str(e) else str(e)[:180])
                    self._emit("error", "实时语音中断：" + msg)
        self._running = False
        self._speaking = False
        self._emit("closed")

    def _ws_session(self):
        try:
            subs = ["map.realtime", "map-api-key." + self._key]
            ws = connect(self._ws_url(), subprotocols=subs, open_timeout=15,
                         close_timeout=5, max_size=16 * 1024 * 1024,
                         compression=None, ssl=_SSL_CTX)
            self._ws = ws
            self._vdbg("connected " + self._ws_url())
            # 1) 等待 GPU Worker 分配
            while self._running:
                ev = json.loads(ws.recv(timeout=60))
                _raw_evt(ev)
                tp = ev.get("type")
                if tp == "session.queue_done":
                    break
                if tp in ("error", "session.closed"):
                    raise RuntimeError("实时会话排队失败：" + str(ev)[:120])
            if not self._running:
                return
            # 2) 会话初始化（注入当前说明书；关闭服务端音频生成，避免白做音频 token）
            init_payload = {"system_prompt": self._prompt}
            if _SERVER_TTS_DISABLE[0] and getattr(config, "REALTIME_DISABLE_SERVER_TTS", True):
                init_payload["config"] = {"ttsEnabled": False}
            ws.send(json.dumps({"type": "session.init", "payload": init_payload},
                               ensure_ascii=False))
            while self._running:
                ev = json.loads(ws.recv(timeout=60))
                _raw_evt(ev)
                tp = ev.get("type")
                if tp == "session.created":
                    self._vdbg("session.created server_tts_off=%s" % ("config" in init_payload))
                    break
                if tp in ("error", "session.closed"):
                    if "config" in init_payload:
                        _SERVER_TTS_DISABLE[0] = False
                        self._vdbg("config.ttsEnabled=false rejected -> retry without config")
                    raise RuntimeError("实时会话创建失败：" + str(ev)[:120])
            if not self._running:
                return
            self._status("聆听中 · 对准产品说话")
            self._cap_stop = False
            self._sys_snapshot()
            for name, target in (("_player_thread", self._player_loop),
                                 ("_tts_thread", self._tts_loop),
                                 ("_cap_thread", self._capture_loop),
                                 ("_video_thread", self._video_loop)):
                t = threading.Thread(target=target, daemon=True)
                setattr(self, name, t)
                t.start()
            # 3) 收发循环：上行与下行都不做耗时计算
            while self._running:
                try:
                    audio_b64, force_listen = self._audio_up_q.get_nowait()
                    try:
                        jpg_b64 = self._video_up_q.get_nowait()
                    except queue.Empty:
                        jpg_b64 = ""
                    unit = {"type": "input.append",
                            "input": {"audio": audio_b64,
                                      "force_listen": force_listen}}
                    if jpg_b64:
                        unit["input"]["video_frames"] = [jpg_b64]
                    ws.send(json.dumps(unit, separators=(",", ":")))
                except queue.Empty:
                    pass
                try:
                    ev = json.loads(ws.recv(timeout=0.05))
                    _raw_evt(ev)
                except TimeoutError:
                    # 服务端不保证每轮都推 listen；text 尾部静默 0.6s 视为说完
                    if (self._turn_text.strip() and self._last_text_at
                            and time.monotonic() - self._last_text_at > 0.6):
                        self._flush_turn("SILENCE")
                    continue
                tp = ev.get("type")
                if tp == "response.output.delta":
                    kind = ev.get("kind")
                    if kind == "text":
                        piece = (ev.get("delta") or {}).get("text") or ev.get("text") or ""
                        if piece:
                            if not self._t0_turn:
                                self._t0_turn = time.monotonic()
                            if not self._first_text_seen:
                                self._first_text_seen = True
                                _timeline("T2_LLM_FIRST", self._t0_turn)
                            self._full_text = (self._full_text + piece)[-800:]
                            self._turn_text = (self._turn_text + piece)[-400:]
                            self._last_text_at = time.monotonic()
                            self._emit("text", piece)
                            # 流式分句：按标点成句立刻送 TTS，不等 listen 或整段生成完
                            done, tail = split_sentences(self._turn_text)
                            self._turn_text = tail
                            for sentence in done:
                                _timeline("T2_LLM_SENT", self._t0_turn,
                                          chars=len(sentence))
                                self._queue_tts(sentence)
                    elif kind == "audio":
                        # 主路径用流式 VoxCPM2，忽略 o5 欠载的流式音频，省 CPU；
                        # TTS 连续失败时回退到该流式分片播放
                        if self._tts_failed >= 2:
                            b64 = (ev.get("delta") or {}).get("audio") or ev.get("audio") or ""
                            if b64:
                                self._last_audio_at = time.monotonic()
                                self._listen_seen = False
                                self._speaking = True
                                for pcm in _f32_b64_to_pcm16_slices(b64):
                                    try:
                                        self._play_q.put_nowait(pcm)
                                    except queue.Full:
                                        break
                    elif kind == "listen":
                        # 官方协议：listen 代表一句话说完，text 已完整；
                        # 流式分句已提前送走大部分句子，这里只兜底剩余尾部
                        self._flush_turn("LISTEN")
                        if self._speaking:
                            self._listen_seen = True
                        else:
                            self._status("聆听中 · 对准产品说话")
                elif tp == "error":
                    self._emit("error", "实时服务错误：" + str(ev)[:140])
                    break
                elif tp == "session.closed":
                    break
        finally:
            self._speaking = False
            self._cap_stop = True
            for q in (self._tts_q, self._pcm_q, self._play_q,
                      self._audio_up_q, self._video_up_q):
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
            self._pending_sent = 0
            for attr in ("_cap_thread", "_video_thread", "_tts_thread", "_player_thread"):
                t = getattr(self, attr, None)
                setattr(self, attr, None)
                if t is not None and t.is_alive():
                    t.join(timeout=1.5)
            if self._ws is not None:
                try:
                    self._ws.close()
                except Exception:                # noqa: BLE001
                    pass
                self._ws = None

    def _put_pcm(self, piece):
        """把 0.1s PCM 分片（或句尾 None）放进播放队列；满时丢弃最旧分片。"""
        if piece is None:                      # 句尾哨兵必须与句子一一配对
            try:
                self._pcm_q.put_nowait(None)
            except queue.Full:
                try:
                    self._pcm_q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._pcm_q.put_nowait(None)
                except queue.Full:
                    pass
            return
        try:
            self._pcm_q.put_nowait(piece)
        except queue.Full:
            try:
                self._pcm_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._pcm_q.put_nowait(piece)
            except queue.Full:
                pass

    def _tts_loop(self):
        """TTS 生产者：HTTPS 长连接流式合成，边收边产出 PCM，预取 1~2 句。"""
        prefetch = max(1, int(getattr(config, "REALTIME_TTS_PREFETCH", 2)))
        pre_bytes = int(getattr(config, "REALTIME_TTS_PREBUFFER", 0.25)
                        * PLAY_RATE * 2)
        while self._running and not self._cap_stop:
            if self._pending_sent >= prefetch:
                time.sleep(0.05)
                continue
            try:
                sentence = self._tts_q.get(timeout=0.05)
            except queue.Empty:
                continue
            if not sentence or self._tts_failed >= 2:
                continue
            if len(sentence) <= 24 and sentence in _TTS_CACHE:
                self._pending_sent += 1
                cached = _TTS_CACHE[sentence]
                for i in range(0, len(cached), PLAY_SLICE):
                    self._put_pcm(cached[i:i + PLAY_SLICE])
                self._put_pcm(None)
                continue
            self._pending_sent += 1
            attempts = []
            ref = _ref_audio_uri()
            if ref:
                attempts.append(ref)
            attempts.append(None)              # 参考音频请求失败时无 ref 重试一次
            ok = False
            for idx, ref_uri in enumerate(attempts):
                if not self._running or self._cap_stop:
                    break
                pcm_parts = []
                pre = bytearray()
                started = False
                first_seen = [False]

                def on_first(wait):
                    first_seen[0] = True
                    _timeline("T3_TTS_FIRST", self._t0_turn,
                              wait=round(wait, 2), chars=len(sentence))

                def on_done(total, elapsed, chunks):
                    dur = total / 2.0 / PLAY_RATE
                    rtf = elapsed / dur if dur > 0 else 0.0
                    _timeline("T3_TTS_DONE", self._t0_turn,
                              dur=round(dur, 2), cost=round(elapsed, 2),
                              rtf=round(rtf, 2), chunks=chunks)

                try:
                    for piece in _tts_stream_pcm24(sentence, ref_uri,
                                                   on_first=on_first,
                                                   on_done=on_done):
                        if not self._running or self._cap_stop:
                            break
                        pcm_parts.append(piece)
                        if not started:
                            pre.extend(piece)
                            if len(pre) >= pre_bytes:
                                started = True
                                for i in range(0, len(pre) - len(pre) % PLAY_SLICE,
                                               PLAY_SLICE):
                                    self._put_pcm(bytes(pre[i:i + PLAY_SLICE]))
                                pre.clear()
                        else:
                            self._put_pcm(piece)
                    if pre:
                        for i in range(0, len(pre) - len(pre) % PLAY_SLICE, PLAY_SLICE):
                            self._put_pcm(bytes(pre[i:i + PLAY_SLICE]))
                        pre.clear()
                    self._put_pcm(None)
                    if pcm_parts and len(sentence) <= 24 and len(_TTS_CACHE) < 16:
                        _TTS_CACHE[sentence] = b"".join(pcm_parts)
                    self._tts_failed = 0
                    ok = True
                    break
                except Exception as e:          # noqa: BLE001
                    if first_seen[0] or idx == len(attempts) - 1:
                        self._tts_failed += 1
                        _timeline("T3_TTS_FAIL", self._t0_turn,
                                  n=self._tts_failed, err=str(e)[:60])
                        if self._tts_failed >= 2:
                            self._emit("error", "语音合成失败，暂用实时音频：" +
                                       str(e)[:60])
                        break
            if not ok:
                self._pending_sent = max(0, self._pending_sent - 1)

    def _player_loop(self):
        """独立播放消费者：只从 PCM 队列喂非阻塞 AO，绝不做网络/视觉工作。"""
        player = None
        try:
            # block=False 是关键：block=True 时 play() 会阻塞 ~141ms 且占住 GIL，
            # 直接把 UI 主线程从 50FPS 拖到 ~10FPS（画面与语音同时卡顿）
            player = maix_audio.Player(sample_rate=PLAY_RATE,
                                       format=maix_audio.Format.FMT_S16_LE,
                                       channel=1, block=False)
            self._player = player
            t_next = 0.0
            while self._running and not self._cap_stop:
                if self._tts_failed >= 2:
                    self._stream_fallback(player)
                    continue
                try:
                    piece = self._pcm_q.get(timeout=0.05)
                except queue.Empty:
                    if self._speaking:
                        self._underrun += 1
                        if self._underrun <= 5 or self._underrun % 10 == 0:
                            _timeline("T4_UNDERRUN", self._t0_turn,
                                      n=self._underrun, qsize=self._pcm_q.qsize())
                    continue
                if piece is None:               # 一句播完，继续消费预取的下一句
                    self._pending_sent = max(0, self._pending_sent - 1)
                    if self._speaking:
                        self._speaking = False
                        self._listen_seen = False
                        self._last_speak_end = time.monotonic()
                        _timeline("T4_PLAY_SENT_END", self._t0_turn,
                                  underrun=self._underrun)
                        self._status("聆听中 · 对准产品说话")
                        if self._pending_sent == 0 and self._tts_q.empty():
                            self._t0_turn = 0.0
                            self._first_text_seen = False
                    t_next = 0.0
                    continue
                if not self._speaking:
                    self._speaking = True
                    self._listen_seen = False
                    _timeline("T4_PLAY_FIRST", self._t0_turn,
                              qsize=self._pcm_q.qsize())
                    self._status("回答中…")
                    t_next = time.monotonic()
                try:
                    player.play(piece)
                except Exception as e:          # noqa: BLE001
                    self._emit("error", "语音播放失败：" + str(e)[:80])
                    break
                t_next += len(piece) / 2.0 / PLAY_RATE
                wait = t_next - time.monotonic()
                if wait > 0:
                    time.sleep(min(wait, 0.05))
                elif wait < -0.05:
                    t_next = time.monotonic()
        except Exception as e:                  # noqa: BLE001
            self._emit("error", "播放器初始化失败：" + str(e)[:100])
        finally:
            self._speaking = False
            self._listen_seen = False
            self._last_speak_end = time.monotonic()
            self._status("聆听中 · 对准产品说话")
            if player is not None:
                try:
                    player.reset()
                except Exception:                # noqa: BLE001
                    pass
            if self._player is player:
                self._player = None

    def _stream_fallback(self, player):
        """TTS 不可用时回退到 o5 流式音频：预缓冲 + 固定节奏喂非阻塞 AO。"""
        self._vdbg("PLAY_O5_STREAM_FALLBACK tts_failed=%d" % self._tts_failed)
        pre_bytes = int(getattr(config, "REALTIME_PLAYER_PREBUFFER", 0.45)
                        * PLAY_RATE * 2)
        delay = float(getattr(config, "REALTIME_PLAYER_DELAY", 0.45))
        buf = bytearray()
        started = False
        start_at = 0.0
        t_next = 0.0
        last_data = time.monotonic()
        while self._running and not self._cap_stop and self._tts_failed >= 2:
            while True:
                try:
                    buf.extend(self._play_q.get_nowait())
                    last_data = time.monotonic()
                except queue.Empty:
                    break
            now = time.monotonic()
            if (len(buf) >= PLAY_SLICE
                    and (len(buf) >= pre_bytes or (now - last_data) > 0.8)):
                if not start_at:
                    start_at = now + delay
                if now < start_at:
                    time.sleep(0.02)
                    continue
                if not started:
                    started = True
                    self._speaking = True
                    self._status("回答中…")
                    t_next = now
                piece = bytes(buf[:PLAY_SLICE])
                del buf[:PLAY_SLICE]
                try:
                    player.play(piece)
                except Exception:                # noqa: BLE001
                    buf.clear()
                    break
                t_next += PLAY_SLICE / 2.0 / PLAY_RATE
                wait = t_next - time.monotonic()
                if wait > 0:
                    time.sleep(min(wait, 0.02))
                continue
            if started and not buf and (self._listen_seen or (now - last_data) > 2.2):
                break
            time.sleep(0.02)
        self._speaking = False
        self._listen_seen = False
        self._last_speak_end = time.monotonic()
        self._status("聆听中 · 对准产品说话")

    def _video_loop(self):
        """按需帧率 + 重复帧去重：播报期间降频，避免视觉推理与 TTS 抢 CPU。"""
        idle = float(getattr(config, "REALTIME_VIDEO_INTERVAL_IDLE", 1.0))
        speak = float(getattr(config, "REALTIME_VIDEO_INTERVAL_SPEAK", 2.0))
        dedup = bool(getattr(config, "REALTIME_VIDEO_DEDUP", True))
        while self._running and not self._cap_stop:
            try:
                jpg = (self.cam_helper.frame_jpeg(
                    quality=config.REALTIME_JPEG_QUALITY,
                    scale=config.REALTIME_JPEG_SCALE) if self.cam_helper else None)
                if jpg:
                    now = time.monotonic()
                    if (self._t0_turn == 0.0 or
                            now - max(self._last_jpg_at, self._t0_turn) > 2.0):
                        _timeline("T0_FRAME", self._t0_turn or None, bytes=len(jpg))
                    same_scene = (dedup and self._last_jpg_sig
                                  and (now - self._last_jpg_at) < 2.5
                                  and abs(len(jpg) - self._last_jpg_sig)
                                  <= max(200, int(self._last_jpg_sig * 0.03)))
                    if not same_scene:
                        self._last_jpg_sig = len(jpg)
                        self._last_jpg_at = now
                        b64 = base64.b64encode(jpg).decode("ascii")
                        try:
                            self._video_up_q.put_nowait(b64)
                        except queue.Full:
                            try:
                                self._video_up_q.get_nowait()
                            except queue.Empty:
                                pass
                            try:
                                self._video_up_q.put_nowait(b64)
                            except queue.Full:
                                pass
            except Exception:                  # noqa: BLE001
                pass
            time.sleep(speak if self._speaking else idle)

    def _capture_loop(self):
        """从录音子进程管道读 16kHz PCM，每秒一个 Unit，绝不阻塞主进程 GIL。"""
        proc = None
        unit_idx = 0
        last_up_at = 0.0
        try:
            while self._running and not self._cap_stop:
                if proc is None or proc.poll() is not None:
                    proc = subprocess.Popen([sys.executable, "-c", _REC_CHILD_CODE],
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL)
                raw = proc.stdout.read(32000)   # 16kHz S16_LE mono = 1 秒
                if not raw:
                    try:
                        proc.terminate()
                    except Exception:            # noqa: BLE001
                        pass
                    proc = None
                    time.sleep(0.2)
                    continue
                now = time.monotonic()
                gap = now - last_up_at if last_up_at else 0.0
                last_up_at = now
                # 外放期间与播完保护窗口内上行静音但【绝不停止发 Unit】，
                # 保证服务端看到连续的 1s 音频时间线；等待首字时同样持续发静音 Unit。
                echo_now = (self._speaking
                            or (now - self._last_speak_end) < self._echo_hold)
                peak = 0.0
                if not echo_now and len(raw) >= 32000:
                    s16 = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(s16 * s16)))
                    peak = float(np.max(np.abs(s16)))
                    if rms > 0.02 and not self._t0_turn:
                        self._t0_turn = time.monotonic()
                        self._first_text_seen = False
                        _timeline("T0_CAPTURE", None, rms=round(rms, 3))
                    audio_b64 = base64.b64encode(
                        s16.astype("<f4").tobytes()).decode("ascii")
                else:
                    rms = 0.0
                    audio_b64 = SILENCE_UP
                # force_listen 语义是 barge-in 打断，不是 VAD 提交标记；
                # 无 AEC 时不实现打断，普通对话路径永远不带该标记。
                force_listen = bool(getattr(config, "REALTIME_FORCE_LISTEN", False))
                state = ("play_mute" if echo_now else
                         ("wait_first" if self._t0_turn and not self._speaking else "live"))
                _timeline("T0_UP", None, uid=unit_idx, gap=round(gap, 2),
                          samples=16000, rms=round(rms, 3), peak=round(peak, 3),
                          fl=int(force_listen), state=state)
                if gap > 1.25:
                    _timeline("UP_GAP", None, uid=unit_idx, gap=round(gap, 2))
                unit_idx += 1
                try:
                    self._audio_up_q.put_nowait((audio_b64, force_listen))
                except queue.Full:
                    try:
                        self._audio_up_q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._audio_up_q.put_nowait((audio_b64, force_listen))
                    except queue.Full:
                        pass
        except Exception as e:                  # noqa: BLE001
            if self._running:
                self._emit("error", "录音失败：" + str(e)[:120])
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:                # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:                # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:            # noqa: BLE001
                        pass
