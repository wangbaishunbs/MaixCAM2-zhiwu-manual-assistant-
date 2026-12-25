# 架构与实现说明

本文档说明「知物 - 说明书助手」的模块划分、数据流、数据目录与管理台接口，便于二次开发与排查问题。

## 1. 运行环境

| 项 | 说明 |
| --- | --- |
| 硬件 | 松果 CAM AI 开发板（MaixCAM2），640×480 触摸屏 |
| 系统 | Ubuntu 22.04 aarch64，Python 3.13（MaixPy） |
| GUI | `maix_lvgl`（LVGL 9.1），深色森林绿主题 |
| 云模型 | 面壁智能 MAP：`https://api.modelbest.cn/v1` |
| 本地 ASR | `sherpa-onnx` + Paraformer-zh-small int8（约 79MB，离线） |
| 本地视觉 | `cv2` ORB + RANSAC（设备预装；不可用时降级为 numpy 相似度） |
| 第三方依赖 | 设备端仅依赖系统预装库（`maix`、`cv2`、`PIL`、`sherpa_onnx`）；Python 代码全部使用标准库与预装库 |

## 2. 模块划分

| 文件 | 职责 |
| --- | --- |
| `app_entry/main.py` | 应用入口：`faulthandler` 崩溃栈、信号退出、启动 UI 与服务 |
| `config.py` | 常量与阈值；支持应用目录下的 `api_config.json` 覆盖 |
| `manual_assistant.py` | `AppService`：后台任务队列（OCR/问答/命名/拍照识别），启停语音、管理台与本地检索服务 |
| `manual_assistant_ui.py` | LVGL 界面：首页、说明书列表、详情、拍摄与识别、语音问答 |
| `manual_store.py` | 存储层：说明书文本、配图、产品照片、`links.json` 绑定、检索分片、图片/照片按项目归类 |
| `qa_engine.py` | 文本问答与 OCR：OpenAI 兼容 `/v1/chat/completions`，无 Key 时离线返回检索片段 |
| `voice_engine.py` | 实时语音问答：WSS `/v1/realtime`、音频采集子进程、VoxCPM2 流式分句 TTS 流水线、分段计时 |
| `voice_input.py` | 所有文本输入框共用的语音输入（本地 Paraformer 离线转写、自动增益） |
| `product_match.py` | 取景产品自动识别：ORB + RANSAC、投票、冷却、手动保护期、云端复核 |
| `camera_helper.py` | 摄像头封装：预览帧、拍照保存、清晰度评估、释放/恢复 |
| `manual_http.py` | 仅监听 `127.0.0.1` 的检索工具 `POST /manual_search`，供 O5 Harness 自定义工具调用 |
| `web_admin.py` | PC 局域网管理台后端（stdlib HTTP），提供页面与全部管理接口 |
| `assets/admin.html` | 管理台单文件前端：所见即所得 Markdown 编辑、导入、配图与照片管理 |
| `busy_marker.py` | 运行期向 OTA 声明忙碌（`/maixapp/modelbest/run/busy`），只删除自己创建的标记 |
| `register_harness_tool.py` | 将本地检索工具注册进 `/root/o5_config.json`（可预览，`--apply` 才写入） |
| `build_app.py` | 打包脚本：生成 `dist/app/manual_assistant/` 与 zip，自动排除凭据 |

## 3. 线程与进程模型

```
主线程（LVGL 20ms 循环，只做控件更新与预览帧刷新）
├── AppService 后台线程（任务队列：OCR / 文本问答 / 智能命名 / 拍照识别）
├── RealtimeVoiceSession
│   ├── 采音子进程（maix.audio.Recorder，避免阻塞 GIL）
│   ├── 上行线程（WSS 发送 1s Unit：16k PCM + JPEG 帧）
│   ├── 下行线程（接收 output.delta，流式分句）
│   ├── TTS 生产者线程（VoxCPM2 长连接 SSE → 24kHz PCM 队列）
│   └── 播放消费线程（有界队列，预取 1~2 句，欠载/首帧打点）
├── ProductMatch 守护线程（低频读取最新预览帧，独立匹配）
├── VoiceInput 识别线程（加载一次 Paraformer，后台预热）
├── web_admin 线程（0.0.0.0:18766）
└── manual_http 线程（127.0.0.1:18765）
```

约束：

- UI 线程绝不直接调用网络、拍照识别或录音接口；
- `maix.audio.Recorder(block=True)` 与 `Player(block=True)` 会占用 GIL，必须放子进程或 `block=False`；
- 预览帧与语音上传共享同一摄像头实例，`read()` 串行，避免 AX_POOL 冲突。

## 4. 数据目录

运行期数据全部位于应用目录内（`config.APP_DIR`），不随源码入库：

```
/maixapp/apps/manual_assistant/
├── api_key.txt              # 个人 API Key（0600，绝不打包/提交）
├── api_config.json          # 可选配置覆盖（见 api_config.example.json）
├── links.json               # 照片 → 说明书绑定、当前说明书
├── manuals/<书名>.txt       # 说明书正文（Markdown 文本）
├── photos/                  # 产品照片：根目录为未绑定，photos/<书名>/ 为已绑定
├── manual_images/           # 说明书配图：manual_images/<书名>/ 或「未分类」
└── asr_model/               # 本地 ASR 模型（model.int8.onnx + tokens.txt）
```

打开管理台 `/api/state` 时会幂等执行整理：已绑定照片移入对应项目目录、被正文引用的配图移入对应项目目录、未被引用的配图归入「未分类」；重命名说明书时同步移动两个项目目录并改写正文中的图片链接。

## 5. 语音问答链路

状态机（`voice_engine.py`）：

1. `session.init` 注入当前说明书摘要作为 system prompt，并请求 `config: {"ttsEnabled": False}`（服务端拒绝时自动降级重试）；
2. 上行：每秒一个 Unit（16000 个 float32 采样 + 一帧 JPEG，静音也发，保持时间线连续）；`force_listen` 恒为 `False`（它是 barge-in 打断标记，不是 VAD 提交标记）；
3. 下行：`response.output.delta(kind=text)` 增量文本 → `split_sentences` 按标点流式分句；
4. TTS：首句立即送 VoxCPM2，固定 `assets/voice_ref.wav` 参考音色；HTTPS 长连接 SSE 增量转换为 24kHz PCM，生产者/消费者队列预取 1~2 句；
5. 播放期间及播完 `REALTIME_ECHO_HOLD=0.8s` 内上行静音，规避无 AEC 时的回声自激；
6. 分段打点写入 `voice_dbg.log`：`T0_CAPTURE → T2_LLM_FIRST/DONE → T3_TTS_FIRST/DONE(RTF) → T4_PLAY_FIRST/UNDERRUN`。

关键配置（`config.py`，均可在 `api_config.json` 覆盖）：

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `REALTIME_TTS_PREBUFFER` | 0.25 | TTS 首包起播前缓冲（秒） |
| `REALTIME_PLAY_BUFFER` | 0.30 | 播放侧目标缓冲（秒） |
| `REALTIME_TTS_PREFETCH` | 2 | TTS 预取句数上限 |
| `REALTIME_SENTENCE_MAX_CHARS` | 24 | 流式分句最大长度 |
| `REALTIME_ECHO_HOLD` | 0.8 | 播报结束后上行静音保护窗口（秒） |
| `REALTIME_DISABLE_SERVER_TTS` | True | 关闭服务端音频生成，由 VoxCPM2 播报 |
| `REALTIME_FORCE_LISTEN` | False | 普通对话不发送 barge-in 标记 |

本地语音输入（`voice_input.py`）：`maix.audio.Recorder` 独立子进程录音 → RMS 静音门槛与纯音/宽带噪声检测 → 自动增益 → Paraformer int8 离线识别；无模型或无 `sherpa_onnx` 时安全降级为错误事件，不会崩溃。

## 6. 产品自动识别

- 每 1.5s 取最新预览帧（长边缩至 480），仅对已绑定说明书的产品照片做本地匹配；
- ORB 特征 + Lowe ratio + RANSAC 单应校验，要求内点数、几何一致率、特征覆盖率、相对次优候选领先幅度同时达标；
- 连续 `PRODUCT_MATCH_VOTES=3` 票命中才切换；两次切换至少间隔 `PRODUCT_SWITCH_COOLDOWN=10s`；手动选书后 `PRODUCT_MANUAL_LOCK=10s` 内不自动切换；
- 本地无强匹配时才低频调用视觉模型复核，云端结果需连续 2 票一致且不与本地最强候选冲突。

## 7. 管理台（`web_admin.py` + `assets/admin.html`）

- 默认监听 `0.0.0.0:18766`（`WEB_ADMIN_PORT=0` 可关闭）；设置 `WEB_ADMIN_TOKEN` 后，接口需携带 `X-Admin-Token` 头或 `?token=...`；
- 页面每次从磁盘读取 `assets/admin.html`，改完刷新即可；前端不依赖任何 CDN，离线可用。

### HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 管理台页面 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 当前说明书、说明书列表、照片、配图、设备信息、Key 状态、设置（并触发幂等整理） |
| GET | `/api/manual?name=` | 读取说明书正文 |
| GET | `/api/diag` | 脱敏诊断信息 |
| GET | `/photo/<name>` | 读取产品照片（支持子目录中的同名照片） |
| GET | `/manual_image/<项目/文件>` | 读取说明书配图（分段 URL 编码，禁止路径穿越） |
| POST | `/api/manual` | 保存/追加说明书 `{name, text, append}` |
| POST | `/api/manual/images` | 批量上传配图 `{project, images:[{path,name,data,project}]}`，每批最多 40 张 |
| POST | `/api/manual/images/organize` | 手动触发配图归类整理 |
| POST | `/api/manual/import` | 一步导入：保存配图 + 重写正文图片链接 + 写入说明书 |
| POST | `/api/manual/image/delete` | 删除配图 `{name}` |
| POST | `/api/manual/rename` | 重命名说明书 `{old, new}`（同步项目目录与正文链接） |
| POST | `/api/manual/delete` | 删除说明书 `{name}` |
| POST | `/api/current` | 切换当前说明书 `{name}` |
| POST | `/api/bind` | 绑定/解绑照片与说明书 `{photo, manual}` |
| POST | `/api/photo/import` | 导入产品图 `{name, manual, data(base64)}`（转 JPEG、最长边 1600、≤8MB） |
| POST | `/api/photo/delete` | 删除产品照片 `{photo}` |
| POST | `/api/key` | 写入 API Key `{key}` |
| POST | `/api/key/clear` | 清除 API Key |

### 前端能力

- 离线 Markdown ↔ HTML 互转（`mdToHtml` / `htmlToMd` / `inlineMd`），所见即所得 `contenteditable` 编辑，支持源码模式切换；
- 预处理 MinerU/PDF 转换产物的 LaTeX 转义与 HTML 表格（`<table>` → 管道表格）；
- 拖入整个文件夹批量导入：说明书按顶层文件夹名命名（同目录多文档时主文档用文件夹名，其余追加 `_2`、`_3`），配图按所属文件夹自动归入对应项目；
- 配图按项目用 `<details>` 折叠展示，顶部项目标签跳转并高亮，折叠状态存 `localStorage`；
- 产品图支持归属选择、多选、拖拽导入，复用导入进度遮罩并支持取消。

## 8. 打包与安装

```
python build_app.py
# 产物：
#   dist/app/manual_assistant/       应用目录（main.py、app.yaml、模块、assets）
#   dist/manual_assistant_app.zip    顶层目录为 manual_assistant 的压缩包
```

`build_app.py` 不会打包 `api_key.txt`、`api_config.json`、运行期数据与 ASR 模型；安装后需单独上传：
`asr_model/`（或运行 `scripts/fetch_asr_model.sh` 后上传）与 `api_key.txt`。
