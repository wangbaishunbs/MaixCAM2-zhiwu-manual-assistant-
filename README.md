# 知物 · 说明书助手（Zhiwu – Manual Assistant）

运行在**松果 CAM AI 开发板（MaixCAM2）**上的端侧多模态说明书管理与语音问答应用：把纸质说明书扫描进来、把电子说明书导入进来，对准产品就能自动切换对应说明书，直接开口提问，MiniCPM 结合当前画面与说明书内容给出回答，并逐句语音播报。

> 面向家庭用户、电子爱好者与现场维修人员：让散落在抽屉里的说明书变成「看得见、问得着」的产品知识库。

## ✨ 功能特性

- **说明书入库**
  - 设备端拍摄说明书并调用视觉模型 OCR；扫描结束后可手动命名或让模型根据正文智能命名。
  - PC 管理台批量导入 Markdown / 纯文本 / 整个文件夹（支持 MinerU 等 PDF 转换产物），所见即所得编辑后写回 Markdown。
- **产品与说明书关联**
  - 设备拍摄产品照片，或在管理台直接导入产品图（jpg/png/webp/bmp/gif），绑定到对应说明书。
  - 取景时自动识别当前产品（本地 ORB + RANSAC 匹配已绑定照片），自动切换到对应说明书；带连续投票、切换冷却与手动选书保护期，避免来回误切。
  - 照片与配图自动按项目归入 `photos/<说明书名>/`、`manual_images/<说明书名>/`，管理台支持项目折叠、标签跳转、删除与重命名联动。
- **语音问答（MiniCPM-o Realtime + VoxCPM2）**
  - WSS `/v1/realtime` 实时上传画面与 16kHz 语音，回答文本流式返回并显示字幕。
  - 回答按标点流式分句，VoxCPM2 固定参考音色流式合成，TTS 生产线程与播放线程预取流水线，边生成边播报。
  - 分段计时落盘（`T0_CAPTURE → T2_LLM → T3_TTS → T4_PLAY`），便于定位延迟与欠载。
- **全界面语音输入**
  - 重命名、文字提问等所有文本输入框均支持 🎤 语音输入：设备本地 sherpa-onnx + Paraformer int8 离线识别，带静音门槛、噪声拦截与自动增益，不依赖网络、不会「脑补」文本。
- **离线可用**
  - 未配置 API Key 或网络不可用时，问答自动退回本地关键词检索并返回说明书原文片段；OCR 不可用时不影响已有说明书的检索与浏览。
- **PC 局域网管理台**
  - 浏览器打开 `http://<设备IP>:18766/` 即可管理说明书、配图、产品照片与 API Key，查看脱敏诊断信息；单文件前端零 CDN 依赖，离线可用。

## 📦 硬件与运行环境

| 项 | 要求 |
| --- | --- |
| 设备 | 松果 CAM AI 开发板（MaixCAM2，640×480 触摸屏，2GB 级内存） |
| 系统 | Ubuntu 22.04 aarch64，Python 3.13（MaixPy），`maix_lvgl`（LVGL 9.1） |
| 云模型 | 面壁智能 MAP 个人 API Key（[platform.modelbest.cn](https://platform.modelbest.cn/)） |
| 本地模型 | sherpa-onnx Paraformer-zh-small int8（约 79MB，按下方步骤下载） |
| 开发机 | Python 3.8+（仅 `build_app.py` 生成图标时需要 Pillow） |

模型分工：

| 模型 | 接口 | 用途 |
| --- | --- | --- |
| `MiniCPM-V-4.7-35B-A3B` | `POST /v1/chat/completions` | 基于说明书的 RAG 问答、拍照看图问答、OCR、智能命名、产品识别云端复核 |
| `minicpm-o5-realtime` | `WSS /v1/realtime?mode=video` | 实时音视频对话，流式输出回答文本与字幕 |
| `VoxCPM2` | `POST /v1/audio/speech` | 固定音色的流式语音合成与播报 |
| `sherpa-onnx` Paraformer int8 | 设备本地 | 离线语音输入转写（非 MiniCPM 系列） |

## 🚀 快速开始

### 1. 获取代码与本地 ASR 模型

```bash
git clone https://github.com/<your-name>/zhiwu-manual-assistant.git
cd zhiwu-manual-assistant

# 下载并校验 Paraformer 模型到 asr_model/
bash scripts/fetch_asr_model.sh
# 期望 md5：
#   ed162f25742c8480bf453125d8ba49fc  asr_model/model.int8.onnx
#   cd06b92856de843845c0e4ea71ff6316  asr_model/tokens.txt
```

也可手动下载 [`sherpa-onnx-paraformer-zh-small-2024-03-09.tar.bz2`](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-paraformer-zh-small-2024-03-09.tar.bz2)，把其中的 `model.int8.onnx` 与 `tokens.txt` 放到 `asr_model/`。模型体积较大，**不纳入 Git 仓库**。

### 2. 打包应用

```bash
python build_app.py
# 生成：
#   dist/app/manual_assistant/      可直接上传的应用目录
#   dist/manual_assistant_app.zip   顶层目录为 manual_assistant 的压缩包
```

### 3. 安装到设备

确认设备已联网并开启 SSH（默认 `root@<device_ip>`），且 `/maixapp/apps/manual_assistant/` 不存在（避免覆盖你已有的同名应用）：

```bash
scp -r dist/app/manual_assistant root@<device_ip>:/maixapp/apps/
ssh root@<device_ip> "python /maixapp/apps/gen_app_info.py"   # 刷新菜单图标
```

把本地 ASR 模型与个人 API Key 单独上传（两者都不随包分发）：

```bash
scp -r asr_model root@<device_ip>:/maixapp/apps/manual_assistant/
printf '%s\n' '你的-MAP-个人-API-Key' > api_key.txt
scp api_key.txt root@<device_ip>:/maixapp/apps/manual_assistant/api_key.txt
ssh root@<device_ip> "chmod 600 /maixapp/apps/manual_assistant/api_key.txt"
```

在设备桌面点击「**知物 - 说明书助手**」图标启动。首次加载 ASR 模型约需十几秒（后台预热，不影响界面操作）。

> ⚠️ 不要把 `api_key.txt`、`api_config.json`、`links.json`、`manuals/`、`photos/`、`manual_images/` 提交到公开仓库，`.gitignore` 已默认忽略。

### 4. 打开 PC 管理台

与设备处于同一局域网时，浏览器访问：

```
http://<device_ip>:18766/
```

在页面设置中填入 API Key 可免去手工上传 `api_key.txt`；如需保护管理台，在设备应用目录放置 `api_config.json`（参考 `api_config.example.json`）并设置 `admin_token`。

### 5. 快速体验

1. 管理台点击「导入说明书」，把 `examples/sample_manual.md` 拖进去（或导入自己的文件夹）；
2. 设备端点击「扫描说明书」或刷新说明书列表，选择刚导入的说明书；
3. 首页点击「开始提问」，可直接说「这个指示灯闪烁是什么意思」「怎么恢复出厂设置」，也可以先拍一张产品照片；
4. 对准已绑定产品照片的产品，取景识别会自动切换到对应说明书。

## ⚙️ 配置说明

默认配置在 `config.py`。设备端可在应用目录放置 `api_config.json` 覆盖（全部字段可省略）：

```json
{
  "base": "https://api.modelbest.cn/v1",
  "chat_model": "MiniCPM-V-4.7-35B-A3B",
  "vision_model": "MiniCPM-V-4.7-35B-A3B",
  "realtime_model": "minicpm-o5-realtime",
  "tts_model": "VoxCPM2",
  "web_admin_port": 18766,
  "admin_token": "",
  "manual_http_port": 18765,
  "product_auto_match": true,
  "confirm_shot": false
}
```

常用开关：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `web_admin_port` | `18766` | 管理台端口，`0` 为关闭 |
| `admin_token` | `""` | 管理台访问令牌，非空时接口需带 `X-Admin-Token` 或 `?token=` |
| `manual_http_port` | `18765` | 本机检索工具端口（仅 `127.0.0.1`），`0` 为关闭 |
| `product_auto_match` | `true` | 取景产品自动识别开关 |
| `confirm_shot` | `false` | 拍摄后是否二次确认（默认拍完直接保存） |
| `realtime_tts_prebuffer` / `realtime_play_buffer` | `0.25` / `0.30` | TTS 起播缓冲与播放目标缓冲（秒） |
| `realtime_echo_hold` | `0.8` | 播报结束后上行静音保护窗口（秒） |
| `realtime_force_listen` | `false` | 普通对话不发送 barge-in 标记（勿随意打开） |

更多字段（产品识别阈值、实时链路参数、OCR 清晰度阈值等）直接见 `config.py` 注释。

## 📁 目录结构

```
.
├── app_entry/                 # MaixPy 应用入口
│   ├── main.py                # 启动、faulthandler、信号退出
│   ├── app.yaml               # 菜单应用元信息（id / name / version / icon）
│   └── assets/icon.png
├── assets/
│   ├── admin.html             # PC 管理台单文件前端（离线可用）
│   ├── icon.svg / icon.png / render_icon.py
│   └── voice_ref.wav          # VoxCPM2 固定音色参考音频
├── asr_model/                 # 本地 ASR 模型（需自行下载，不入库）
├── docs/ARCHITECTURE.md       # 架构、数据流、管理台接口详述
├── examples/sample_manual.md  # 可直接导入的示例说明书
├── scripts/fetch_asr_model.sh # 下载并校验 ASR 模型
├── api_config.example.json    # 设备端配置覆盖示例
├── build_app.py               # 打包脚本
├── config.py                  # 配置与阈值
├── manual_assistant.py        # AppService 后台服务与任务队列
├── manual_assistant_ui.py     # LVGL 界面（首页/列表/详情/拍摄/问答）
├── manual_store.py            # 存储层：说明书/照片/配图/绑定/检索/归类
├── qa_engine.py               # 文本问答、OCR、智能命名
├── voice_engine.py            # 实时语音问答与 TTS 流水线
├── voice_input.py             # 全界面语音输入（本地 Paraformer）
├── product_match.py           # 产品自动识别（ORB + RANSAC + 投票）
├── camera_helper.py           # 摄像头封装
├── manual_http.py             # 本机检索 HTTP 工具（O5 Harness 可调用）
├── web_admin.py               # 管理台后端
├── register_harness_tool.py   # 注册检索工具到 O5 Harness
├── busy_marker.py             # OTA 忙碌标记
└── LICENSE                    # MIT
```

运行期数据与配置（`api_key.txt`、`api_config.json`、`links.json`、`manuals/`、`photos/`、`manual_images/`）位于应用目录，已被 `.gitignore` 忽略。

## 📈 实测效果

在 MaixCAM2 真机上分段计时与日志实测：

| 项目 | 结果 |
| --- | --- |
| 实时语音播报 | VoxCPM2 流式首包 0.37–0.59s，RTF 0.32–0.82（<1），播放欠载 `UNDERRUN=0`，句间衔接约 0.10s |
| 本地语音输入 | 4.8s 人声转写约 1.55s；静音/纯音/噪声被拦截 |
| 产品识别 | 本地 ORB + RANSAC，与绑定照片强匹配内点 450+ 时快速切换；不依赖云端 |
| 管理台导入 | 整个文件夹 25 个文件约 1.2s 完成，24 张配图 0 跳过、23 处引用自动重写并归类 |
| 资源占用 | 语音播报阶段可用内存约 172MB，无 OOM |

### 踩坑与优化结论

1. **语音卡顿先分段计时**：把一轮问答拆成采音、视觉、LLM 首字、TTS 首包/整句、播放首帧/欠载打点，发现瓶颈在「等整段回答再合成」。改为按标点流式分句 + VoxCPM2 长连接 SSE + 预取 1~2 句后首句明显提前。
2. **`force_listen` 是 barge-in 语义**：不是 VAD 提交标记；普通对话每秒携带会导致服务端不断截断回合、出现 10s 无首字。改为恒 `False`，只持续发送完整 1s 静音 Unit 保持时间线连续。
3. **实时全模态模型不适合当严格 ASR**：静音/纯音/噪声会被「脑补」成固定句子；改用本地 Paraformer 离线识别，前置电平门槛与噪声检测。
4. **GIL 是隐形瓶颈**：`maix.audio.Recorder/Player(block=True)` 会阻塞主线程 1s，采音必须放独立子进程、播放用 `block=False`。
5. **启动段错误**：用 `faulthandler` 抓 native 信号栈，定位在 launcher→应用交接期 `lv.init` 之后；延长显示/触摸初始化等待、移除构造期 `timer_handler`、`lv.init` 失败重建重试后稳定。
6. **产品防误切换**：单靠云端视觉描述会在同系列产品间来回跳；改成本地 ORB + RANSAC 为主，云端/颜色结果只做辅助投票，配合切换冷却与手动保护期。

## 🔐 隐私与安全

- API Key 仅在设备本地 `api_key.txt`（权限 0600）保存，打包与日志均不输出明文；
- 管理台默认无令牌、监听局域网，请只在可信网络开启，或配置 `admin_token`；
- 说明书、照片、配图均保存在设备本地应用目录，不会上传到除你配置的模型服务之外的第三方；
- 语音与画面仅在实时问答期间发送到你配置的 MAP 接口；本地语音输入全程离线。

## ⚠️ 已知限制

- 实时语音链路依赖 `minicpm-o5-realtime` 的 WebSocket 协议与事件格式，模型或网关升级后可能需要同步调整 `voice_engine.py`；
- 产品自动识别要求产品照片与实物角度、光照相近，强反光或大幅遮挡时可能暂不切换（宁可保持当前说明书也不抖动）；
- 没有音频回声消除（AEC）硬件，外放音量很大或离设备很近时可能影响收音，已通过播报期间静音窗口缓解；
- 管理台面向局域网使用，未做多用户权限与 HTTPS；
- 设备端不支持 PDF 直接解析：建议先在 PC 用 MinerU 等工具转成图文 Markdown，再用管理台导入；
- `sherpa-onnx`、`maix`、`cv2`、`maix_lvgl` 依赖设备系统预装环境，PC 上不能直接运行完整应用。

## 🤝 贡献

欢迎提交 Issue 与 Pull Request：

1. Fork 本仓库并创建特性分支；
2. 保持代码仅依赖设备预装库与 Python 标准库；
3. 修改后运行 `python -m py_compile *.py`，并在真机验证相关页面与链路；
4. 不要提交任何 API Key、设备 IP、个人说明书或照片数据。

## 📄 许可证与致谢

- 本项目代码采用 [MIT License](LICENSE)；
- 使用的模型与组件遵循各自许可：MiniCPM 系列 / VoxCPM（面壁智能）、[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（Apache-2.0）、[MaixPy](https://github.com/sipeed/MaixPy)、LVGL（MIT）；
- `assets/voice_ref.wav` 为固定音色示例参考音频，可按需替换为你自有或已获授权的参考音频；
- 松果 CAM 开发文档：[TheNight-Watch/pineacam-docs](https://github.com/TheNight-Watch/pineacam-docs)。
