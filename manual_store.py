"""说明书库：扫描文本的保存、电子说明书导入、说明书↔产品照片绑定、关键词检索。

- manuals/ 下每个 .txt 是一本说明书；扫描 OCR 结果按页追加。
- photos/ 下 .jpg 为产品照片；links.json 记录照片→说明书的绑定与当前说明书。
- 检索：把说明书按段落切成 ~CHUNK_SIZE 的片段，用查询词（英文整词 + 中文二元组）
  做加权匹配，返回最相关的 topk 片段；可限定在某本说明书内检索。
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.parse

import config

LINKS_PATH = os.path.join(config.APP_DIR, "links.json")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_IMAGE_BYTES = 3 * 1024 * 1024
_MD_IMG = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MANUAL_IMG_URL = re.compile(r"(/manual_image/)([^)\s]+)")
_IMG_LOCK = threading.Lock()

# 存储布局：
#   photos/<说明书名>/<照片>.jpg  已绑定到该说明书的产品照片（项目文件夹）
#   photos/<照片>.jpg             未绑定/新拍的产品照片（根目录）
#   manual_images/<说明书名>/<图> 该说明书 Markdown 正文引用的配图
#   manual_images/<图>            尚未归类/旧版散图（打开管理台会自动整理）


def ensure_dirs():
    os.makedirs(config.MANUAL_DIR, exist_ok=True)
    os.makedirs(config.PHOTO_DIR, exist_ok=True)
    os.makedirs(config.IMAGE_DIR, exist_ok=True)


# ---------------- 说明书 ↔ 产品照片绑定 ----------------

def load_links():
    """返回 {"photos": {jpg文件名: 说明书名}, "current": 当前说明书名}。"""
    try:
        with open(LINKS_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            if not isinstance(d.get("photos"), dict):
                d["photos"] = {}
            d.setdefault("current", "")
            return d
    except (OSError, ValueError):
        pass
    return {"photos": {}, "current": ""}


def save_links(data):
    ensure_dirs()
    tmp = LINKS_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, LINKS_PATH)
        return True
    except OSError:
        return False


def current_manual():
    """当前说明书：links.json 记录优先，失效时回退最近一本，全空返回 ''。"""
    name = load_links().get("current", "")
    if name and os.path.isfile(manual_path(name)):
        return name
    items = list_manuals()
    return items[0][0] if items else ""


def set_current_manual(name):
    d = load_links()
    d["current"] = name or ""
    save_links(d)


def _photo_entries():
    """遍历 photos/ 根目录与一级项目子目录，返回 [(文件名, 完整路径, 项目目录名)]。"""
    ensure_dirs()
    out = []
    root = config.PHOTO_DIR
    try:
        entries = list(os.scandir(root))
    except OSError:
        return out
    for e in entries:
        try:
            if e.is_file() and e.name.lower().endswith(".jpg"):
                out.append((e.name, e.path, ""))
            elif e.is_dir() and not e.name.startswith("."):
                for sub in os.scandir(e.path):
                    if sub.is_file() and sub.name.lower().endswith(".jpg"):
                        out.append((sub.name, sub.path, e.name))
        except OSError:
            continue
    return out


def photo_path(name):
    """按文件名（或 photos 下相对路径）定位照片，返回完整路径；找不到返回 ''。"""
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or ".." in raw or "\x00" in raw:
        return ""
    base = os.path.basename(raw)
    if not base.lower().endswith(".jpg"):
        return ""
    root = os.path.realpath(config.PHOTO_DIR)
    # 允许传 photos/<项目>/<文件> 形式
    parts = [p for p in raw.strip("/").split("/") if p]
    if len(parts) >= 2 and not raw.startswith("/"):
        p = os.path.realpath(os.path.join(root, *parts))
        if (p.startswith(root + os.sep) and os.path.isfile(p) and
                p.lower().endswith(".jpg")):
            return p
    p = os.path.join(root, base)
    if os.path.isfile(p):
        return p
    try:
        for e in os.scandir(root):
            if e.is_dir() and not e.name.startswith("."):
                q = os.path.join(e.path, base)
                if os.path.isfile(q):
                    return q
    except OSError:
        pass
    return ""


def photo_project_dir(manual):
    """说明书对应的照片项目文件夹（photos/<说明书名>），非法名回退根目录。"""
    clean = safe_name(manual)
    return os.path.join(config.PHOTO_DIR, clean) if clean else config.PHOTO_DIR


def bind_photo(path, manual):
    """把产品照片绑定到说明书，并把照片移入 photos/<说明书名>/ 项目文件夹。"""
    if not path or not manual or not os.path.isfile(manual_path(manual)):
        return False
    src = photo_path(path)
    if not src and os.path.isfile(str(path)) and str(path).lower().endswith(".jpg"):
        src = str(path)
    if not src or not os.path.isfile(src):
        return False
    old_fn = os.path.basename(src)
    fn = old_fn
    dst_dir = photo_project_dir(manual)
    dst = os.path.join(dst_dir, fn)
    try:
        if os.path.realpath(src) != os.path.realpath(dst):
            os.makedirs(dst_dir, exist_ok=True)
            if os.path.exists(dst):
                stem, ext = os.path.splitext(fn)
                fn = "%s_%d%s" % (stem[:40], int(time.time() * 1000) % 1000000, ext)
                dst = os.path.join(dst_dir, fn)
            os.replace(src, dst)
    except OSError:
        pass
    d = load_links()
    if old_fn != fn and old_fn in d["photos"]:
        del d["photos"][old_fn]
    d["photos"][fn] = manual
    d["current"] = manual
    save_links(d)
    return True


def photo_manual(path):
    """查询某张照片绑定的说明书名，未绑定返回 ''。"""
    if not path:
        return ""
    return load_links()["photos"].get(os.path.basename(str(path)), "")


def photos_of(manual):
    """返回某本说明书关联的照片文件名列表（按时间倒序）。"""
    if not manual:
        return []
    bound = load_links()["photos"]
    names = [fn for fn, m in bound.items() if m == manual]

    def _mt(fn):
        p = photo_path(fn)
        return os.path.getmtime(p) if p else 0

    names.sort(key=_mt, reverse=True)
    return names


def unbound_photos():
    """返回尚未绑定说明书的照片完整路径列表（按时间倒序）。"""
    bound = load_links()["photos"]
    out = [p for fn, p, _proj in _photo_entries() if fn not in bound]
    out.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return out


def photo_count():
    return len(_photo_entries())


def delete_photo(path_or_name):
    """删除一张产品照片并清理其说明书绑定；成功返回 True。"""
    p = photo_path(path_or_name)
    if not p:
        return False
    try:
        os.remove(p)
    except OSError:
        return False
    fn = os.path.basename(p)
    d = load_links()
    if fn in d["photos"]:
        del d["photos"][fn]
        save_links(d)
    parent = os.path.dirname(p)
    if os.path.realpath(parent) != os.path.realpath(config.PHOTO_DIR):
        try:
            os.rmdir(parent)          # 项目文件夹为空时顺手清理
        except OSError:
            pass
    return True


def organize_photos():
    """把已绑定但散落在 photos/ 根目录的照片移入各自说明书文件夹。返回移动数。"""
    moved = 0
    d = load_links()
    for fn, manual in list(d["photos"].items()):
        if not manual or not os.path.isfile(manual_path(manual)):
            continue
        p = photo_path(fn)
        if not p:
            continue
        dst_dir = photo_project_dir(manual)
        if os.path.realpath(os.path.dirname(p)) == os.path.realpath(dst_dir):
            continue
        try:
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, fn)
            if os.path.exists(dst):
                continue
            os.replace(p, dst)
            moved += 1
        except OSError:
            continue
    return moved


MAX_PHOTO_BYTES = 8 * 1024 * 1024
PHOTO_MAX_SIDE = 1600


def safe_photo_name(raw):
    """从上传文件名生成合法 .jpg 照片名（不含路径）；空名退回时间戳名。"""
    s = str(raw or "").strip().replace("\\", "/")
    base = os.path.basename(s)
    stem = os.path.splitext(base)[0]
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem)
    stem = re.sub(r"\s+", "_", stem).strip("._")
    if not stem:
        stem = "产品_" + time.strftime("%Y%m%d_%H%M%S")
    if len(stem) > 48:
        stem = stem[:48].rstrip("._") or "产品"
    return stem + ".jpg"


def _to_jpeg(data):
    """把常见图片（jpg/png/webp/bmp/gif）转为 JPEG，修正 EXIF 方向并限制最长边。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return b""
    if len(data) > MAX_PHOTO_BYTES:
        return b""
    try:
        import io
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(bytes(data))) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA") or (
                    im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            im.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=88, optimize=True)
            return buf.getvalue()
    except Exception:                        # noqa: BLE001
        return b""


def save_photo(data, manual="", name=""):
    """保存导入的产品照片（统一转 JPEG），返回保存后的文件名；失败返回 ''。

    manual 为空保存到 photos/ 根目录（未绑定）；manual 指向已有说明书时
    直接存入 photos/<说明书名>/ 并写入绑定关系与当前说明书。
    """
    jpg = _to_jpeg(data)
    if not jpg:
        return ""
    ensure_dirs()
    target = safe_name(manual) if manual else ""
    if manual and (not target or not os.path.isfile(manual_path(target))):
        return ""
    dst_dir = photo_project_dir(target) if target else config.PHOTO_DIR
    try:
        os.makedirs(dst_dir, exist_ok=True)
    except OSError:
        return ""
    clean = safe_photo_name(name)
    stem, ext = os.path.splitext(clean)
    fn = clean
    i = 2
    while photo_path(fn):
        fn = "%s_%d%s" % (stem[:44], i, ext)
        i += 1
        if i > 999:
            return ""
    try:
        with open(os.path.join(dst_dir, fn), "wb") as f:
            f.write(jpg)
    except OSError:
        return ""
    if target:
        d = load_links()
        d["photos"][fn] = target
        d["current"] = target
        save_links(d)
    return fn


def manual_path(name):
    return os.path.join(config.MANUAL_DIR, name + ".txt")


def list_manuals():
    """返回 [(名称, 字符数, 修改时间戳)]，按修改时间倒序。"""
    ensure_dirs()
    out = []
    for fn in os.listdir(config.MANUAL_DIR):
        if not fn.lower().endswith(".txt"):
            continue
        p = os.path.join(config.MANUAL_DIR, fn)
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                n = len(f.read())
            out.append((fn[:-4], n, os.path.getmtime(p)))
        except OSError:
            continue
    out.sort(key=lambda x: -x[2])
    return out


def load_manual(name):
    try:
        with open(manual_path(name), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def append_text(name, text, tag=None):
    """向指定说明书追加文本。tag 如 '[扫描页 2026-12-18 19:00]'。"""
    ensure_dirs()
    stamp = tag or "[扫描页 %s]" % time.strftime("%Y-%m-%d %H:%M")
    with open(manual_path(name), "a", encoding="utf-8") as f:
        f.write("\n\n" + stamp + "\n" + text.strip() + "\n")


def new_scan_name():
    return "扫描_" + time.strftime("%Y%m%d_%H%M")


# ---------------- 根据说明书内容自动命名 ----------------

_TITLE_KW = ("使用说明书", "用户手册", "操作手册", "产品说明书", "安装手册",
             "使用说明", "操作指南", "安装指南", "用户指南", "产品规格书",
             "说明书", "手册", "指南")
_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Z]{1,6}-?\d{2,5}[A-Z]{0,3}|"
    r"[A-Za-z]{1,5}\d{2,4}[A-Z]{0,2})(?![A-Za-z0-9])")
_NOISE_LINE = re.compile(
    r"^(?:第?\s*\d+\s*页|page\s*\d+|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
    r"[-—=_*·\s\d/]+|目录|contents|目次)$", re.I)
_COMMON_WORDS = {"USB", "HDMI", "LCD", "LED", "APP", "PDF", "AAA", "WIFI",
                 "ISBN", "CE", "ROHS", "V1", "V2", "V3"}
_TAIL_KW = re.compile(r"(?:使用说明书|用户手册|操作手册|产品说明书|安装手册|"
                      r"使用说明|操作指南|安装指南|用户指南|产品规格书|"
                      r"说明书|手册|指南)\s*$")


def unique_name(name):
    """若名称已存在，追加 _2/_3 直到不冲突；返回 safe_name 清洗后的名称。"""
    clean = safe_name(name)
    if not clean:
        return ""
    if not os.path.isfile(manual_path(clean)):
        return clean
    for i in range(2, 100):
        cand = "%s_%d" % (clean[:56], i)
        if not os.path.isfile(manual_path(cand)):
            return cand
    return ""


def _clean_line(line):
    s = re.sub(r"\s+", " ", str(line or "")).strip(" \t-—=_*·|：:、.,，。")
    return s


def _find_model(text):
    for m in _MODEL_RE.finditer(text[:4000]):
        code = m.group(1)
        if code.upper() in _COMMON_WORDS or len(code) < 3:
            continue
        if re.fullmatch(r"\d+", code):
            continue
        return code
    return ""


def suggest_manual_name(text, fallback=None):
    """从扫描/导入的说明书文本提取一个可读书名，失败返回 fallback。

    优先取含「说明书/手册/指南」的标题行，再结合型号；全部失败时回退
    「扫描_时间」这类默认名。纯本地规则，离线可用。
    """
    fallback = fallback or new_scan_name()
    if not text:
        return safe_name(fallback) or fallback
    lines = [_clean_line(x) for x in text.replace("\r\n", "\n").split("\n")[:60]]
    lines = [x for x in lines if x and not _NOISE_LINE.match(x)]

    # 1) 标题行：含「说明书/手册/指南」的最短行（通常是封面标题）
    titled = [x for x in lines[:40] if any(k in x for k in _TITLE_KW)]
    titled.sort(key=lambda x: (len(x) > 36, len(x)))
    raw = titled[0] if titled else ""
    # 2) 无标题词时取前几行里长度合适的首个有效行
    if not raw:
        for x in lines[:8]:
            if 3 <= len(x) <= 30 and not x.startswith("["):
                raw = x
                break
    model = _find_model("\n".join(lines[:35]))
    if not model:
        model = _find_model(text)

    if raw:
        has_title = any(k in raw for k in _TITLE_KW)
        # 封面标题本身已是完整书名时保留原词（如「XXX 使用说明书」）
        subject = raw if has_title else _TAIL_KW.sub("", raw).strip(
            " -—=_*·|：:、.,，。")
        if len(subject) > 32:
            subject = subject[:32]
        if model and model.lower() not in subject.lower():
            if has_title:
                base = "%s %s" % (model, subject)
            else:
                base = ("%s %s" % (model, subject)
                        if re.search(r"[\u4e00-\u9fff]", subject)
                        else "%s %s" % (subject, model))
        else:
            base = subject
        if not any(k in base for k in _TITLE_KW):
            base = base + " 说明书"
        name = safe_name(base)
        if name and len(name) >= 3:
            return name
    if model:
        return safe_name("%s 说明书" % model) or safe_name(fallback)
    return safe_name(fallback) or fallback


def delete_manual(name):
    try:
        os.remove(manual_path(name))
    except OSError:
        return False
    # 同步清理该说明书的照片绑定与当前选择
    d = load_links()
    for fn in [fn for fn, m in d["photos"].items() if m == name]:
        del d["photos"][fn]
    if d.get("current") == name:
        d["current"] = ""
    save_links(d)
    return True


def import_file(src):
    """导入电子说明书（.txt/.md），返回新说明书名称；失败返回 None。"""
    if not src or not os.path.isfile(src):
        return None
    base = os.path.splitext(os.path.basename(src))[0]
    name = re.sub(r"[\\/:*?\"<>|\s]", "_", base) or "导入_" + time.strftime("%Y%m%d_%H%M")
    ensure_dirs()
    dst = manual_path(name)
    if os.path.exists(dst):
        name = name + "_" + time.strftime("%H%M%S")
        dst = manual_path(name)
    shutil.copy2(src, dst)
    return name


# ---------------- 网页管理台接口 ----------------

def safe_name(raw):
    """清洗说明书名称，禁止路径分隔符与穿越片段；返回 '' 表示非法。"""
    s = str(raw or "").strip()
    for ext in (".txt", ".md"):
        if s.lower().endswith(ext):
            s = s[:-len(ext)]
            break
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s).strip().strip(".").strip()
    if not s or s in (".", "..") or ".." in s or len(s) > 60:
        return ""
    return s


def import_text(name, text, append=False):
    """从字符串新建/覆盖/追加说明书，返回清洗后的名称；非法名称抛 ValueError。"""
    clean = safe_name(name)
    if not clean:
        raise ValueError("说明书名称不合法（勿含 / \\ .. 等字符，最多 60 字）")
    ensure_dirs()
    dst = manual_path(clean)
    mode = "a" if append else "w"
    with open(dst, mode, encoding="utf-8") as f:
        if append:
            f.write("\n\n[网页导入 %s]\n%s\n" % (time.strftime("%Y-%m-%d %H:%M"),
                                               (text or "").strip()))
        else:
            f.write((text or "").replace("\r\n", "\n").strip() + "\n")
    return clean


def _merge_project_files(root, old_dir, new_dir):
    """合并 root/<old_dir> 到 root/<new_dir>，返回 {原文件名: 改名后文件名}。"""
    if not old_dir or not new_dir or old_dir == new_dir:
        return {}
    src = os.path.join(root, old_dir)
    dst = os.path.join(root, new_dir)
    if not os.path.isdir(src):
        return {}
    try:
        os.makedirs(dst, exist_ok=True)
    except OSError:
        return {}
    renamed = {}
    for fn in os.listdir(src):
        sp = os.path.join(src, fn)
        if not os.path.isfile(sp):
            continue
        dp = os.path.join(dst, fn)
        try:
            if not os.path.exists(dp):
                os.replace(sp, dp)
                continue
            with open(sp, "rb") as a, open(dp, "rb") as b:
                same = a.read() == b.read()
            if same:
                os.remove(sp)
                continue
            stem, ext = os.path.splitext(fn)
            nfn = "%s_%d%s" % (stem[:40], int(time.time() * 1000) % 1000000, ext)
            os.replace(sp, os.path.join(dst, nfn))
            renamed[fn] = nfn
        except OSError:
            continue
    try:
        os.rmdir(src)
    except OSError:
        pass
    return renamed


def _rewrite_project_links(text, old, new, renamed):
    """把正文 /manual_image/<old>/<fn> 链接改写为 <new>/<new_fn>。"""
    if not text or not old or not new:
        return text

    def _sub(m):
        rel = urllib.parse.unquote(m.group(2).replace("\\", "/")).strip("/")
        parts = rel.split("/")
        if len(parts) == 2 and parts[0] == old:
            fn = renamed.get(parts[1], parts[1]) if renamed else parts[1]
            return "/manual_image/" + urllib.parse.quote(new + "/" + fn, safe="/")
        return m.group(0)

    return _MANUAL_IMG_URL.sub(_sub, text)


def rename_manual(old, new_name):
    """重命名说明书，并同步照片绑定、项目文件夹（photos/、manual_images/）与正文配图链接。"""
    clean = safe_name(new_name)
    if not clean or not old or old == clean:
        return None
    src, dst = manual_path(old), manual_path(clean)
    if not os.path.isfile(src) or os.path.exists(dst):
        return None
    os.replace(src, dst)
    d = load_links()
    for fn, m in list(d["photos"].items()):
        if m == old:
            d["photos"][fn] = clean
    if d.get("current") == old:
        d["current"] = clean
    # 项目文件夹随书名重命名；同名冲突时文件改名并同步记录
    photo_renamed = _merge_project_files(config.PHOTO_DIR, old, clean)
    img_renamed = _merge_project_files(config.IMAGE_DIR, old, clean)
    for k, v in (photo_renamed or {}).items():
        if k in d["photos"]:
            d["photos"][v] = d["photos"].pop(k)
    save_links(d)
    # 改写所有正文里指向旧项目配图的链接（含刚重命名的这本）
    for n, _c, _m in list_manuals():
        txt = load_manual(n)
        if not txt:
            continue
        new_txt = _rewrite_project_links(txt, old, clean, img_renamed)
        if new_txt != txt:
            try:
                with open(manual_path(n), "w", encoding="utf-8") as f:
                    f.write(new_txt)
            except OSError:
                pass
    return clean


def unbind_photo(path_or_name):
    """解除照片与说明书的绑定，并把照片移回 photos/ 根目录；成功返回 True。"""
    fn = os.path.basename(str(path_or_name or "").replace("\\", "/"))
    d = load_links()
    if fn not in d["photos"]:
        return False
    del d["photos"][fn]
    ok = save_links(d)
    p = photo_path(fn)
    if p and os.path.realpath(os.path.dirname(p)) != os.path.realpath(config.PHOTO_DIR):
        dst = os.path.join(config.PHOTO_DIR, fn)
        if not os.path.exists(dst):
            try:
                os.replace(p, dst)
                parent = os.path.dirname(p)
                try:
                    os.rmdir(parent)
                except OSError:
                    pass
            except OSError:
                pass
    return ok


def manual_detail(name):
    if not name or not os.path.isfile(manual_path(name)):
        return None
    p = manual_path(name)
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    return {"name": name, "chars": len(text), "mtime": os.path.getmtime(p),
            "text": text, "photos": photos_of(name)}


def photo_list():
    """返回照片列表（含绑定说明书、所在项目文件夹与大小），按时间倒序。"""
    ensure_dirs()
    bound = load_links()["photos"]
    out = []
    for fn, p, proj in _photo_entries():
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"name": fn, "manual": bound.get(fn, ""), "project": proj,
                    "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda x: -x["mtime"])
    return out


# ---------------- Markdown 说明书配图 ----------------

def _is_image_bytes(data, ext):
    """按文件头校验图片内容，避免把任意二进制保存为配图。"""
    if not data or len(data) < 12:
        return False
    head = data[:12]
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == ".gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    return False


def safe_image_name(raw):
    """清洗配图文件名，返回 '' 表示非法；保留原扩展名。"""
    s = str(raw or "").strip().replace("\\", "/")
    base = os.path.basename(s)
    stem, ext = os.path.splitext(base)
    ext = ext.lower()
    if ext not in IMAGE_EXTS:
        return ""
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem)
    stem = re.sub(r"\s+", "_", stem).strip("._")
    if not stem or ".." in stem or len(stem) > 120:
        return ""
    if len(stem) > 64:
        # PDF 转换常见 64 位内容哈希长名：超长时确定性缩短，保留唯一性
        stem = stem[:51] + "_" + hashlib.md5(stem.encode("utf-8")).hexdigest()[:12]
    return stem + ext


def _clean_project_name(raw):
    """清洗项目文件夹名（取末段，禁止路径分隔与穿越）；非法返回 ''。"""
    s = str(raw or "").strip().replace("\\", "/").split("/")[-1]
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    if not s or s in (".", "..") or ".." in s:
        return ""
    return s[:60]


def image_project_dir(project):
    """说明书项目配图目录：manual_images/<项目名>；project 为空返回根目录。"""
    clean = _clean_project_name(project)
    if not clean:
        return config.IMAGE_DIR
    return os.path.join(config.IMAGE_DIR, clean)


def _image_rel(path):
    root = os.path.realpath(config.IMAGE_DIR)
    return os.path.relpath(os.path.realpath(path), root).replace(os.sep, "/")


def image_path(rel):
    """把配图相对路径（'项目/文件.png' 或 '文件.png'）解析为绝对路径；非法返回 ''。"""
    raw = str(rel or "").replace("\\", "/").strip().strip("/")
    parts = [p for p in raw.split("/") if p]
    if not parts or len(parts) > 2:
        return ""
    if any(p in (".", "..") or p.startswith(".") or "\x00" in p for p in parts):
        return ""
    ext = os.path.splitext(parts[-1])[1].lower()
    if ext not in IMAGE_EXTS:
        return ""
    root = os.path.realpath(config.IMAGE_DIR)
    p = os.path.realpath(os.path.join(root, *parts))
    if not p.startswith(root + os.sep):
        return ""
    return p


def save_image(name, data, project=None):
    """保存一张 Markdown 配图到项目文件夹，返回相对路径（'项目/文件' 或 '文件'）。

    project 为空或非法时存入 manual_images/ 根目录；内容相同直接复用；
    非法格式/超限返回 ''。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return ""
    if len(data) > MAX_IMAGE_BYTES:
        return ""
    clean = safe_image_name(name)
    if not clean or not _is_image_bytes(bytes(data), os.path.splitext(clean)[1]):
        return ""
    ensure_dirs()
    base_dir = image_project_dir(project)
    try:
        os.makedirs(base_dir, exist_ok=True)
    except OSError:
        return ""
    dst = os.path.join(base_dir, clean)
    if os.path.exists(dst):
        # 内容完全相同的同名配图直接复用，避免重复导入时产生 _时间戳 副本
        try:
            with open(dst, "rb") as f:
                if f.read() == bytes(data):
                    return _image_rel(dst)
        except OSError:
            pass
        stem, ext = os.path.splitext(clean)
        clean = "%s_%d%s" % (stem[:40], int(time.time() * 1000) % 1000000, ext)
        dst = os.path.join(base_dir, clean)
    try:
        with open(dst, "wb") as f:
            f.write(data)
    except OSError:
        return ""
    return _image_rel(dst)


def image_list():
    """返回说明书配图列表（按项目分组用），按时间倒序。

    name 为相对路径（'项目/文件.png' 或根目录 '文件.png'），project 为项目名
    （根目录散图为 ''），url 为可直接访问的 /manual_image/ 地址。
    """
    ensure_dirs()
    out = []
    root = config.IMAGE_DIR

    def _add(rel, proj, p):
        if os.path.splitext(p)[1].lower() not in IMAGE_EXTS:
            return
        try:
            st = os.stat(p)
        except OSError:
            return
        out.append({"name": rel, "project": proj, "size": st.st_size,
                    "mtime": st.st_mtime,
                    "url": "/manual_image/" + urllib.parse.quote(rel, safe="/")})

    try:
        for e in os.scandir(root):
            try:
                if e.is_file():
                    _add(e.name, "", e.path)
                elif e.is_dir() and not e.name.startswith("."):
                    for s in os.scandir(e.path):
                        if s.is_file():
                            _add(e.name + "/" + s.name, e.name, s.path)
            except OSError:
                continue
    except OSError:
        pass
    out.sort(key=lambda x: (-x["mtime"], x["name"]))
    return out


def delete_image(name):
    p = image_path(name)
    if not p or not os.path.isfile(p):
        return False
    try:
        os.remove(p)
    except OSError:
        return False
    parent = os.path.dirname(p)
    if os.path.realpath(parent) != os.path.realpath(config.IMAGE_DIR):
        try:
            os.rmdir(parent)
        except OSError:
            pass
    return True


def _refs_images(text):
    """返回正文引用的配图相对路径列表（去重、保持出现顺序）。"""
    out, seen = [], set()
    for m in _MANUAL_IMG_URL.finditer(text or ""):
        rel = urllib.parse.unquote(m.group(2).replace("\\", "/")).strip("/")
        if rel and rel not in seen:
            seen.add(rel)
            out.append(rel)
    return out


def _rewrite_root_image_link(text, old_fn, new_rel):
    """把正文里指向根目录配图 old_fn 的链接改写到 new_rel。"""
    url = "/manual_image/" + urllib.parse.quote(new_rel, safe="/")

    def _sub(m):
        rel = urllib.parse.unquote(m.group(2).replace("\\", "/")).strip("/")
        if rel == old_fn:
            return url
        return m.group(0)

    return _MANUAL_IMG_URL.sub(_sub, text or "")


def organize_images():
    """把散落在 manual_images/ 根目录的配图归入引用它的说明书项目文件夹。

    - 被一本说明书引用：移到 manual_images/<说明书名>/ 并改写该正文链接；
    - 被多本引用：每本项目文件夹各保留一份，并分别改写链接；
    - 未被任何说明书引用：移入 manual_images/未分类/，不改正文。
    幂等，返回 (归类数, 未引用归类数)；打开管理台时自动调用。
    """
    ensure_dirs()
    root = os.path.realpath(config.IMAGE_DIR)

    def _loose():
        try:
            return [e.name for e in os.scandir(root)
                    if e.is_file() and
                    os.path.splitext(e.name)[1].lower() in IMAGE_EXTS]
        except OSError:
            return []

    if not _loose():
        return (0, 0)
    with _IMG_LOCK:
        loose = _loose()
        if not loose:
            return (0, 0)
        loose_set = set(loose)
        names = [n for n, _c, _m in list_manuals()]
        texts = {n: load_manual(n) for n in names}
        refs = {}
        for n in names:
            for rel in _refs_images(texts[n]):
                if "/" in rel:
                    continue                     # 已归类（或指向项目子目录）的引用
                if rel in loose_set:
                    refs.setdefault(rel, []).append(n)
        moved = 0
        orphan = 0
        changed = set()
        for fn in loose:
            try:
                with open(os.path.join(root, fn), "rb") as f:
                    data = f.read()
            except OSError:
                continue
            owners = refs.get(fn, [])
            if not owners:
                new_rel = save_image(fn, data, project="未分类")
                if new_rel:
                    try:
                        os.remove(os.path.join(root, fn))
                    except OSError:
                        pass
                    orphan += 1
                continue
            ok_any = False
            for owner in owners:
                new_rel = save_image(fn, data, project=owner)
                if not new_rel:
                    continue
                texts[owner] = _rewrite_root_image_link(texts[owner], fn, new_rel)
                changed.add(owner)
                moved += 1
                ok_any = True
            if ok_any:
                try:
                    os.remove(os.path.join(root, fn))
                except OSError:
                    pass
        for owner in changed:
            try:
                with open(manual_path(owner), "w", encoding="utf-8") as f:
                    f.write(texts[owner])
            except OSError:
                pass
        return (moved, orphan)


def rewrite_md_images(text, mapping):
    """把 Markdown 图片链接改写到 /manual_image/<saved>，并补 alt 文本便于检索。

    mapping: {原相对路径: 保存后的文件名}；键以 '__inline__' 开头的项用于
    按出现顺序替换内嵌 data:image/... URI。
    """
    if not text:
        return ""
    if not mapping:
        return text.replace("\r\n", "\n")
    by_name = {}
    for k, v in mapping.items():
        if not k or not v:
            continue
        key = urllib.parse.unquote(str(k).replace("\\", "/")).strip().lower()
        by_name.setdefault(key, v)
        by_name.setdefault(os.path.basename(key), v)
    inline = [v for k, v in mapping.items()
              if str(k).startswith("__inline__") and v]

    def _sub(m):
        alt, url = m.group(1).strip(), m.group(2).strip()
        if url.lower().startswith("data:image/"):
            if not inline:
                return m.group(0)
            saved = inline.pop(0)
        elif url.startswith(("http://", "https://", "/manual_image/")):
            return m.group(0)
        else:
            key = urllib.parse.unquote(url.replace("\\", "/")).lower()
            saved = by_name.get(key) or by_name.get(os.path.basename(key))
            if not saved:
                return m.group(0)
        note = (" [图片：%s]" % alt) if alt else ""
        rel = str(saved).replace("\\", "/").strip("/")
        return "![%s](/manual_image/%s)%s" % (
            alt, urllib.parse.quote(rel, safe="/"), note)

    return _MD_IMG.sub(_sub, text.replace("\r\n", "\n"))


# ---------------- 检索 ----------------

_CN = re.compile(r"[\u4e00-\u9fff]+")
_EN = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{1,}")


def _terms(text):
    """查询分词：英文小写整词 + 中文二元组。"""
    terms = [w.lower() for w in _EN.findall(text)]
    for run in _CN.findall(text):
        if len(run) == 1:
            terms.append(run)
        else:
            terms.extend(run[i:i + 2] for i in range(len(run) - 1))
    return terms


def _chunks(text):
    """按段落聚合成 ~CHUNK_SIZE 的片段。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    chunks, buf = [], ""
    for p in paras:
        if len(buf) + len(p) + 1 > config.CHUNK_SIZE and buf:
            chunks.append(buf)
            buf = p
        else:
            buf = (buf + "\n" + p) if buf else p
        while len(buf) > config.CHUNK_SIZE * 2:      # 单段过长时硬切
            chunks.append(buf[: config.CHUNK_SIZE])
            buf = buf[config.CHUNK_SIZE:]
    if buf:
        chunks.append(buf)
    return chunks


def retrieve(query, topk=None, manual=None):
    """返回最相关的片段列表（纯本地关键词检索，离线可用）。

    manual 非空时只检索这本说明书（用于产品照片已绑定说明书的场景）。
    """
    topk = topk or config.RETRIEVE_TOPK
    qterms = _terms(query)
    if not qterms:
        return []
    if manual:
        names = [manual] if os.path.isfile(manual_path(manual)) else []
    else:
        names = [n for n, _c, _m in list_manuals()]
    scores = []
    for name in names:
        text = load_manual(name)
        if not text.strip():
            continue
        for i, ck in enumerate(_chunks(text)):
            low = ck.lower()
            score = 0.0
            for t in qterms:
                cnt = low.count(t)
                if cnt:
                    score += (2.0 if len(t) >= 2 else 0.6) * (1 + 0.1 * min(cnt - 1, 5))
            if score > 0:
                scores.append((score, "%s（第%d段）" % (name, i + 1), ck))
    scores.sort(key=lambda x: -x[0])
    return [({"source": s, "text": t}) for _sc, s, t in scores[:topk]]
