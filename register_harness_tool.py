"""把说明书助手的本地检索工具注册到 O5 Harness 自定义 HTTP 工具。

用法（在设备上执行）：
  python /maixapp/apps/manual_assistant/register_harness_tool.py            # 只预览，不写文件
  python /maixapp/apps/manual_assistant/register_harness_tool.py --apply    # 写入 /root/o5_config.json

前置条件（开发手册 03）：
1. 先在首页退出 Harness，否则退出时会写回旧配置；
2. 说明书助手需处于运行状态（提供 http://127.0.0.1:<port>/manual_search）；
3. 改完配置重启 Harness 生效。
"""
import json
import os
import sys
import time

CONFIG_PATH = "/root/o5_config.json"
EXAMPLE_PATH = "/maixapp/modelbest/current/apps/map_omni_cam2/config.example.json"
TOOL_NAME = "manual_search"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

TOOL = {
    "name": TOOL_NAME,
    "description": "检索松果CAM说明书助手已录入的产品说明书，返回最相关的原文片段；回答功能问题前先调用此工具",
    "url": "http://127.0.0.1:%d/manual_search" % config.MANUAL_HTTP_PORT,
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "用户的问题或关键词"},
            "manual": {"type": "string", "description": "可选：指定说明书名称，留空检索全部"},
            "topk": {"type": "integer", "minimum": 1, "maximum": 8,
                     "description": "返回片段数，默认 3"}
        },
        "required": ["query"]
    },
    "foreground": True,
    "background": True,
    "timeoutSeconds": 10,
    "maxResultChars": 4000,
}


def apply():
    if not os.path.isfile(CONFIG_PATH):
        if not os.path.isfile(EXAMPLE_PATH):
            print("错误：找不到 %s 与 %s，无法安全生成配置" % (CONFIG_PATH, EXAMPLE_PATH))
            return False
        with open(EXAMPLE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        print("基于官方 config.example.json 新建", CONFIG_PATH)
    else:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    tools = data.setdefault("tools", {})
    custom = tools.setdefault("custom", {})
    http = custom.setdefault("http", [])
    http[:] = [t for t in http if not (isinstance(t, dict) and t.get("name") == TOOL_NAME)]
    http.append(TOOL)
    bak = CONFIG_PATH + ".bak." + time.strftime("%Y%m%d_%H%M%S")
    if os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, "rb") as src, open(bak, "wb") as dst:
            dst.write(src.read())
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    print("已写入工具定义，备份：", bak)
    print("请重启 Harness 后生效；启动日志会列出被跳过的工具。")
    return True


def main():
    print("将合并以下条目到 %s 的 tools.custom.http：" % CONFIG_PATH)
    print(json.dumps(TOOL, ensure_ascii=False, indent=2))
    if "--apply" not in sys.argv:
        print("\n（预览模式，未修改任何文件；确认无误后加 --apply 执行）")
        return 0
    return 0 if apply() else 1


if __name__ == "__main__":
    sys.exit(main())
