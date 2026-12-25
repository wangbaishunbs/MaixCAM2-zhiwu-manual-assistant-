"""LVGL 640x480 界面：知物 · 说明书助手（深色森林绿视觉，对齐产品关联版设计稿）。

页面：home / manuals / detail / photo（拍摄说明书 + 关联产品照片）/ ask（语音问答）。
规则（防花屏/卡顿/拖动）：
- UI 线程只做控件更新，网络/拍照识别全部走 AppService 后台线程；
- 页面切换用「移出屏幕」方式，避免依赖不确定的 flag API；
- 相机预览帧由主循环低频刷新，原生 640x480 原始像素直喂 LVGL；
- 除说明书列表与正文外，所有容器禁止 SCROLLABLE 并移除默认 padding。
"""
import os
import time

try:
    import maix_lvgl as lv
    from maix import display as _maix_display, touchscreen as _maix_touch
    HAS_MAIX = True
except ImportError:
    lv = None
    _maix_display = _maix_touch = None
    HAS_MAIX = False

import config  # noqa: E402

W, H = 640, 480

# 知物设计稿配色
C_BG = 0x101B1B          # --bg
C_SURFACE = 0x1A2928     # --surface / 卡片
C_ROW = 0x1B2B29         # 列表行
C_DETAIL = 0x1C2C29      # 内容预览框
C_LINE = 0x344443         # --line
C_TEXT = 0xEDF3ED         # --text
C_DIM = 0xA4B5AE          # --muted
C_ACCENT = 0xC9ED9B       # --accent（主按钮/角标/强调）
C_ORANGE = 0xF4BB7C       # --orange
C_CYAN = 0xB1DDD6
C_ICON_G = 0x30443B
C_ICON_O = 0x49392D
C_ICON_C = 0x304042
C_CAMERA = 0x172522
C_BTN = 0x283D35
C_BADGE = 0x263B34
C_BADGE_LINE = 0x607467
C_TOPBACK = 0x243532
C_DARK = 0x1A291C         # 主按钮文字色
C_ANSWER = 0x142420
C_FOOTER = 0x95A9A1
C_OK, C_WARN = C_ACCENT, C_ORANGE   # 兼容旧调用

CHIPS = ["怎么使用？", "有什么功能？", "注意事项", "保修多久？", "这是什么产品？"]
KEY_ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm", "1234567890"]
OFF = 2000              # 隐藏页面 / 浮层的坐标


def _safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except (AttributeError, TypeError):
        return None


_IMG_CLS = None
if lv is not None:
    _IMG_CLS = getattr(lv, "image", None) or getattr(lv, "img", None)


def _lv_init_maix(tries=8, delay=0.25):
    """接住 launcher 预初始化的 LVGL；VO 交接瞬间可能短暂未释放，做有限重试。"""
    last_err = None
    for _ in range(tries):
        try:
            lv.init()
            return
        except RuntimeError as e:              # noqa: BLE001
            last_err = e
            time.sleep(delay)
    raise last_err


def _create_display_touch(tries=8, delay=0.25):
    """等 launcher 彻底释放 VO 后再创建 Display/Touch，避免交接期 VO init failed。"""
    last_err = None
    for _ in range(tries):
        try:
            return _maix_display.Display(), _maix_touch.TouchScreen()
        except Exception as e:                 # noqa: BLE001
            last_err = e
            time.sleep(delay)
    raise last_err


class ManualAssistantUI:
    def __init__(self, on_exit=None):
        # 先接住 launcher 已初始化的 LVGL；下方统一走
        # deinit → Display/Touch → lv.init(disp, touch) 的稳定交接流程
        if HAS_MAIX:
            _lv_init_maix()
        else:
            lv.init(W, H)
        self.scr = lv.screen_active()
        _safe(self.scr.set_style_bg_color, lv.color_hex(C_BG), 0)
        self.keep_running = True
        self.on_exit = on_exit
        self.current_page = "home"
        self.service = None
        self.scan_mode = None          # None / "new" / "append"
        self.scan_pages = 0
        self.scan_manual = ""
        self.associate_mode = False    # 设计稿 associate 页：关联产品照片
        self.selected_manual = ""
        self.photo_manual = ""         # 拍照页当前关联/锁定的说明书
        self._last_diag = ""
        self._shot_pending = None      # 可选拍照确认态："scan" / "photo"
        self._last_blur_reject = 0.0   # 上次清晰度拦截时间（连续两次放行）
        self._key_confirm_at = 0.0     # 清除 Key 二次点击截止时间戳
        self._match_manual = ""        # 取景自动识别到的说明书
        self._match_photo = ""         # 命中的参考产品照片
        self._match_source = ""        # orb / cloud / numpy
        self._match_at = 0.0
        self._list_btns = []
        self._list_rows = []           # (name, row_button, right_mark_label)
        self._chip_btns = []
        self._key_btns = []
        self._dictation_targets = {}   # target -> (textarea, btn, hint, idle_hint, idle_label, max_len)
        self._btn_labels = {}          # button -> label（binding 无 child API）
        self._btn_geom = {}            # button -> (w, h, font_size) 用于文字居中
        self.fonts = {}

        self._dbg("UI init start: HAS_MAIX=%s lv_initialized=%s" %
                  (HAS_MAIX, getattr(lv, "_initialized", "?")))
        if HAS_MAIX:
            if getattr(lv, "_initialized", False):
                time.sleep(0.30)               # launcher 刚重启时先等桌面 VO 稳定
                self._dbg("deinit launcher pre-init")
                try:
                    lv.deinit()
                    self._dbg("deinit OK")
                except Exception as e:          # noqa: BLE001
                    self._dbg("deinit err: %s" % e)
                time.sleep(0.45)                # 给 VO/AX_POOL 释放留出时间
            self._disp, self._touch = _create_display_touch()
            self._dbg("Display/Touch created")
            time.sleep(0.20)                    # VO 就绪后再初始化 LVGL 驱动
            try:
                lv.init(self._disp, self._touch)
                self._dbg("fresh lv.init OK")
            except RuntimeError as e:           # noqa: BLE001
                self._dbg("lv.init fallback: %s" % e)
                time.sleep(0.40)
                self._disp, self._touch = _create_display_touch()
                lv.init(self._disp, self._touch)
                self._dbg("fresh lv.init retry OK")
        else:
            lv.init(W, H)
        self._dbg("fonts start")
        self._load_fonts()
        self._dbg("fonts OK n=%d" % len(self.fonts))
        self.scr = lv.screen_active()
        self._dbg("screen_active OK")
        _safe(self.scr.set_style_bg_color, lv.color_hex(C_BG), 0)
        f16 = self._font(16)
        if f16:
            _safe(self.scr.set_style_text_font, f16, 0)
        # 刷出纯色底+启动提示；此阶段不调 timer_handler（VO 刚就绪易段错误），由 main.py 统一 tick
        boot = lv.label(self.scr)
        boot.set_text("启动中…")
        _safe(boot.set_style_text_color, lv.color_hex(C_DIM), 0)
        boot.set_pos(280, 220)
        self._dbg("boot label OK")
        time.sleep(0.04)
        try:
            boot.delete()
            self._dbg("boot delete OK")
        except Exception:                      # noqa: BLE001
            pass
        import manual_store
        self.selected_manual = manual_store.current_manual()
        self._dbg("current_manual OK")
        self._dbg("build start")
        self._build()
        self._dbg("build OK")

    def _dbg(self, msg):
        """调试日志：写到 /maixapp/tmp/ma_dbg.log（与崩溃日志分开）。"""
        try:
            with open(config.tmp_path("ma_dbg.log"), "a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:                      # noqa: BLE001
            pass

    def _load_fonts(self):
        """加载中文字体（freetype），缺失时用内置英文字体。"""
        path = config.FONT_PATH
        if path and os.path.isfile(path):
            for size in (12, 13, 14, 15, 16, 18, 20, 22, 26, 30):
                f = _safe(lv.freetype_font_create, path, 0, size, 0)
                if f:
                    self.fonts[size] = f

    def _font(self, size=16):
        if size in self.fonts:
            return self.fonts[size]
        if not self.fonts:
            return None
        return self.fonts[min(self.fonts, key=lambda k: abs(k - size))]

    def _apply_font(self, obj, size):
        f = self._font(size)
        if f:
            _safe(obj.set_style_text_font, f, 0)

    def _build(self):
        self._noscroll(self.scr, "scr")
        # 六个全屏页面，各自绘制顶栏（对齐设计稿 .view{inset:0}）
        self.pages = {}
        for key, builder in (("home", self._page_home),
                             ("manuals", self._page_manuals),
                             ("detail", self._page_detail),
                             ("photo", self._page_photo),
                             ("ask", self._page_ask)):
            page = lv.obj(self.scr)
            page.set_pos(0, 0)
            page.set_size(W, H)
            self._noscroll(page, "page:" + key)
            _safe(page.set_style_bg_color, lv.color_hex(C_CAMERA if key in
                  ("photo", "ask") else C_BG), 0)
            _safe(page.set_style_bg_opa, 255, 0)
            self.pages[key] = builder(page)
        # 命名浮层挂在 screen 顶层（最后创建保证置顶），详情页重命名与扫描结束命名共用
        self._build_rename_overlay()
        self.show_page("home")

    # ================= 控件小工具 =================

    def _plain(self, obj):
        """去掉 lv.obj 默认的卡片边框/底色。"""
        _safe(obj.set_style_border_width, 0, 0)
        opa = getattr(lv, "OPA", None)
        if opa is not None:
            _safe(obj.set_style_bg_opa, opa.TRANSP, 0)
        return obj

    def _noscroll(self, obj, tag=""):
        """彻底禁止容器拖动滚动（SCROLLABLE 标志 + 清默认 padding）。"""
        _safe(obj.set_scrollbar_mode, lv.SCROLLBAR_MODE.OFF)
        _safe(obj.set_style_pad_all, 0, 0)
        fl = getattr(lv, "OBJ_FLAG", None)
        sc = getattr(fl, "SCROLLABLE", None) if fl is not None else None
        if sc is not None:
            try:
                obj.remove_flag(sc)
                if not getattr(self, "_ns_logged", False):
                    self._ns_logged = True
                    self._dbg("remove_flag(SCROLLABLE) OK %s" % tag)
            except Exception as e:             # noqa: BLE001
                if not getattr(self, "_ns_logged", False):
                    self._ns_logged = True
                    self._dbg("remove_flag fail %s: %r" % (tag, e))

    def _floating(self, obj):
        fl = getattr(lv, "OBJ_FLAG", None)
        ff = getattr(fl, "FLOATING", None) if fl is not None else None
        if ff is not None:
            try:
                obj.add_flag(ff)
            except Exception:                  # noqa: BLE001
                pass

    def _scroll_home(self, obj):
        """把容器滚动位置归零（滑过的偏移必须复位，否则底部 UI 停在屏外）。"""
        try:
            obj.scroll_to(0, 0, 0)
        except Exception:                      # noqa: BLE001
            try:
                obj.scroll_to_x(0)
                obj.scroll_to_y(0)
            except Exception:                  # noqa: BLE001
                pass

    def _rect(self, parent, x, y, w, h, color, radius=0,
              border=0, border_color=None, opa=255):
        o = lv.obj(parent)
        o.set_pos(x, y)
        o.set_size(w, h)
        self._noscroll(o, "rect")
        _safe(o.set_style_bg_color, lv.color_hex(color), 0)
        if hasattr(lv, "OPA"):
            _safe(o.set_style_bg_opa, opa, 0)
        if border:
            _safe(o.set_style_border_width, border, 0)
            if border_color is not None:
                _safe(o.set_style_border_color, lv.color_hex(border_color), 0)
        if radius:
            _safe(o.set_style_radius, radius, 0)
        return o

    def _button_box(self, parent, x, y, w, h, bg, border=None, radius=10, cb=None):
        """可点击的卡片/列表行：用 lv.button 保证点击可用（不依赖 CLICKABLE 常量）。"""
        b = lv.button(parent)
        b.set_pos(x, y)
        b.set_size(w, h)
        self._noscroll(b, "box")
        _safe(b.set_style_bg_color, lv.color_hex(bg), 0)
        _safe(b.set_style_bg_opa, 255, 0)
        _safe(b.set_style_border_width, 1 if border is not None else 0, 0)
        if border is not None:
            _safe(b.set_style_border_color, lv.color_hex(border), 0)
        if radius:
            _safe(b.set_style_radius, radius, 0)
        if cb is not None:
            b.add_event_cb(cb, lv.EVENT.CLICKED, None)
        return b

    def _label(self, parent, x, y, text, color, w=None, size=None):
        lb = lv.label(parent)
        lb.set_pos(x, y)
        lb.set_text(text)
        _safe(lb.set_style_text_color, lv.color_hex(color), 0)
        if w:
            lb.set_width(w)
        if size:
            self._apply_font(lb, size)
        return lb

    def _center_text(self, btn, text):
        """按字符宽度估算把按钮文字居中（binding 无可靠 align API）。"""
        lb = self._btn_labels.get(btn)
        geom = self._btn_geom.get(btn)
        if lb is None or geom is None:
            return
        w, h, size = geom
        est = 0.0
        for ch in text.split("\n")[0]:
            est += size if ord(ch) > 127 else size * 0.58
        px = max(2, int((w - est) / 2))
        py = max(0, int((h - size) / 2) - 1)
        try:
            lb.set_pos(px, py)
        except Exception:                      # noqa: BLE001
            pass

    def _mk_btn(self, parent, x, y, w, h, text, cb, bg=None, fg=None,
                border=None, radius=9, size=15):
        b = lv.button(parent)
        b.set_pos(x, y)
        b.set_size(w, h)
        self._noscroll(b, "btn")
        if bg is not None:
            _safe(b.set_style_bg_color, lv.color_hex(bg), 0)
            _safe(b.set_style_bg_opa, 255, 0)
        if border is not None or bg is not None:
            _safe(b.set_style_border_width, 1 if border is not None else 0, 0)
            if border is not None:
                _safe(b.set_style_border_color, lv.color_hex(border), 0)
        if radius:
            _safe(b.set_style_radius, radius, 0)
        lb = lv.label(b)
        lb.set_text(text)
        _safe(lb.set_style_text_color, lv.color_hex(fg if fg is not None else C_TEXT), 0)
        self._apply_font(lb, size)
        self._btn_labels[b] = lb
        self._btn_geom[b] = (w, h, size)
        self._center_text(b, text)
        b.add_event_cb(cb, lv.EVENT.CLICKED, None)
        return b

    def _btn_label(self, btn, text):
        """改按钮文字。binding 没有 child()/get_child()，必须用保存的 label 引用。"""
        lb = self._btn_labels.get(btn)
        if lb is not None:
            try:
                lb.set_text(text)
                self._center_text(btn, text)
                return
            except Exception:                  # noqa: BLE001
                pass
        for getter in ("child", "get_child"):
            try:
                getattr(btn, getter)(0).set_text(text)
                return
            except Exception:                  # noqa: BLE001
                continue
        self._dbg("btn label fail: %r" % text)

    def _topbar(self, page, title, right="", back_cb=None):
        """设计稿 .topbar：返回方块 + 标题 + 右侧说明。"""
        self._rect(page, 0, 0, W, 70, C_BG)
        self._mk_btn(page, 28, 13, 44, 44, "‹",
                     back_cb or (lambda *_: self.show_page("home")),
                     bg=C_TOPBACK, border=0x3A4D48, radius=10, size=26)
        tl = self._label(page, 88, 20, title, C_TEXT, 300, 20)
        if right:
            self._label(page, 420, 26, right, C_DIM, 192, 14)
        return tl

    def _corners(self, parent, x, y, w, h, arm=24):
        """设计稿取景框：8 段浅绿直角描边，中间完全透明不遮挡画面。"""
        parts = []
        for px, py, pw, ph in (
            (x, y, arm, 2), (x, y, 2, arm),
            (x + w - arm, y, arm, 2), (x + w - 2, y, 2, arm),
            (x, y + h - 2, arm, 2), (x, y + h - arm, 2, arm),
            (x + w - arm, y + h - 2, arm, 2), (x + w - 2, y + h - arm, 2, arm),
        ):
            parts.append(self._rect(parent, px, py, pw, ph, C_ACCENT))
        return parts

    def _cam_top(self, page, title, sub, badge, back_cb):
        """设计稿 .camera-top：暗色渐变近似 + 返回键 + 标题/副标题 + 状态徽标。"""
        self._rect(page, 0, 0, W, 92, 0x04100B, opa=205)
        self._mk_btn(page, 24, 18, 44, 44, "‹", back_cb,
                     bg=C_BADGE, border=0x3A4D48, radius=10, size=26)
        tl = self._label(page, 80, 16, title, C_TEXT, 340, 18)
        sl = self._label(page, 80, 42, sub, 0xCFDBD2, 350, 13)
        bd = self._mk_btn(page, 440, 22, 176, 32, badge, lambda *_: None,
                          bg=C_BADGE, border=C_BADGE_LINE, radius=6, size=13)
        return tl, sl, bd

    def _hud_label(self, parent, x, y, w, h, color, size=14, bg=0x101820, opa=185):
        """半透明悬浮文字条（兼容旧调用）。"""
        lab = lv.label(parent)
        lab.set_pos(x, y)
        lab.set_size(w, h)
        _safe(lab.set_style_text_color, lv.color_hex(color), 0)
        if bg is not None:
            _safe(lab.set_style_bg_color, lv.color_hex(bg), 0)
            _safe(lab.set_style_bg_opa, opa, 0)
            _safe(lab.set_style_radius, 6, 0)
        _safe(lab.set_style_pad_left, 8, 0)
        _safe(lab.set_style_pad_top, 4, 0)
        self._apply_font(lab, size)
        lab.set_text("")
        return lab

    # ================= 首页 =================

    def _page_home(self, page):
        # .header
        self._rect(page, 0, 0, W, 72, C_BG)
        self._rect(page, 32, 20, 31, 31, C_SURFACE, radius=9, border=1,
                   border_color=0xB8D79C)
        self._label(page, 39, 22, "知", C_ACCENT, 18, 18)
        self._label(page, 76, 20, "知物", C_TEXT, 42, 17)
        self._label(page, 120, 23, "说明书助手", 0xA5B9AD, 120, 14)
        self._rect(page, 492, 32, 7, 7, C_ACCENT, radius=4)
        self.h_status = self._label(page, 506, 25, "准备就绪", 0xB9CBBd, 110, 14)

        # .home-main
        self._label(page, 32, 90, "YOUR MANUAL COMPANION", C_ACCENT, 400, 13)
        self._label(page, 32, 116, "让每件产品，都好用。", C_TEXT, 430, 30)
        self._label(page, 32, 160, "录入说明书，随时问、随时懂。", C_DIM, 400, 15)
        self.h_count = self._label(page, 462, 152, "00 本说明书", C_DIM, 146, 14)

        # .cards 三张功能卡（说明书 / 拍摄说明书 / 语音问答）
        cards = (
            ("书", C_ICON_G, C_ACCENT, "说明书", "查看已录入的说明书",
             lambda *_: self.show_page("manuals")),
            ("扫", C_ICON_O, C_ORANGE, "拍摄说明书", "扫描并录入纸质内容",
             lambda *_: self.start_scan("new")),
            ("声", C_ICON_C, C_CYAN, "语音问答", "对准产品，开口提问",
             lambda *_: self.show_page("ask")),
        )
        for i, (glyph, ibg, ifg, title, sub, cb) in enumerate(cards):
            x = 32 + i * 196
            card = self._button_box(page, x, 200, 184, 173, C_SURFACE,
                                    border=C_LINE, radius=12, cb=cb)
            # 作为卡片子控件，点击文字/图标也会冒泡到卡片按钮
            self._rect(card, 17, 17, 42, 42, ibg, radius=10)
            self._label(card, 27, 23, glyph, ifg, 20, 18)
            self._label(card, 17, 77, title, C_TEXT, 150, 18)
            self._label(card, 17, 106, sub, 0xB6C5BD, 152, 13)
            self._floating(card)

        # 诊断与 Key 设置（低调放在 footer 上方，不占主视觉）
        self._mk_btn(page, 32, 386, 96, 24, "服务自检", self._on_diag,
                     bg=C_SURFACE, fg=C_ACCENT, border=C_LINE, radius=6, size=12)
        self._clear_key_btn = self._mk_btn(page, 136, 386, 128, 24,
                                           "清除 API Key", self._on_clear_key,
                                           bg=C_SURFACE, fg=C_DIM,
                                           border=C_LINE, radius=6, size=12)
        self.h_ai = self._label(page, 276, 390, "", C_DIM, 332, 12)
        self.h_diag = self._label(page, 32, 414, "", C_DIM, 576, 12)

        # .home-footer + 可见退出路径
        self._label(page, 32, 448, "知识，触手可及", C_FOOTER, 200, 13)
        self.h_font = self._label(page, 240, 449, "", C_FOOTER, 200, 12)
        self._label(page, 454, 449, "640 × 480", C_FOOTER, 110, 12)
        self._mk_btn(page, 572, 442, 36, 26, "退出", self._on_exit,
                     bg=C_SURFACE, fg=C_FOOTER, border=C_LINE, radius=6, size=11)
        return page

    # ================= 说明书列表 =================

    def _page_manuals(self, page):
        self._topbar(page, "说明书", back_cb=lambda *_: self.show_page("home"))
        self._mk_btn(page, 444, 15, 168, 40, "＋ 扫描新书",
                     lambda *_: self.start_scan("new"),
                     bg=C_ACCENT, fg=C_DARK, radius=9, size=14)
        self.m_topright = self._label(page, 312, 28, "", C_DIM, 120, 14)
        self._label(page, 32, 78, "我的说明书", C_TEXT, 340, 26)
        self._label(page, 32, 110, "点击说明书查看详情与关联操作", C_DIM, 380, 13)
        self.m_tag = self._rect(page, 440, 88, 168, 30, C_SURFACE, radius=6,
                                border=0x526A54)
        self.m_tag_lb = self._label(page, 450, 94, "示例数据", 0xD8E7D0, 150, 13)

        # 列表区域允许上下滑动（唯一可滚区域之一）；点击行直接进入详情页
        self.m_list_area = self._plain(lv.obj(page))
        self.m_list_area.set_pos(32, 136)
        self.m_list_area.set_size(576, 312)
        _safe(self.m_list_area.set_scrollbar_mode, lv.SCROLLBAR_MODE.OFF)
        _safe(self.m_list_area.set_style_pad_all, 0, 0)

        # 底部状态条（不拦截点击、不被列表溢出遮挡）
        self._rect(page, 0, 452, W, 28, C_SURFACE)
        self.m_sel_label = self._label(page, 32, 456, "未选择说明书", C_DIM, 576, 13)
        self.m_bind_label = self.m_sel_label
        return page

    # ================= 说明书详情 =================

    def _page_detail(self, page):
        # 顶栏左侧直接显示当前说明书名称（取代原「说明书详情」占位文字）
        self._topbar(page, "", "说明书详情",
                     back_cb=lambda *_: self.show_page("manuals"))
        self.d_title_btn = self._mk_btn(page, 88, 14, 332, 42, "",
                                        self._on_rename_open,
                                        bg=C_BG, fg=C_TEXT, radius=0, size=18)
        self.d_title = self._btn_labels[self.d_title_btn]
        self.d_title.set_pos(0, 10)     # 保持顶栏标题左对齐
        self._rect(page, 32, 84, 576, 266, C_DETAIL, radius=10,
                   border=1, border_color=0x3C514A)
        self._label(page, 50, 96, "内容预览", C_TEXT, 240, 16)
        self.d_status = self._label(page, 300, 98, "", C_DIM, 290, 12)
        # 正文区允许滚动（唯一可滚区域之二）
        self.d_scroll = self._plain(lv.obj(page))
        self.d_scroll.set_pos(50, 122)
        self.d_scroll.set_size(540, 218)
        _safe(self.d_scroll.set_scrollbar_mode, lv.SCROLLBAR_MODE.OFF)
        _safe(self.d_scroll.set_style_pad_all, 0, 0)
        self.m_detail_label = lv.label(self.d_scroll)
        self.m_detail_label.set_width(528)
        self.m_detail_label.set_text("选择一本说明书查看详情")
        _safe(self.m_detail_label.set_style_text_color, lv.color_hex(C_DIM), 0)
        self._apply_font(self.m_detail_label, 14)

        # 单书操作集中在本页：续扫 / 拍产品 / 关联旧照 / 删除 / 语音提问
        self._mk_btn(page, 32, 360, 184, 42, "续扫此本",
                     lambda *_: self.start_scan("append"),
                     bg=C_BTN, fg=C_TEXT, border=0x5A7062, radius=9, size=14)
        self._mk_btn(page, 224, 360, 184, 42, "拍此产品",
                     lambda *_: self.start_photo(self.selected_manual),
                     bg=C_BTN, fg=C_TEXT, border=0x5A7062, radius=9, size=14)
        self._mk_btn(page, 416, 360, 192, 42, "关联旧照",
                     lambda *_: self._bind_latest_unbound(),
                     bg=C_BTN, fg=C_TEXT, border=0x5A7062, radius=9, size=14)
        self._mk_btn(page, 32, 410, 184, 42, "删除",
                     lambda *_: self._delete_selected(),
                     bg=C_BTN, fg=C_WARN, border=0x7A5641, radius=9, size=14)
        self._mk_btn(page, 224, 410, 384, 42, "语音提问",
                     lambda *_: self.show_page("ask"),
                     bg=C_ACCENT, fg=C_DARK, radius=9, size=15)
        self.d_action_status = self._label(page, 32, 458, "", C_DIM, 576, 13)

        return page

    def _build_rename_overlay(self):
        """全屏命名浮层（screen 顶层，详情页重命名 / 扫描结束命名共用）。"""
        rn = self._plain(lv.obj(self.scr))
        rn.set_pos(OFF, OFF)
        rn.set_size(W, H)
        self._noscroll(rn, "rename")
        _safe(rn.set_style_bg_color, lv.color_hex(C_BG), 0)
        _safe(rn.set_style_bg_opa, 255, 0)
        self.rn_panel = rn
        self.rn_mode = None                 # None / "detail" / "scan"
        self.rn_title = self._topbar(
            rn, "为说明书命名", "",
            back_cb=lambda *_: self._on_rename_cancel())
        self.rn_input = lv.textarea(rn)
        self.rn_input.set_pos(32, 92)
        self.rn_input.set_size(440, 48)
        self.rn_input.set_text("")
        _safe(self.rn_input.set_style_text_color, lv.color_hex(C_TEXT), 0)
        _safe(self.rn_input.set_style_bg_color, lv.color_hex(C_SURFACE), 0)
        _safe(self.rn_input.set_style_bg_opa, 255, 0)
        _safe(self.rn_input.set_style_border_color, lv.color_hex(C_ACCENT), 0)
        self._apply_font(self.rn_input, 16)
        self.rn_mic_btn = self._mk_btn(rn, 480, 92, 128, 48, "🎤 语音输入",
                                       self._on_rn_dictation,
                                       bg=C_BTN, fg=C_TEXT,
                                       border=0x5A7062, radius=9, size=13)
        self.rn_hint = self._label(rn, 32, 150,
                                   "已按说明书内容建议名称，可修改后保存",
                                   C_DIM, 316, 12)
        self.rn_ai_btn = self._mk_btn(rn, 356, 146, 252, 28, "✨ 根据内容智能命名",
                                      self._on_rn_ai_name,
                                      bg=C_BTN, fg=C_ACCENT,
                                      border=0x5A7062, radius=6, size=12)
        cx = 24
        for word in ("说明书", "使用手册", "产品", "型号", "参数", "注意"):
            self._mk_btn(rn, cx, 180, 92, 28, word,
                         self._make_rn_word_cb(word),
                         bg=C_BTN, fg=C_TEXT, border=0x5A7062,
                         radius=6, size=12)
            cx += 100
        self._rn_upper = False
        ky = 216
        for row in KEY_ROWS:
            kx = 10 if len(row) == 10 else 58
            for ch in row:
                self._mk_btn(rn, kx, ky, 50, 30, ch,
                             self._make_rn_key_cb(ch),
                             bg=C_SURFACE, fg=C_TEXT, border=C_LINE,
                             radius=5, size=14)
                kx += 58
            ky += 34
        self.rn_case_btn = self._mk_btn(rn, 10, ky, 70, 32, "大写",
                                        lambda *_: self._on_rn_case(),
                                        bg=C_BTN, fg=C_TEXT,
                                        border=0x5A7062, size=13)
        fx = 88
        for text, w, cb in (("删除", 70, lambda *_: self._rn_backspace()),
                            ("空格", 140, lambda *_: self._rn_type(" ")),
                            ("_-", 70, lambda *_: self._rn_type("_-")),
                            ("清空", 70, lambda *_: self.rn_input.set_text(""))):
            self._mk_btn(rn, fx, ky, w, 32, text, cb,
                         bg=C_BTN, fg=C_TEXT, border=0x5A7062, size=13)
            fx += w + 8
        by = ky + 40
        self.rn_cancel_btn = self._mk_btn(rn, 32, by, 176, 44, "取消",
                                          lambda *_: self._on_rename_cancel(),
                                          bg=C_BTN, fg=C_TEXT,
                                          border=0x5A7062, size=15)
        self.rn_save_btn = self._mk_btn(rn, 220, by, 388, 44, "保存名称",
                                        lambda *_: self._on_rename_save(),
                                        bg=C_ACCENT, fg=C_DARK, size=16)
        self._register_dictation("rename", self.rn_input, self.rn_mic_btn,
                                 self.rn_hint, self.RN_HINT, "🎤 语音输入", 60)

    # ================= 拍摄说明书 / 关联产品照片 =================

    def _page_photo(self, page):
        # 全屏实时预览，原生 640x480 铺满
        self.p_preview_area = self._plain(lv.obj(page))
        self.p_preview_area.set_pos(0, 0)
        self.p_preview_area.set_size(W, H)
        self._noscroll(self.p_preview_area, "preview")
        self.p_preview = _IMG_CLS(self.p_preview_area) if _IMG_CLS else None
        if self.p_preview is not None:
            self.p_preview.set_pos(0, 0)
            self._floating(self.p_preview)

        self.p_title, self.p_status_l, self.p_status_r = self._cam_top(
            page, "拍摄说明书", "将说明书页面放入取景框",
            "等待扫描", lambda *_: self.show_page("home"))

        self._corners(page, 109, 100, 422, 248)
        self.p_hint = self._label(page, 109, 304, "", 0xC3D1C4, 422, 14)

        # .bottom-panel
        self._rect(page, 0, 348, W, 132, 0x04100B, opa=230)
        self.p_meta_l = self._label(page, 24, 360, "当前说明书：", 0xC4D3C7, 400, 14)
        self.p_meta_r = self._label(page, 420, 360, "已扫描 0 页", 0xC4D3C7, 196, 14)
        self.p_shot_btn = self._mk_btn(page, 24, 396, 380, 48, "扫描说明书",
                                       self._on_photo_shot,
                                       bg=C_ACCENT, fg=C_DARK, radius=9, size=15)
        self.p_back_btn = self._mk_btn(page, 416, 396, 200, 48, "结束扫描",
                                       self._on_photo_back,
                                       bg=C_BTN, fg=C_TEXT,
                                       border=0x5A7062, radius=9, size=15)
        for w in (self.p_shot_btn, self.p_back_btn):
            self._floating(w)
        return page

    # ================= 语音问答（MiniCPM-o Harness 形式） =================

    def _page_ask(self, page):
        # 全屏实时预览
        self.a_preview_area = self._plain(lv.obj(page))
        self.a_preview_area.set_pos(0, 0)
        self.a_preview_area.set_size(W, H)
        self._noscroll(self.a_preview_area, "ask_preview")
        self.a_preview = _IMG_CLS(self.a_preview_area) if _IMG_CLS else None
        if self.a_preview is not None:
            self.a_preview.set_pos(0, 0)
            self._floating(self.a_preview)

        _, _, self.a_badge = self._cam_top(
            page, "语音问答", "对准产品，询问你想了解的功能",
            "语音 + 文字", lambda *_: self.show_page("home"))
        self._corners(page, 109, 100, 422, 266)

        # 悬浮回答卡片（默认移出屏幕；有回答/提问状态时拉入）
        self.a_answer_box = self._rect(page, 24, 244, 592, 132, C_ANSWER,
                                       radius=12, border=1, border_color=0x556B5C,
                                       opa=245)
        # 全部作为回答卡片的子控件：隐藏卡片时一起移出屏幕
        self.a_answer_head = self._label(self.a_answer_box, 18, 10, "✳ 助手回答",
                                         C_ACCENT, 450, 14)
        self._mk_btn(self.a_answer_box, 536, 6, 40, 26, "×", self._on_hide_answer,
                     bg=C_ANSWER, fg=0xC4D4C5, border=None, radius=6, size=18)
        self.a_subtitle = self._label(self.a_answer_box, 18, 40, "", C_TEXT, 556, 15)
        self.a_answer_label = self.a_subtitle      # 文字/拍照问答结果写同一区域
        self.a_status_l = self._label(self.a_answer_box, 18, 106, "", C_DIM, 556, 12)
        self.a_answer_box.set_pos(OFF, OFF)
        self._floating(self.a_answer_box)
        self._voice_text = ""

        # .voice-bottom
        self._rect(page, 0, 386, W, 94, 0x04100B, opa=230)
        self._label(page, 24, 394, "按下按钮，开始提问", 0xD0DED2, 280, 14)
        self.a_status_r = self._label(page, 300, 396, "", C_DIM, 140, 12)
        self.a_kb_btn = self._mk_btn(page, 466, 392, 150, 26, "⌨ 文字提问",
                                     self._on_show_text_panel,
                                     bg=C_BTN, fg=C_TEXT,
                                     border=0x5A7062, radius=6, size=12)
        self.a_voice_btn = self._mk_btn(page, 24, 424, 592, 44, "开始语音提问",
                                        self._on_voice_toggle,
                                        bg=C_ACCENT, fg=C_DARK, radius=9, size=16)
        for w in (self.a_voice_btn, self.a_kb_btn):
            self._floating(w)

        # 文字输入浮层（默认移出屏幕；点「文字提问」弹出，复用键盘与 chips）
        kb = self._plain(lv.obj(page))
        kb.set_pos(OFF, OFF)
        kb.set_size(W, H)
        self._noscroll(kb, "ask_kb")
        _safe(kb.set_style_bg_color, lv.color_hex(C_BG), 0)
        _safe(kb.set_style_bg_opa, 255, 0)
        self.a_kb_panel = kb

        self.a_input = lv.textarea(kb)
        self.a_input.set_pos(8, 2)
        self.a_input.set_size(408, 34)
        self.a_input.set_text("")
        self.a_mic_btn = self._mk_btn(kb, 422, 2, 110, 34, "🎤 语音输入",
                                      self._on_ask_dictation,
                                      bg=C_BTN, fg=C_TEXT,
                                      border=0x5A7062, radius=6, size=12)
        self._mk_btn(kb, 536, 2, 96, 34, "返回实时", self._on_hide_text_panel,
                     bg=C_BTN, fg=C_TEXT, border=0x5A7062, size=13)

        cx = 8
        for chip in CHIPS:
            b = self._mk_btn(kb, cx, 40, 122, 26, chip,
                             self._make_chip_cb(chip),
                             bg=C_BTN, fg=C_TEXT, border=0x5A7062,
                             radius=6, size=12)
            self._chip_btns.append(b)
            cx += 126

        ky = 70
        for row in KEY_ROWS:
            kx = 10 if len(row) == 10 else 58
            for ch in row:
                b = self._mk_btn(kb, kx, ky, 50, 30, ch,
                                 self._make_key_cb(ch),
                                 bg=C_SURFACE, fg=C_TEXT, border=C_LINE,
                                 radius=5, size=14)
                self._key_btns.append(b)
                kx += 58
            ky += 34
        fx = 10
        for text, w, cb in (("删除", 70, lambda *_: self._key_backspace()),
                            ("空格", 150, lambda *_: self._key_type(" ")),
                            ("清空", 70, lambda *_: self.a_input.set_text(""))):
            self._mk_btn(kb, fx, ky, w, 32, text, cb,
                         bg=C_BTN, fg=C_TEXT, border=0x5A7062, size=13)
            fx += w + 8

        by = ky + 36
        self._mk_btn(kb, 8, by, 170, 36, "📷 拍照提问", self._on_ask_photo,
                     bg=C_BTN, fg=C_TEXT, border=0x5A7062, size=13)
        self._mk_btn(kb, 490, by, 140, 36, "提问", self._on_ask_text,
                     bg=C_ACCENT, fg=C_DARK, size=15)
        self.a_kb_hint = self._label(kb, 16, by + 50,
                                     self.ASK_KB_HINT, C_DIM, 600, 13)
        self._register_dictation("ask", self.a_input, self.a_mic_btn,
                                 self.a_kb_hint, self.ASK_KB_HINT, "🎤 语音输入", 200)
        return page

    # ================= 页面切换 =================

    def show_page(self, key):
        if key != "ask" and self.service is not None and self.service.voice_running():
            self.service.stop_voice()
        if self.service is not None and self.service.dictation_running():
            self.service.stop_dictation()
        self.current_page = key
        if key != "detail" and hasattr(self, "rn_panel"):
            self.rn_panel.set_pos(OFF, OFF)
        if key != "photo":
            self.photo_manual = ""
            self._shot_pending = None
        for k, page in self.pages.items():
            if k == key:
                page.set_pos(0, 0)
            else:
                page.set_pos(OFF, OFF)
        self._scroll_home(self.scr)
        self._scroll_home(self.pages[key])
        if key == "manuals":
            self.refresh_manuals()
        elif key == "detail":
            self._show_manual_detail(self.selected_manual)
        elif key == "home":
            self.refresh_home()
            if getattr(self, "_last_diag", ""):
                self.h_diag.set_text(self._last_diag)
        elif key == "photo":
            self._update_photo_hints()
        elif key == "ask":
            self._update_ask_hints()

    def _show_answer(self, head="✳ 助手回答", text="", source=""):
        if hasattr(self, "a_answer_box"):
            if not getattr(self, "_answer_shown", False):
                self.a_answer_box.set_pos(24, 244)
                self._answer_shown = True
            self.a_answer_head.set_text(head)
            self.a_status_l.set_text(source)
            self.a_subtitle.set_text(text)

    def _on_hide_answer(self, *_):
        if hasattr(self, "a_answer_box"):
            self.a_answer_box.set_pos(OFF, OFF)
            self._answer_shown = False

    def wants_product_match(self):
        """只有关联产品照片页与语音问答页需要取景自动识别；扫描说明书页不识别。"""
        if not getattr(self, "service", None) or not config.PRODUCT_AUTO_MATCH:
            return False
        if self.current_page == "ask":
            return True
        if self.current_page == "photo" and self.scan_mode not in ("new", "append"):
            return True
        return False

    def _match_hint(self):
        """最近 15 秒内的取景识别结果（过期自动失效）。"""
        if self._match_manual and time.time() - self._match_at <= 15.0:
            return self._match_manual
        self._match_manual = ""
        self._match_photo = ""
        self._match_source = ""
        return ""

    def _apply_product_match(self, res):
        """取景识别到已绑定说明书的产品 → 自动切换当前说明书与关联目标。"""
        import manual_store
        manual = res.get("manual") or ""
        if not manual:
            return
        self._match_manual = manual
        self._match_photo = res.get("photo") or ""
        self._match_source = res.get("source") or ""
        self._match_at = time.time()
        cur = self.selected_manual or manual_store.current_manual()
        changed = manual != cur
        if changed:
            self.selected_manual = manual
            manual_store.set_current_manual(manual)
            if self.current_page == "photo":
                self.photo_manual = manual
            self._dbg("auto switch manual -> %r by %s photo=%s" %
                      (manual, self._match_source, self._match_photo))
        if self.current_page == "ask":
            self._btn_label(self.a_badge, "✓ " + manual[:12])
            self.a_status_r.set_text(("已切：" if changed else "已识别：") + manual[:8])
            if getattr(self, "_answer_shown", False) and self.a_status_l.get_text():
                self.a_status_l.set_text("依据「%s」" % manual[:16])
        elif self.current_page == "photo":
            self._update_photo_hints()

    def _update_ask_hints(self):
        import manual_store
        import qa_engine
        manual = self._match_hint() or self.selected_manual or manual_store.current_manual()
        ok = qa_engine.has_api()
        self.a_status_r.set_text("语音就绪" if ok else "AI 离线")
        _safe(self.a_status_r.set_style_text_color,
              lv.color_hex(C_ACCENT if ok else C_WARN), 0)
        _btn = self._btn_label
        _btn(self.a_badge, ("✓ " + manual[:12]) if self._match_hint() else "语音 + 文字")
        running = bool(self.service and self.service.voice_running())
        _btn(self.a_voice_btn, "⏹ 结束语音问答" if running else "开始语音提问")
        if not running:
            self._on_hide_answer()

    def _on_exit(self, *_):
        if self.service is not None and self.service.voice_running():
            self.service.stop_voice()
        self.keep_running = False
        if self.on_exit:
            self.on_exit()

    # ================= 首页刷新 =================

    def refresh_home(self):
        if self.service is None:
            return
        import manual_store
        import qa_engine
        n_man = len(manual_store.list_manuals())
        n_photo = manual_store.photo_count()
        cur = self.selected_manual or manual_store.current_manual()
        self.h_count.set_text("%02d 本说明书" % n_man)
        self.h_status.set_text("AI 在线 · 就绪" if qa_engine.has_api() else "离线就绪")
        self.h_ai.set_text("%s · 照片 %d 张 · 当前「%s」"
                           % (qa_engine.status_text(), n_photo,
                              cur[:10] if cur else "未选"))
        if self.service.font_ok:
            self.h_font.set_text("中文字体正常")
            _safe(self.h_font.set_style_text_color, lv.color_hex(C_DIM), 0)
        else:
            self.h_font.set_text("中文字体缺失！")
            _safe(self.h_font.set_style_text_color, lv.color_hex(C_WARN), 0)

    # ================= 说明书页 =================

    def refresh_manuals(self):
        if self.service is None:
            return
        import manual_store
        for b in self._list_btns:
            try:
                b.delete()
            except Exception:                      # noqa: BLE001
                pass
        self._list_btns = []
        self._list_rows = []
        items = manual_store.list_manuals()
        if not self.selected_manual or not os.path.isfile(manual_store.manual_path(self.selected_manual)):
            self.selected_manual = manual_store.current_manual()
        self.m_topright.set_text("共 %d 本" % len(items))
        self.m_tag_lb.set_text(self.selected_manual[:12] if self.selected_manual else "暂无说明书")
        y = 0
        for _i, (name, chars, _mt) in enumerate(items[:8]):
            selected = (name == self.selected_manual)
            row = self._button_box(self.m_list_area, 0, y, 576, 66,
                                   0x244038 if selected else C_ROW,
                                   border=C_ACCENT if selected else 0x344A44,
                                   radius=10,
                                   cb=self._make_manual_cb(name))
            self._rect(row, 14, 11, 42, 42, C_ICON_G, radius=9)
            self._label(row, 24, 17, "书", C_ACCENT, 22, 18)
            self._label(row, 70, 8, name[:18], C_TEXT, 440, 16)
            np = len(manual_store.photos_of(name))
            self._label(row, 70, 36, "%d 字 · %s" % (chars,
                        ("关联 %d 张产品照片" % np) if np else "已完成录入"),
                        0xAABCB2, 440, 13)
            mark = self._label(row, 536, 18, "✓" if selected else "›",
                               C_ACCENT if selected else 0xA7BBB0, 28, 20)
            self._list_btns.append(row)
            self._list_rows.append((name, row, mark))
            y += 72
        if not items:
            status = "暂无说明书，请点右上角「扫描新书」或到 PC 管理台导入"
            self.m_detail_label.set_text("← 暂无说明书内容")
        elif self.selected_manual:
            np = len(manual_store.photos_of(self.selected_manual))
            status = "已选：%s · 关联照片 %d 张" % (self.selected_manual[:24], np)
        else:
            status = "点击说明书进入详情页，可续扫、拍产品、关联照片或删除"
        flash = getattr(self, "_flash_status", "")
        self._flash_status = ""
        self._set_status(flash or status)

    def _set_status(self, text):
        """统一操作反馈：详情页底部与列表页底部同步显示。"""
        if hasattr(self, "d_action_status"):
            self.d_action_status.set_text(text)
        if hasattr(self, "m_sel_label"):
            self.m_sel_label.set_text(text)

    def _show_manual_detail(self, name):
        import manual_store
        if not name:
            self.d_title.set_text("未选择说明书")
            self.m_detail_label.set_text("请从说明书列表中选择一本查看内容。")
            self.d_status.set_text("")
            self._set_status("")
            return
        text = manual_store.load_manual(name)
        if len(text) > 1200:
            text = text[:1200] + "\n\n…（共 %d 字，完整内容可在 PC 管理台查看）" % len(text)
        photos = manual_store.photos_of(name)
        if photos:
            text += "\n\n── 关联产品照片 %d 张 ──\n%s%s" % (
                len(photos), "\n".join(photos[:4]),
                "\n…" if len(photos) > 4 else "")
        self.d_title.set_text(name[:18])
        self.m_detail_label.set_text(text or "（空）")
        self._scroll_home(self.d_scroll)
        self.d_status.set_text("已关联产品照片 %d 张 · 点标题改名" % len(photos))
        self._set_status("")

    # ================= 点击标题重命名 =================

    RN_HINT = "可编辑名称 · 最长 60 字"
    ASK_KB_HINT = "提问后回到实时画面，答案显示在回答卡片中。"

    # ================= 语音输入（所有文本框共用） =================

    def _register_dictation(self, target, textarea, btn, hint_label,
                            idle_hint, idle_label, max_len):
        self._dictation_targets[target] = (textarea, btn, hint_label,
                                           idle_hint, idle_label, max_len)

    def _toggle_dictation(self, target):
        """点语音按钮：开始录音 / 停止录音并转写，结果自动填入对应输入框。"""
        svc = self.service
        info = self._dictation_targets.get(target)
        if svc is None or info is None:
            return
        _, btn, hint_label, idle_hint, idle_label, _ = info
        if svc.dictation_running():
            if svc.dictation_target() == target:
                svc.stop_dictation()
                self._btn_label(btn, "识别中…")
                if hint_label is not None:
                    hint_label.set_text("录音结束，正在转写文字…")
            else:
                prev = svc.dictation_target()
                svc.stop_dictation()
                old_info = self._dictation_targets.get(prev)
                if old_info:
                    self._btn_label(old_info[1], old_info[4])
                return
        if svc.start_dictation(target):
            self._btn_label(btn, "⏹ 停止录音")
            if hint_label is not None:
                hint_label.set_text("🎤 正在聆听，说完点停止（最长 8 秒）…")
        else:
            self._btn_label(btn, idle_label)
            if hint_label is not None:
                hint_label.set_text(idle_hint)

    def _on_rn_dictation(self, *_):
        self._toggle_dictation("rename")

    def _on_ask_dictation(self, *_):
        self._toggle_dictation("ask")

    def _open_rename(self, initial, mode, hint=None, original=None):
        """打开命名浮层：mode='detail' 为详情页重命名，'scan' 为扫描结束命名。

        initial 是输入框预填名；original 是磁盘上的原说明书名（扫描模式下
        预填的是内容建议名，与原名不同，必须分开传）。
        """
        self.rn_mode = mode
        self.rn_original = original or initial or ""
        self._rn_ai_busy = False
        self.rn_input.set_text((initial or "")[:60])
        self.rn_hint.set_text(hint or ("已按说明书内容建议名称，可修改后保存"
                                       if mode == "scan" else self.RN_HINT))
        self._btn_label(self.rn_mic_btn, "🎤 语音输入")
        self._btn_label(self.rn_ai_btn, "✨ 根据内容智能命名")
        self._btn_label(self.rn_cancel_btn, "跳过命名" if mode == "scan" else "取消")
        self._btn_label(self.rn_save_btn, "保存并关联产品"
                        if mode == "scan" else "保存名称")
        self.rn_title.set_text("为说明书命名" if mode == "scan" else "重命名说明书")
        self.rn_panel.set_pos(0, 0)

    def _on_rename_open(self, *_):
        if not self.selected_manual:
            self._set_status("请先选择一本说明书")
            return
        self._open_rename(self.selected_manual, "detail", self.RN_HINT)

    def _on_rn_ai_name(self, *_):
        """让模型根据说明书正文生成简短书名（后台线程，失败回退本地规则名）。"""
        import manual_store
        if getattr(self, "_rn_ai_busy", False) or self.service is None:
            return
        manual = (self.rn_original if self.rn_mode == "scan"
                  else self.selected_manual)
        if not manual or not manual_store.load_manual(manual).strip():
            self.rn_hint.set_text("说明书内容为空，无法智能命名")
            return
        self._rn_ai_busy = True
        self._btn_label(self.rn_ai_btn, "命名中…")
        self.rn_hint.set_text("正在阅读说明书内容并生成名称…")
        self.service.submit({"type": "name_suggest", "manual": manual},
                            "name_suggest")

    def _on_rename_cancel(self, *_):
        mode = getattr(self, "rn_mode", None)
        self.rn_panel.set_pos(OFF, OFF)
        self.rn_mode = None
        if mode == "scan":
            self._finish_scan_to_photo()

    def _make_rn_word_cb(self, word):
        def cb(*_):
            self._rn_type(word)
        return cb

    def _make_rn_key_cb(self, ch):
        def cb(*_):
            self._rn_type(ch.upper() if self._rn_upper else ch)
        return cb

    def _on_rn_case(self, *_):
        self._rn_upper = not self._rn_upper
        self._btn_label(self.rn_case_btn, "大写" if self._rn_upper else "小写")

    def _rn_type(self, ch):
        cur = self.rn_input.get_text() or ""
        self.rn_input.set_text((cur + ch)[:60])

    def _rn_backspace(self):
        cur = self.rn_input.get_text() or ""
        self.rn_input.set_text(cur[:-1])

    def _on_rename_save(self, *_):
        import manual_store
        mode = getattr(self, "rn_mode", None)
        old = (self.rn_original if mode == "scan" else self.selected_manual)
        if not old:
            self._on_rename_cancel()
            return
        clean = manual_store.safe_name(self.rn_input.get_text() or "")
        if not clean:
            self.rn_hint.set_text("名称无效（不能为空或含非法字符），请重新输入")
            return
        if clean == old:
            self.rn_panel.set_pos(OFF, OFF)
            self.rn_mode = None
            if mode == "scan":
                self._finish_scan_to_photo()
            else:
                self._set_status("名称未变化")
            return
        target = (manual_store.unique_name(clean) if mode == "scan" else clean)
        if not target:
            self.rn_hint.set_text("名称已存在或无效，请换一个")
            return
        renamed = manual_store.rename_manual(old, target)
        if not renamed:
            self.rn_hint.set_text("重命名失败：名称已存在或无法写入，请换一个")
            return
        self.selected_manual = renamed
        if getattr(self, "service", None) and getattr(self.service, "matcher", None):
            self.service.matcher.note_manual_selected(renamed)
        self.rn_panel.set_pos(OFF, OFF)
        self.rn_mode = None
        if mode == "scan":
            self.scan_manual = renamed
            self._finish_scan_to_photo()
            self._set_status("已命名为「%s」" % renamed[:24])
        else:
            self.refresh_manuals()
            self._show_manual_detail(renamed)
            self._set_status("已重命名为 " + renamed[:24])

    def _make_manual_cb(self, name):
        def cb(*_):
            self._select_manual(name)
            self.show_page("detail")
        return cb

    def _update_manual_selection(self):
        """就地更新列表行高亮与右侧标记，不在点击事件里重建/删除控件。"""
        for name, row, mark in getattr(self, "_list_rows", []):
            sel = (name == self.selected_manual)
            _safe(row.set_style_bg_color, lv.color_hex(0x244038 if sel else C_ROW), 0)
            _safe(row.set_style_border_color, lv.color_hex(C_ACCENT if sel else 0x344A44), 0)
            _safe(mark.set_style_text_color, lv.color_hex(C_ACCENT if sel else 0xA7BBB0), 0)
            mark.set_text("✓" if sel else "›")

    def _select_manual(self, name):
        """选中说明书并同步当前书与自动识别保护期，随后进入详情页。"""
        import manual_store
        self.selected_manual = name
        manual_store.set_current_manual(name)
        if getattr(self, "service", None) and getattr(self.service, "matcher", None):
            self.service.matcher.note_manual_selected(name)
        self._update_manual_selection()
        self.m_tag_lb.set_text(name[:12])

    def _bind_latest_unbound(self):
        """把最近一张未关联的产品照片绑定到当前选中的说明书。"""
        import manual_store
        if not self.selected_manual:
            self._set_status("请先选择一本说明书")
            return
        unbound = manual_store.unbound_photos()
        if not unbound:
            self._set_status("没有待关联的产品照片")
            return
        latest = unbound[0]
        if manual_store.bind_photo(latest, self.selected_manual):
            self._show_manual_detail(self.selected_manual)
            self._set_status("已关联 " + os.path.basename(latest)[:20])
        else:
            self._set_status("关联失败")

    def _delete_selected(self):
        if not self.selected_manual:
            self._set_status("请先选择一本说明书")
            return
        import manual_store
        name = self.selected_manual
        ok = manual_store.delete_manual(name)
        self.selected_manual = ""
        self.m_detail_label.set_text("")
        self._flash_status = ("已删除 " + name) if ok else "删除失败"
        self.show_page("manuals")
        if not ok:
            self._set_status("删除失败")

    # ================= 拍照 / 扫描 / 关联 =================

    def start_scan(self, mode):
        if self.service is None:
            return
        import manual_store
        if mode == "append" and not self.selected_manual:
            self._set_status("续扫描请先在列表中选择一本说明书")
            return
        self.scan_mode = mode
        self.scan_pages = 0
        self.associate_mode = False
        self.scan_manual = (self.selected_manual if mode == "append"
                            else manual_store.new_scan_name())
        self.photo_manual = ""
        self.show_page("photo")

    def start_photo(self, manual=None):
        """进入产品拍摄，并锁定要关联的说明书（默认当前说明书）。"""
        if self.service is None:
            return
        import manual_store
        self.scan_mode = None
        self.scan_pages = 0
        self.associate_mode = True
        self.photo_manual = (manual or self.selected_manual
                             or manual_store.current_manual())
        self.show_page("photo")

    def _on_photo_back(self, *_):
        """扫描模式：结束扫描 → 关联产品照片；关联模式：完成关联 → 首页。"""
        if self.associate_mode:
            self.associate_mode = False
            self.scan_mode = None
            self.scan_pages = 0
            self.show_page("home")
            return
        if self.scan_mode in ("new", "append") and self.scan_pages > 0:
            # 扫描完成 → 根据内容建议书名（可手动修改/AI 命名）→ 关联产品照片
            import manual_store
            text = manual_store.load_manual(self.scan_manual)
            suggested = manual_store.unique_name(
                manual_store.suggest_manual_name(text, self.scan_manual))
            name = suggested or self.scan_manual
            hint = ("已按说明书内容建议名称，可修改后保存"
                    if name != self.scan_manual else
                    "未提取到标题，可手动命名或点「智能命名」")
            self.scan_mode = None
            self.scan_pages = 0
            self.associate_mode = False
            self._open_rename(name, "scan", hint, original=self.scan_manual)
            return
        self.scan_mode = None
        self.scan_pages = 0
        self.show_page("manuals")

    def _finish_scan_to_photo(self):
        """命名完成后进入关联产品照片页（沿用扫描时锁定的说明书）。"""
        self.photo_manual = self.scan_manual
        self.selected_manual = self.scan_manual
        self.scan_mode = None
        self.scan_pages = 0
        self.associate_mode = True
        self.show_page("photo")

    def _update_photo_hints(self):
        """刷新拍照页悬浮 UI：标题/副标题/徽标/取景提示/底部按钮。"""
        if self._shot_pending is not None:
            return                         # 保留「✓ 再点确认保存」提示
        ai_ok = None
        if self.service is not None:
            import qa_engine
            ai_ok = qa_engine.has_api()

        if self.scan_mode in ("new", "append"):
            self.p_title.set_text("拍摄说明书")
            self.p_status_l.set_text("将说明书页面放入取景框")
            self._btn_label(self.p_status_r, "等待扫描" if not getattr(self, "scan_pages", 0)
                            else "已扫描 %d 页" % getattr(self, "scan_pages", 0))
            self.p_meta_l.set_text("当前说明书：" + self.scan_manual[:18])
            self.p_meta_r.set_text("已扫描 %d 页" % getattr(self, "scan_pages", 0))
            self._btn_label(self.p_shot_btn, "扫描说明书")
            self._btn_label(self.p_back_btn, "结束扫描")
            self.p_hint.set_text("页面置于取景框内拍摄" if ai_ok
                                 else "AI 离线 · 无法识别文字")
        else:
            import manual_store
            matched = self._match_hint()
            manual = (matched or self.photo_manual or self.selected_manual
                      or manual_store.current_manual())
            self.p_title.set_text("关联产品照片")
            self.p_status_l.set_text("扫描完成，将对应产品放入取景框"
                                     if self.associate_mode else "对准产品并拍摄照片")
            self._btn_label(self.p_status_r,
                            "✓ 已识别产品" if matched else "等待拍摄")
            self.p_meta_l.set_text(("自动关联：" if matched else "关联说明书：")
                                   + (manual[:18] if manual else "未关联"))
            self.p_meta_r.set_text("用于后续识别产品")
            self._btn_label(self.p_shot_btn, "拍摄产品照片")
            self._btn_label(self.p_back_btn, "完成关联")
            self.p_hint.set_text(("✓ 取景识别「%s」，已切换对应说明书" % manual[:16])
                                 if matched else
                                 ("对准产品并拍摄照片" if ai_ok
                                  else "AI 离线 · 仅保存照片与关联"))

    def _on_photo_shot(self, *_):
        if self.service is None:
            return
        cam = self.service.camera
        # 可选拍照确认（默认关闭，保持「拍完直接保存」；api_config.json 可开 confirm_shot）
        if config.CONFIRM_SHOT:
            if self._shot_pending is None:
                self._shot_pending = "scan" if self.scan_mode in ("new", "append") else "photo"
                self._btn_label(self.p_shot_btn, "✓ 再点确认保存")
                self.p_hint.set_text("已取景，再点一次确认保存（切页取消）")
                return
            self._shot_pending = None
            self._update_photo_hints()
        if self.scan_mode in ("new", "append"):
            # 单次拍照上传：拍完即释放摄像头，避免云端 OCR 期间与预览抢占 AX_POOL
            path = cam.capture_tmp("scan.jpg", close_after=True)
            if not path:
                cam.resume()
                self.p_hint.set_text("拍照失败：" + (cam.err or "摄像头不可用"))
                return
            score = getattr(cam, "last_sharpness", 0.0)
            now = time.time()
            # 本地清晰度过滤，减少无效云端 OCR；连续两次低分放行一次，避免死循环
            if (config.OCR_MIN_SHARPNESS > 0 and score < config.OCR_MIN_SHARPNESS
                    and now - self._last_blur_reject >= 15.0):
                self._last_blur_reject = now
                cam.resume()
                self.p_hint.set_text("画面偏模糊(%.0f)，调焦重拍；再拍一次将强制识别" % score)
                self._dbg("ocr blur reject score=%.1f" % score)
                return
            self.p_hint.set_text("已拍摄，释放摄像头并识别中…")
            self.service.submit({"type": "ocr", "img": path,
                                 "manual": self.scan_manual}, "ocr")
        else:
            import manual_store
            path = cam.capture_photo()
            if not path:
                self.p_hint.set_text("拍照失败：" + (cam.err or "摄像头不可用"))
                return
            manual = (self.photo_manual or self.selected_manual
                      or manual_store.current_manual())
            if manual and manual_store.bind_photo(path, manual):
                self.selected_manual = manual
                self._btn_label(self.p_status_r, "已拍摄")
                self.p_hint.set_text("✓ 已保存并关联「%s」" % manual[:18])
            else:
                self._btn_label(self.p_status_r, "已拍摄")
                self.p_hint.set_text("已保存：" + os.path.basename(path) + "（未关联说明书）")

    def set_preview_frame(self, w, h, buf):
        """用原始 BGRA 像素刷新预览（maix_lvgl 无 JPEG 解码器，只能喂原始数据）。"""
        target = (self.p_preview if self.current_page == "photo"
                  else self.a_preview if self.current_page == "ask" else None)
        if target is None:
            return
        cf = getattr(lv.COLOR_FORMAT, "BGRA8888", None) \
            or getattr(lv.COLOR_FORMAT, "ARGB8888", None) \
            if getattr(lv, "COLOR_FORMAT", None) is not None else None
        if cf is None:
            return
        dsc = None
        try:
            dsc = lv.image_dsc_t()
            dsc.header.cf = cf
            dsc.header.w = w
            dsc.header.h = h
            try:
                dsc.header.stride = w * 4
            except Exception:                  # noqa: BLE001
                pass
            dsc.data = buf
        except Exception:                      # noqa: BLE001
            dsc = None
        if dsc is None:
            try:
                dsc = lv.image_dsc_t({"header": {"cf": cf, "w": w, "h": h,
                                                 "stride": w * 4},
                                      "data": buf})
            except Exception as e:             # noqa: BLE001
                self._dbg("preview dsc fail: %s" % e)
                return
        # 保活：buf 与 dsc 都必须活到下一帧，否则 C 渲染线程读到已释放内存
        self._preview_buf = buf
        self._preview_dsc = dsc
        try:
            target.set_src(dsc)
            if not getattr(self, "_pv_ok", False):
                self._pv_ok = True
                self._dbg("preview raw dsc OK %dx%d" % (w, h))
        except Exception as e:                 # noqa: BLE001
            self._dbg("preview set_src fail: %s" % e)

    # ================= 首页诊断与 Key =================

    def _on_diag(self, *_):
        if self.service is None:
            return
        self._last_diag = "自检中…（查询 /v1/models 与设备信息）"
        self.h_diag.set_text(self._last_diag)
        self.service.submit({"type": "diag"}, "diag")

    def _on_clear_key(self, *_):
        """清除个人 Key：二次点击确认，避免误删导致 AI 离线。"""
        if self.service is None or not hasattr(self, "_clear_key_btn"):
            return
        now = time.time()
        if now > self._key_confirm_at:
            self._key_confirm_at = now + 3.0
            self._btn_label(self._clear_key_btn, "⚠ 再点确认清除")
            self.h_diag.set_text("3 秒内再点一次确认清除 api_key.txt")
            return
        self._key_confirm_at = 0.0
        self._btn_label(self._clear_key_btn, "清除 API Key")
        self.service.clear_key()

    # ================= 实时语音问答 =================

    def _on_voice_toggle(self, *_):
        if self.service is None:
            return
        if self.service.voice_running():
            self.service.stop_voice()
            self._btn_label(self.a_voice_btn, "开始语音提问")
            self.a_status_r.set_text("语音已结束")
            return
        import manual_store
        manual = self.selected_manual or manual_store.current_manual()
        self._voice_text = ""
        self._voice_dirty = False
        self.a_kb_panel.set_pos(OFF, OFF)
        self._show_answer("✳ 连接中…",
                          "正在连接 MiniCPM-o 实时语音…\n关联「%s」"
                          % (manual[:16] if manual else "无说明书"),
                          "对准产品，直接开口提问")
        if self.service.start_voice(manual):
            self._btn_label(self.a_voice_btn, "⏹ 结束语音问答")

    def _on_show_text_panel(self, *_):
        if self.service is not None and self.service.voice_running():
            self.service.stop_voice()
            self._btn_label(self.a_voice_btn, "开始语音提问")
        self._btn_label(self.a_mic_btn, "🎤 语音输入")
        self.a_kb_hint.set_text(self.ASK_KB_HINT)
        self.a_kb_panel.set_pos(0, 0)
        self._scroll_home(self.a_kb_panel)

    def _on_hide_text_panel(self, *_):
        self.a_kb_panel.set_pos(OFF, OFF)

    def apply_voice_event(self, ev):
        """主线程消费实时语音后台事件（只更新控件）。"""
        kind = ev.get("type")
        if kind == "status":
            self.a_status_r.set_text(ev.get("text", "")[:14])
        elif kind == "text":
            self._voice_text = (self._voice_text + ev.get("text", ""))[-260:]
            self._voice_dirty = True
            src = ""
            try:
                src = self.a_status_l.get_text() or ""
            except Exception:                  # noqa: BLE001
                pass
            self._show_answer("✳ 助手回答", "助手：" + self._voice_text, src)
        elif kind == "error":
            self._show_answer("✳ 语音异常", "✗ " + ev.get("text", "实时语音出错"), "")
            self.a_status_r.set_text("语音异常")
        elif kind == "closed":
            self._btn_label(self.a_voice_btn, "开始语音提问")

    # ================= 文字 / 拍照问答 =================

    def _make_chip_cb(self, chip):
        def cb(*_):
            self.a_input.set_text(chip)
            self._on_ask_text()
        return cb

    def _make_key_cb(self, ch):
        def cb(*_):
            self._key_type(ch)
        return cb

    def _key_type(self, ch):
        self.a_input.set_text((self.a_input.get_text() or "") + ch)

    def _key_backspace(self):
        cur = self.a_input.get_text() or ""
        self.a_input.set_text(cur[:-1])

    def _on_ask_text(self, *_):
        q = (self.a_input.get_text() or "").strip()
        if not q:
            self._show_answer("✳ 提示", "请先输入问题", "")
            return
        if self.service is None:
            return
        import manual_store
        self._on_hide_text_panel()
        manual = self.selected_manual or manual_store.current_manual()
        self._show_answer("✳ 检索中…",
                          ("检索「%s」中…" % manual[:16])
                          if manual else "检索全部说明书中…", "")
        self.service.submit({"type": "ask", "q": q, "manual": manual}, "ask")

    def _on_ask_photo(self, *_):
        q = (self.a_input.get_text() or "").strip() or "这是什么产品？它有什么功能？怎么使用？"
        if self.service is None:
            return
        import manual_store
        self._on_hide_text_panel()
        manual = self.selected_manual or manual_store.current_manual()
        self._show_answer("✳ 检索中…", "拍摄产品并查对应说明书…", "")
        self.service.submit({"type": "ask_photo", "q": q, "manual": manual}, "ask_photo")

    # ================= 后台结果应用 =================

    def apply_result(self, res):
        kind = res.get("type")
        if kind == "ocr":
            if res.get("ok"):
                if self.scan_mode == "new":
                    # 新建成功 → 自动转为续扫模式，并设为当前说明书便于关联产品照片
                    self.selected_manual = res.get("manual", "")
                    self.photo_manual = self.selected_manual
                    self.scan_mode = "append"
                self.scan_pages = getattr(self, "scan_pages", 0) + 1
                self._btn_label(self.p_status_r, "已扫描 %d 页" % self.scan_pages)
                self.p_meta_r.set_text("已扫描 %d 页" % self.scan_pages)
                self.p_hint.set_text("✓ 已识别并存入「%s」（已录 %d 页）。"
                                     "可继续拍下一页；完成按「结束扫描」"
                                     % (res.get("manual", ""), self.scan_pages))
            else:
                msg = res.get("text", "识别失败")
                if self.scan_mode == "append":
                    msg += "\n（「%s」未存入，可直接再拍）" % self.scan_manual
                elif self.scan_mode == "new":
                    msg += "\n（新说明书「%s」未创建，可直接再拍）" % self.scan_manual
                self.p_hint.set_text("✗ " + msg)
        elif kind == "ask":
            text = res.get("text", "")
            srcs = res.get("sources") or []
            if srcs:
                text += "\n\n—— 依据：" + "、".join(srcs[:3])
            elif res.get("manual"):
                text += "\n\n（已检索对应说明书「%s」，未找到相关内容）" % res["manual"]
            self._show_answer("✳ 助手回答", text,
                              ("依据「%s」" % res["manual"][:16]) if res.get("manual") else "")
        elif kind == "name_suggest":
            self._rn_ai_busy = False
            if hasattr(self, "rn_ai_btn"):
                self._btn_label(self.rn_ai_btn, "✨ 根据内容智能命名")
            if getattr(self, "rn_mode", None):
                name = res.get("name") or ""
                if name:
                    self.rn_input.set_text(name[:60])
                    self.rn_hint.set_text((res.get("text") or "已生成名称")[:36])
        elif kind == "diag":
            self._last_diag = res.get("text", "")
            if hasattr(self, "h_diag"):
                self.h_diag.set_text(self._last_diag.split("\n")[0][:56])
        elif kind == "product_match":
            self._apply_product_match(res)
        elif kind == "key_clear":
            self._last_diag = res.get("text", "")
            if hasattr(self, "h_diag"):
                self.h_diag.set_text(self._last_diag.split("\n")[0][:56])
            self.refresh_home()
        elif kind == "dictation":
            target = res.get("target", "")
            info = self._dictation_targets.get(target)
            if info is None:
                return
            textarea, btn, hint_label, idle_hint, idle_label, max_len = info
            self._btn_label(btn, idle_label)
            msg = (res.get("text") or "").strip()
            if res.get("ok") and msg:
                cur = (textarea.get_text() or "").strip()
                merged = (cur + msg) if cur else msg
                textarea.set_text(merged[:max_len])
                if hint_label is not None:
                    hint_label.set_text("✓ 已语音输入：" + msg[:36])
            else:
                tip = msg or "语音输入失败，请重试"
                if hint_label is not None:
                    hint_label.set_text("✗ " + tip[:48])
                self._set_status("✗ " + tip[:48])

    def tick(self):
        if getattr(self, "_voice_dirty", False):
            self._voice_dirty = False
            if hasattr(self, "a_subtitle"):
                self.a_subtitle.set_text("助手：" + self._voice_text)
        if HAS_MAIX:
            lv.timer_handler()

    def close(self):
        try:
            lv.deinit()
        except Exception:                          # noqa: BLE001
            pass
