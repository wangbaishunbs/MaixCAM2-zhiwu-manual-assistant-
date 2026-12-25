#!/usr/bin/env python3
"""把知物图标 SVG 渲染为 MaixCAM2 菜单所需的 128x128 PNG（1024 超采样 + LANCZOS）。

用法: python assets/render_icon.py [icon.svg] [icon.png]
仅支持本图标使用的 SVG 子集：rect / path（M L H V Q C Z，绝对坐标）与属性继承。
"""
import math
import os
import re
import sys
import xml.etree.ElementTree as ET

from PIL import Image, ImageDraw

SIZE = 1024
OUT_SIZE = 128
TOKEN = re.compile(r"[MLHVQCSZmlhvqcsz]|-?\d*\.?\d+(?:[eE][-+]?\d+)?")
NUM = re.compile(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?")


def _bez2(p0, p1, p2, n=28):
    pts = []
    for i in range(1, n + 1):
        t = i / n
        u = 1 - t
        pts.append((u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0],
                    u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1]))
    return pts


def _bez3(p0, p1, p2, p3, n=36):
    pts = []
    for i in range(1, n + 1):
        t = i / n
        u = 1 - t
        pts.append((u ** 3 * p0[0] + 3 * u * u * t * p1[0] +
                    3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * p0[1] + 3 * u * u * t * p1[1] +
                    3 * u * t * t * p2[1] + t ** 3 * p3[1]))
    return pts


def parse_path(d):
    """返回 [(points, closed), ...]，坐标为 1024 视图空间。"""
    tokens = TOKEN.findall(d)
    paths, cur_pts = [], []
    cur = start = (0.0, 0.0)
    i = 0
    cmd = None

    def num():
        nonlocal i
        v = float(tokens[i])
        i += 1
        return v

    while i < len(tokens):
        if re.fullmatch(r"[A-Za-z]", tokens[i]):
            cmd = tokens[i]
            i += 1
        if cmd in ("M", "m"):
            if cur_pts:
                paths.append((cur_pts, False))
            x, y = num(), num()
            cur = start = (x, y)
            cur_pts = [cur]
            cmd = "L"
        elif cmd in ("L", "l"):
            cur = (num(), num())
            cur_pts.append(cur)
        elif cmd in ("H", "h"):
            cur = (num(), cur[1])
            cur_pts.append(cur)
        elif cmd in ("V", "v"):
            cur = (cur[0], num())
            cur_pts.append(cur)
        elif cmd in ("Q", "q"):
            p1, p2 = (num(), num()), (num(), num())
            cur_pts.extend(_bez2(cur, p1, p2))
            cur = p2
        elif cmd in ("C", "c"):
            p1, p2, p3 = (num(), num()), (num(), num()), (num(), num())
            cur_pts.extend(_bez3(cur, p1, p2, p3))
            cur = p3
        elif cmd in ("Z", "z"):
            paths.append((cur_pts, True))
            cur_pts = []
            cur = start
            cmd = None
        else:
            raise ValueError("unsupported svg path cmd: %r" % cmd)
    if cur_pts:
        paths.append((cur_pts, False))
    return paths


def render(svg_path, out_path):
    tree = ET.parse(svg_path)
    root = tree.getroot()
    vb = [float(x) for x in root.attrib.get("viewBox", "0 0 1024 1024").split()]
    sx, sy = SIZE / (vb[2] - vb[0]), SIZE / (vb[3] - vb[1])
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def tr(pt):
        return ((pt[0] - vb[0]) * sx, (pt[1] - vb[1]) * sy)

    def walk(elem, attrs):
        a = dict(attrs)
        for k in ("fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin"):
            if elem.attrib.get(k) is not None:
                a[k] = elem.attrib[k]
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "rect" and a.get("fill"):
            x = (float(elem.attrib.get("x", 0)) - vb[0]) * sx
            y = (float(elem.attrib.get("y", 0)) - vb[1]) * sy
            w = float(elem.attrib["width"]) * sx
            h = float(elem.attrib["height"]) * sy
            draw.rectangle([x, y, x + w, y + h], fill=a["fill"])
        elif tag == "path":
            fill = a.get("fill", "none")
            stroke = a.get("stroke", "none")
            sw = float(a.get("stroke-width", 1)) * sx
            for pts, closed in parse_path(elem.attrib["d"]):
                p = [tr(q) for q in pts]
                if closed and len(p) >= 3 and fill != "none":
                    draw.polygon(p, fill=fill)
                if stroke != "none" and len(p) >= 2:
                    draw.line(p + ([p[0]] if closed else []), fill=stroke,
                              width=max(1, int(round(sw))), joint="curve")
                    if a.get("stroke-linecap", "butt") == "round" and not closed:
                        r = sw / 2.0
                        for px, py in (p[0], p[-1]):
                            draw.ellipse([px - r, py - r, px + r, py + r], fill=stroke)
        for child in elem:
            walk(child, a)

    walk(root, {})
    icon = img.resize((OUT_SIZE, OUT_SIZE), Image.LANCZOS)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    icon.save(out_path, "PNG")
    print("rendered:", out_path, icon.size)


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    src = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\25670\Downloads\知物图标-方案A优化版\知物图标.svg"
    dst = sys.argv[2] if len(sys.argv) > 2 else os.path.join(here, "icon.png")
    render(src, dst)
