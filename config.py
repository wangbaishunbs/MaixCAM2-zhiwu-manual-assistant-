"""应用配置：路径、模型接口、检索参数。

凭据不打包：在 MAP 平台 https://platform.modelbest.cn/ 申请个人 API Key，
设备上放 <应用目录>/api_key.txt（单独 scp 上传；不要用扫码绑定的设备凭证）。
切换服务商/模型：设备上放 <应用目录>/api_config.json，例如
  {"base": "https://api.modelbest.cn/v1",
   "chat_model": "MiniCPM-V-4.7-35B-A3B",
   "vision_model": "MiniCPM-V-4.7-35B-A3B"}
模型 ID 以账号 GET /v1/models 实际可见列表为准（受白名单控制）。
官方文档：https://github.com/TheNight-Watch/pineacam-docs
"""
import json
import os

APP_ID = "manual_assistant"
APP_NAME = "知物 - 说明书助手"

SCREEN_W, SCREEN_H = 640, 480
LOG_PATH = "/maixapp/tmp/manual_assistant.log"

# 运行目录（设备上即应用安装目录）
APP_DIR = os.path.dirname(os.path.abspath(__file__))
MANUAL_DIR = os.path.join(APP_DIR, "manuals")     # 说明书文本（.txt）
PHOTO_DIR = os.path.join(APP_DIR, "photos")       # 产品照片（.jpg）
IMAGE_DIR = os.path.join(APP_DIR, "manual_images")  # Markdown 说明书内的配图
TMP_DIR = "/maixapp/tmp"                          # 临时文件（扫描图/预览帧），PC 上回退到系统临时目录
API_KEY_PATH = os.path.join(APP_DIR, "api_key.txt")
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"

# OpenAI 兼容接口（默认面壁智能 ModelBest；可改成任意兼容服务商的 base_url）
API_BASE = "https://api.modelbest.cn/v1"
CHAT_MODEL = "MiniCPM-V-4.7-35B-A3B"     # 文本+图片问答
VISION_MODEL = "MiniCPM-V-4.7-35B-A3B"   # 扫描 OCR
REALTIME_MODEL = "minicpm-o5-realtime"   # 实时语音+画面问答（WSS /v1/realtime）
TTS_MODEL = "VoxCPM2"                    # 文字问答的语音播报
HTTP_TIMEOUT = 60          # 秒，LLM 响应较慢
OCR_TIMEOUT = 90

# 说明书检索
CHUNK_SIZE = 420           # 检索片段大致长度（字符）
RETRIEVE_TOPK = 3

# 摄像头预览刷新间隔（秒）：实测单帧取帧+刷新约 5-30ms，0.1s 可稳定 10FPS
PREVIEW_INTERVAL = 0.1

# 实时语音上传画面的 JPEG 参数（缩小尺寸降低编码与上传开销）
REALTIME_JPEG_QUALITY = 55
REALTIME_JPEG_SCALE = 0.5
# 下行 24kHz 音频预缓冲与起播延迟（秒，吸收服务端 audio delta 间隔抖动）
REALTIME_PLAYER_PREBUFFER = 0.45
REALTIME_PLAYER_DELAY = 0.45

# 语音提问流式流水线（分段计时定位后优化：首句即播 + TTS/播放解耦 + 预取缓冲）
REALTIME_TTS_PREBUFFER = 0.25       # TTS 首包起播前缓冲（秒），太小易欠载、太大延迟高
REALTIME_PLAY_BUFFER = 0.30         # 播放侧目标缓冲（秒），吸收网络与调度抖动
REALTIME_TTS_PREFETCH = 2           # 预取句数（有界队列上限）
REALTIME_SENTENCE_MAX_CHARS = 24    # 流式分句长度上限（超长按逗号切，缩短首句延迟）
REALTIME_VIDEO_INTERVAL_IDLE = 1.0  # 空闲视觉帧间隔（秒）
REALTIME_VIDEO_INTERVAL_SPEAK = 2.0 # 播报期间视觉帧间隔（秒，避免视觉推理与 TTS 抢 CPU）
REALTIME_VIDEO_DEDUP = True         # 相同画面短去重，减少无谓视觉推理
# 实时双工协议状态机（实测排障后收敛）：
# force_listen 语义是 barge-in 打断，不是 VAD 提交标记；无 AEC 时普通对话永不发送。
REALTIME_FORCE_LISTEN = False
# 外部 VoxCPM2 负责播报，关闭服务端音频生成避免白做音频 token；被网关拒绝时自动降级。
REALTIME_DISABLE_SERVER_TTS = True
# 外放期间及播完后的上行静音保护窗口（秒），规避无 AEC 时的自激回声。
REALTIME_ECHO_HOLD = 0.8
# 原始下行事件（脱敏）落盘到 voice_events.log，便于定位 listen / ACK / 10s 无响应。
REALTIME_RAW_EVENT_LOG = True

# OCR 上传前本地清晰度过滤（Laplacian 方差）；0 表示关闭。
# 连续两次低于阈值会放行一次，避免用户被迫反复重拍。
OCR_MIN_SHARPNESS = 40.0

# 拍照确认开关（默认关闭，保持「拍完直接保存」；设为 true 时需点两次拍摄）
CONFIRM_SHOT = False

# 取景产品自动识别 → 自动切换关联说明书
# 真机标定：同一张桌面拍的两款产品，背景纹理会带来 10~56 个虚假 ORB 内点，
# 而真正对准同款产品时内点为 450+、score 0.75+；因此阈值按真实区分度设定，
# 并配合「相对次优候选领先幅度 + 连续多票 + 切换冷却」防止来回误切换。
PRODUCT_AUTO_MATCH = True            # 总开关
PRODUCT_MATCH_INTERVAL = 1.5         # 本地识别间隔（秒，低频不抢预览）
PRODUCT_MATCH_MAX_SIDE = 480         # 识别帧长边上限（降分辨率提速）
PRODUCT_ORB_RATIO = 0.72             # Lowe ratio test 比例
PRODUCT_ORB_MIN_INLIERS = 90         # ORB 几何一致内点强匹配阈值
PRODUCT_ORB_MIN_RATIO = 0.50         # 内点 / 优质匹配数下限（几何一致性占比）
PRODUCT_ORB_MIN_SCORE = 0.15         # 内点 / 特征数下限（相对覆盖率）
PRODUCT_ORB_MARGIN = 2.0             # 相对次优候选内点倍数下限
PRODUCT_ORB_MARGIN_ABS = 30          # 相对次优候选内点绝对领先下限
PRODUCT_VISUAL_MIN_SIM = 0.52        # 颜色直方图最低相似度（中心 70% 区域）
PRODUCT_VISUAL_MIN_MARGIN = 0.10     # 相对次优候选的颜色相似度领先下限
PRODUCT_VISUAL_VOTES = 4             # 颜色/布局连续票数（1.5s/帧 ≈ 6s）
PRODUCT_MATCH_VOTES = 3              # ORB 连续命中票数（1.5s/帧 ≈ 4.5s）
PRODUCT_CLOUD_VOTES = 2              # 云端连续相同结果票数（禁止单票切换）
PRODUCT_CLOUD_VOTE_WINDOW = 25.0     # 云端连续票有效期（独立于本地帧，不被无命中帧清零）
PRODUCT_CLOUD_CONFLICT_INLIERS = 60  # 本地强几何指向另一款时拒绝云端切换
PRODUCT_CLOUD_AGREE_MIN_INLIERS = 8 # 本地弱几何(>=8内点)与云端不一致时，不采纳云端
PRODUCT_MATCH_VOTE_WINDOW = 9.0      # 本地 ORB 连续投票有效时间窗（秒）
PRODUCT_SWITCH_COOLDOWN = 10.0       # 两次自动切换之间的最小间隔（秒）
PRODUCT_MANUAL_LOCK = 10.0           # 用户手动选书后的自动切换保护期（秒）
PRODUCT_NUMPY_THRESHOLD = 0.88       # 无 cv2 降级时的相似度阈值
PRODUCT_CLOUD_CONFIRM = True         # 本地不确定时用视觉模型复核
PRODUCT_CLOUD_INTERVAL = 8.0         # 云端复核最小间隔（秒）
PRODUCT_CLOUD_TIMEOUT = 25           # 云端复核超时（秒）
PRODUCT_CLOUD_TOPK = 4               # 一次送给视觉模型的候选参考照片数

# 本机说明书检索 HTTP 工具端口（供 O5 Harness 自定义工具调用，仅绑 127.0.0.1）
# 设为 0 可关闭本地服务
MANUAL_HTTP_PORT = 18765

# PC 端网页管理台端口（绑定 0.0.0.0，供同网段浏览器访问；0=关闭）
WEB_ADMIN_PORT = 18766
# 可选访问令牌：非空时网页 API 需带 X-Admin-Token 或 ?token=...
WEB_ADMIN_TOKEN = ""

# 设备端覆盖（可选）：应用目录下 api_config.json 可覆盖 base / 模型名 / 可选开关
_cfg_path = os.path.join(APP_DIR, "api_config.json")
if os.path.isfile(_cfg_path):
    try:
        with open(_cfg_path, "rb") as f:
            _raw = f.read()
        if _raw.startswith(b"\xff\xfe") or _raw.startswith(b"\xfe\xff"):
            _txt = _raw.decode("utf-16", errors="ignore")
        else:
            _txt = _raw.decode("utf-8-sig", errors="replace")
        _ov = json.loads(_txt)
        if isinstance(_ov, dict):
            API_BASE = _ov.get("base", API_BASE)
            CHAT_MODEL = _ov.get("chat_model", CHAT_MODEL)
            VISION_MODEL = _ov.get("vision_model", VISION_MODEL)
            REALTIME_MODEL = _ov.get("realtime_model", REALTIME_MODEL)
            TTS_MODEL = _ov.get("tts_model", TTS_MODEL)
            OCR_MIN_SHARPNESS = float(_ov.get("ocr_min_sharpness", OCR_MIN_SHARPNESS))
            CONFIRM_SHOT = bool(_ov.get("confirm_shot", CONFIRM_SHOT))
            MANUAL_HTTP_PORT = int(_ov.get("manual_http_port", MANUAL_HTTP_PORT))
            WEB_ADMIN_PORT = int(_ov.get("web_admin_port", WEB_ADMIN_PORT))
            WEB_ADMIN_TOKEN = str(_ov.get("admin_token", WEB_ADMIN_TOKEN) or "")
            PRODUCT_AUTO_MATCH = bool(_ov.get("product_auto_match", PRODUCT_AUTO_MATCH))
            PRODUCT_MATCH_INTERVAL = float(_ov.get("product_match_interval", PRODUCT_MATCH_INTERVAL))
            PRODUCT_ORB_MIN_INLIERS = int(_ov.get("product_orb_min_inliers", PRODUCT_ORB_MIN_INLIERS))
            PRODUCT_ORB_MIN_RATIO = float(_ov.get("product_orb_min_ratio", PRODUCT_ORB_MIN_RATIO))
            PRODUCT_ORB_MIN_SCORE = float(_ov.get("product_orb_min_score", PRODUCT_ORB_MIN_SCORE))
            PRODUCT_ORB_MARGIN = float(_ov.get("product_orb_margin", PRODUCT_ORB_MARGIN))
            PRODUCT_ORB_MARGIN_ABS = int(_ov.get("product_orb_margin_abs", PRODUCT_ORB_MARGIN_ABS))
            PRODUCT_VISUAL_MIN_SIM = float(_ov.get("product_visual_min_sim", PRODUCT_VISUAL_MIN_SIM))
            PRODUCT_VISUAL_MIN_MARGIN = float(_ov.get("product_visual_min_margin", PRODUCT_VISUAL_MIN_MARGIN))
            PRODUCT_VISUAL_VOTES = int(_ov.get("product_visual_votes", PRODUCT_VISUAL_VOTES))
            PRODUCT_MATCH_VOTES = int(_ov.get("product_match_votes", PRODUCT_MATCH_VOTES))
            PRODUCT_CLOUD_VOTES = int(_ov.get("product_cloud_votes", PRODUCT_CLOUD_VOTES))
            PRODUCT_CLOUD_VOTE_WINDOW = float(_ov.get("product_cloud_vote_window", PRODUCT_CLOUD_VOTE_WINDOW))
            PRODUCT_CLOUD_CONFLICT_INLIERS = int(_ov.get("product_cloud_conflict_inliers", PRODUCT_CLOUD_CONFLICT_INLIERS))
            PRODUCT_CLOUD_AGREE_MIN_INLIERS = int(_ov.get("product_cloud_agree_min_inliers", PRODUCT_CLOUD_AGREE_MIN_INLIERS))
            PRODUCT_SWITCH_COOLDOWN = float(_ov.get("product_switch_cooldown", PRODUCT_SWITCH_COOLDOWN))
            PRODUCT_MANUAL_LOCK = float(_ov.get("product_manual_lock", PRODUCT_MANUAL_LOCK))
            PRODUCT_CLOUD_CONFIRM = bool(_ov.get("product_cloud_confirm", PRODUCT_CLOUD_CONFIRM))
            PRODUCT_CLOUD_INTERVAL = float(_ov.get("product_cloud_interval", PRODUCT_CLOUD_INTERVAL))
            PRODUCT_CLOUD_TOPK = int(_ov.get("product_cloud_topk", PRODUCT_CLOUD_TOPK))
            REALTIME_TTS_PREBUFFER = float(_ov.get("realtime_tts_prebuffer", REALTIME_TTS_PREBUFFER))
            REALTIME_PLAY_BUFFER = float(_ov.get("realtime_play_buffer", REALTIME_PLAY_BUFFER))
            REALTIME_TTS_PREFETCH = int(_ov.get("realtime_tts_prefetch", REALTIME_TTS_PREFETCH))
            REALTIME_SENTENCE_MAX_CHARS = int(_ov.get("realtime_sentence_max_chars", REALTIME_SENTENCE_MAX_CHARS))
            REALTIME_VIDEO_INTERVAL_IDLE = float(_ov.get("realtime_video_interval_idle", REALTIME_VIDEO_INTERVAL_IDLE))
            REALTIME_VIDEO_INTERVAL_SPEAK = float(_ov.get("realtime_video_interval_speak", REALTIME_VIDEO_INTERVAL_SPEAK))
            REALTIME_VIDEO_DEDUP = bool(_ov.get("realtime_video_dedup", REALTIME_VIDEO_DEDUP))
            REALTIME_FORCE_LISTEN = bool(_ov.get("realtime_force_listen", REALTIME_FORCE_LISTEN))
            REALTIME_DISABLE_SERVER_TTS = bool(_ov.get("realtime_disable_server_tts", REALTIME_DISABLE_SERVER_TTS))
            REALTIME_ECHO_HOLD = float(_ov.get("realtime_echo_hold", REALTIME_ECHO_HOLD))
            REALTIME_RAW_EVENT_LOG = bool(_ov.get("realtime_raw_event_log", REALTIME_RAW_EVENT_LOG))
    except Exception:                          # noqa: BLE001
        pass


def tmp_path(name):
    """跨平台临时目录：设备用 /maixapp/tmp，PC 预览时用系统临时目录。"""
    if os.path.isdir(TMP_DIR):
        return os.path.join(TMP_DIR, name)
    import tempfile
    return os.path.join(tempfile.gettempdir(), name)
