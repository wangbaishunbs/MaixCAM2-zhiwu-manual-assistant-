"""构建松果CAM 菜单应用包。用法：python build_app.py"""
import os
import shutil
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP_ID = "manual_assistant"
OUT = os.path.join(HERE, "dist", "app")
MODULES = {
    "config.py": "config.py",
    "manual_store.py": "manual_store.py",
    "qa_engine.py": "qa_engine.py",
    "camera_helper.py": "camera_helper.py",
    "busy_marker.py": "busy_marker.py",
    "manual_http.py": "manual_http.py",
    "web_admin.py": "web_admin.py",
    "register_harness_tool.py": "register_harness_tool.py",
    "voice_engine.py": "voice_engine.py",
    "voice_input.py": "voice_input.py",
    "product_match.py": "product_match.py",
    "manual_assistant.py": "manual_assistant.py",
    "manual_assistant_ui.py": "manual_assistant_ui.py",
}

# 注意：凭据 api_key.txt 绝不打包，安装后单独 scp 上传到应用目录。


def make_icon(path):
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("[警告] 未安装 Pillow，请手动放一张 128x128 PNG 到", path)
        return False
    img = Image.new("RGB", (128, 128), (14, 20, 32))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 123, 123], radius=22, outline=(91, 156, 255), width=4)
    # 一本翻开的书 + 问号点缀
    d.polygon([(28, 44), (64, 34), (64, 96), (28, 106)], fill=(27, 37, 54))
    d.polygon([(100, 44), (64, 34), (64, 96), (100, 106)], fill=(35, 48, 70))
    d.line([(28, 44), (64, 34), (100, 44)], fill=(91, 156, 255), width=5)
    d.line([(64, 34), (64, 96)], fill=(91, 156, 255), width=3)
    d.line([(36, 58), (56, 54)], fill=(61, 220, 151), width=4)
    d.line([(36, 74), (56, 70)], fill=(61, 220, 151), width=4)
    d.line([(72, 54), (92, 58)], fill=(61, 220, 151), width=4)
    d.line([(72, 70), (92, 74)], fill=(61, 220, 151), width=4)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path, "PNG")
    return True


def build():
    stage = os.path.join(OUT, APP_ID)
    if os.path.exists(stage):
        shutil.rmtree(stage)
    os.makedirs(os.path.join(stage, "assets"), exist_ok=True)
    for name in ("main.py", "app.yaml"):
        shutil.copy2(os.path.join(HERE, "app_entry", name), os.path.join(stage, name))
    for src_name, dst_name in MODULES.items():
        src = os.path.join(HERE, src_name)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(stage, dst_name))
    icon = os.path.join(stage, "assets", "icon.png")
    # 优先使用 assets/icon.png（由 assets/render_icon.py 从 assets/icon.svg 渲染）
    custom_icon = os.path.join(HERE, "assets", "icon.png")
    if os.path.isfile(custom_icon):
        shutil.copy2(custom_icon, icon)
    elif not make_icon(icon):
        old = os.path.join(HERE, "app_entry", "assets", "icon.png")
        if os.path.exists(old):
            shutil.copy2(old, icon)
    # 固定音色参考音频（VoxCPM2 无预置音色表，必须复用同一 ref_audio）
    ref_wav = os.path.join(HERE, "assets", "voice_ref.wav")
    if os.path.exists(ref_wav):
        shutil.copy2(ref_wav, os.path.join(stage, "assets", "voice_ref.wav"))
    # PC 端网页管理台（单文件 HTML，离线可用）
    admin_html = os.path.join(HERE, "assets", "admin.html")
    if os.path.exists(admin_html):
        shutil.copy2(admin_html, os.path.join(stage, "assets", "admin.html"))
    zip_path = os.path.join(HERE, "dist", APP_ID + "_app.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(stage):
            for f in files:
                full = os.path.join(root, f)
                z.write(full, os.path.join(APP_ID, os.path.relpath(full, stage)))
    print("已生成:", zip_path)


if __name__ == "__main__":
    build()
