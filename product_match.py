"""取景产品自动识别：匹配已绑定说明书的产品照片，自动切换到对应说明书。

设计要点（真机性能与防误切换）：
- 独立守护线程低频异步识别，主线程只把已有预览帧下采样后投递（深度 1，丢弃旧帧），
  绝不二次调用 camera.read()、绝不阻塞 10FPS 预览或实时语音链路；
- 设备端用 cv2 ORB + Lowe ratio + RANSAC 几何一致性做零网络快速识别；
- 真机标定：同一张桌面拍的两款不同产品，桌面纹理会带来 10~56 个虚假 ORB 内点，
  真正对准同款产品时内点 450+、特征覆盖率 0.75+。因此强匹配同时要求：
  绝对内点数、几何一致率、特征覆盖率、相对次优候选的领先幅度、单应几何合理；
- 本地无强匹配时才低频调用视觉模型复核，且云端结果必须连续多票一致、
  不与本地最强候选冲突才可能触发切换（禁止单票切换）；
- 切换需通过「连续投票 + 冷却期 + 手动选书保护期」，宁可暂不切换也不来回抖动；
- 只有已绑定说明书的产品照片才参与匹配；未绑定照片不影响结果。
"""
import base64
import os
import re
import threading
import time
import traceback

import config
import manual_store
import qa_engine

try:
    import cv2
    import numpy as np
    HAS_CV2 = True
except ImportError:                       # PC 端无 cv2 时降级为 numpy 特征
    cv2 = None
    try:
        import numpy as np
    except ImportError:
        np = None
    HAS_CV2 = False

try:
    from PIL import Image as _PILImage
except ImportError:
    _PILImage = None

MATCH_PROMPT = (
    "你是产品型号核验器。图1是摄像头取景画面中央主体区域的裁切图，"
    "后面是已录入的产品参考照片（编号为 1..N）。"
    "只判断图1中央那一件产品是否与某张参考照片是同一型号/同一件产品。"
    "注意：参考照片可能与当前画面在同一张桌面上拍摄，桌面纹理、背景、线缆、光照一律忽略，"
    "只核对产品本体的外形比例、屏幕/按键/接口布局、丝印型号、颜色分区等独有特征。"
    "若画面中同时出现多件产品且无法确定中央主体，或遮挡/角度导致无法确认是同一型号，"
    "必须只输出 NONE，严禁凭相似外观或共同背景猜测。"
    "确认唯一匹配时只输出对应参考照片的完整文件名（含扩展名）或编号，不要解释。"
)


def _log(msg):
    try:
        with open(config.LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[product] %s\n" % msg)
    except OSError:
        pass


class ProductMatcher:
    """异步取景识别器；确认切换后通过 push_result(dict) 回传 AppService。"""

    def __init__(self, push_result=None):
        self._push = push_result
        self._stop = threading.Event()
        self._q = []
        self._q_lock = threading.Lock()
        self._index_lock = threading.Lock()
        self._index = {}                  # 照片文件名 -> 特征缓存
        self._last_frame_at = 0.0
        self._last_cloud_at = 0.0
        self._last_push_at = 0.0

        # 本地 ORB 与云端视觉各自独立累计连续票，互不清零（避免云端票被本地无命中帧打断）
        self._cand_manual = ""
        self._cand_votes = 0
        self._cand_first = 0.0
        self._cand_source = ""
        self._cloud_cand = ""
        self._cloud_votes = 0
        self._cloud_first = 0.0
        self._cloud_photo = ""
        self._vis_cand = ""
        self._vis_votes = 0
        self._vis_first = 0.0
        self._committed_manual = manual_store.current_manual() or ""
        self._last_switch_at = 0.0
        self._manual_lock_until = time.time() + config.PRODUCT_MANUAL_LOCK

        self._orb = cv2.ORB_create(nfeatures=600, fastThreshold=12,
                                   edgeThreshold=15) if HAS_CV2 else None
        self._bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False) if HAS_CV2 else None
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        _log("matcher start cv2=%s orb=%s cloud=%s min_inliers=%s votes=%s "
             "visual_votes=%s visual_min=%.2f+%.2f cloud_votes=%s cooldown=%.1f" %
             (HAS_CV2, self._orb is not None, config.PRODUCT_CLOUD_CONFIRM,
              config.PRODUCT_ORB_MIN_INLIERS, config.PRODUCT_MATCH_VOTES,
              config.PRODUCT_VISUAL_VOTES, config.PRODUCT_VISUAL_MIN_SIM,
              config.PRODUCT_VISUAL_MIN_MARGIN, config.PRODUCT_CLOUD_VOTES,
              config.PRODUCT_SWITCH_COOLDOWN))

    def close(self):
        self._stop.set()
        with self._q_lock:
            self._q = []

    def note_manual_selected(self, manual):
        """用户在界面上手动选书时调用：重置候选并给一段自动切换保护期。"""
        self._committed_manual = manual or ""
        self._cand_manual = ""
        self._cand_votes = 0
        self._cand_source = ""
        self._cloud_cand = ""
        self._cloud_votes = 0
        self._vis_cand = ""
        self._vis_votes = 0
        self._last_switch_at = 0.0
        self._manual_lock_until = time.time() + config.PRODUCT_MANUAL_LOCK
        _log("manual selected -> %r lock=%.1fs" %
             (self._committed_manual, config.PRODUCT_MANUAL_LOCK))

    def offer_frame(self, page, w, h, raw_bgra):
        """主循环投递当前预览帧：按间隔节流、只保留最新一帧、绝不堆积。"""
        if not config.PRODUCT_AUTO_MATCH or page not in ("photo", "ask"):
            return False
        if raw_bgra is None or w <= 0 or h <= 0 or len(raw_bgra) != w * h * 4:
            return False
        now = time.time()
        if now - self._last_frame_at < config.PRODUCT_MATCH_INTERVAL:
            return False
        frame = self._prepare_frame(raw_bgra, w, h)
        if frame is None:
            return False
        self._last_frame_at = now
        with self._q_lock:
            self._q = [(page, frame)]     # 丢弃旧帧，保证识别滞后最小
        return True

    # ---------- 帧与参考照片特征 ----------

    def _prepare_frame(self, raw_bgra, w, h):
        """把原始 BGRA 预览帧转成下采样后的 BGR（不带 JPEG 编解码开销）。"""
        if np is None:
            return None
        try:
            arr = np.frombuffer(raw_bgra, dtype=np.uint8).reshape((h, w, 4))
            bgr = arr[:, :, :3][:, :, ::-1].copy()
            scale = min(1.0, float(config.PRODUCT_MATCH_MAX_SIDE) / max(w, h))
            if scale < 1.0 and cv2 is not None:
                bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)),
                                 interpolation=cv2.INTER_AREA)
            return bgr
        except Exception as e:            # noqa: BLE001
            _log("prepare_frame fail: %s" % e)
            return None

    @staticmethod
    def _center_crop(bgr, frac):
        """取中心区域，排除画面边缘的另一件产品与大面积桌面背景。"""
        h, w = bgr.shape[:2]
        x0, y0 = int(w * (1 - frac) / 2), int(h * (1 - frac) / 2)
        return bgr[y0:y0 + max(1, int(h * frac)), x0:x0 + max(1, int(w * frac))]

    @staticmethod
    def _visual_vec(bgr):
        """中心 70% 区域的 HSV 颜色直方图 + 归一化灰度布局（区分不同外观产品）。"""
        if not HAS_CV2 or np is None:
            return None
        try:
            c = cv2.resize(ProductMatcher._center_crop(bgr, 0.70), (48, 48))
            hsv = cv2.cvtColor(c, cv2.COLOR_BGR2HSV)
            hist = cv2.calcHist([hsv], [0, 1], None, [12, 8], [0, 180, 0, 256])
            cv2.normalize(hist, hist)
            g = cv2.cvtColor(c, cv2.COLOR_BGR2GRAY).astype(np.float32)
            g = (g - g.mean()) / (g.std() + 1e-5)
            return {"hist": hist, "gray": g.ravel()}
        except cv2.error:
            return None

    @staticmethod
    def _color_sim(vec_a, vec_b):
        """返回 (颜色直方图相关, 灰度布局余弦相似)。"""
        if vec_a is None or vec_b is None:
            return 0.0, 0.0
        try:
            hc = float(cv2.compareHist(vec_a["hist"], vec_b["hist"],
                                       cv2.HISTCMP_CORREL))
            gc = float(np.dot(vec_a["gray"], vec_b["gray"])) / max(1.0, float(vec_a["gray"].size))
            return hc, gc
        except Exception:                 # noqa: BLE001
            return 0.0, 0.0

    def _features(self, path):
        """提取参考照片特征；返回 None 表示该图不可用（过小/损坏）。"""
        if HAS_CV2:
            try:
                bgr = cv2.imread(path, cv2.IMREAD_COLOR)
                if bgr is None or min(bgr.shape[:2]) < 40:
                    return None
                h, w = bgr.shape[:2]
                if max(h, w) > config.PRODUCT_MATCH_MAX_SIDE:
                    s = float(config.PRODUCT_MATCH_MAX_SIDE) / max(h, w)
                    bgr = cv2.resize(bgr, (int(w * s), int(h * s)),
                                     interpolation=cv2.INTER_AREA)
                img = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                kp, des = self._orb.detectAndCompute(img, None)
                if des is None or len(kp) < 8:
                    return None
                return {"kp": kp, "des": des, "n": len(kp),
                        "visual": self._visual_vec(bgr)}
            except Exception as e:        # noqa: BLE001
                _log("orb feature fail %s: %s" % (os.path.basename(path), e))
                return None
        return self._numpy_features(path)

    def _numpy_features(self, path):
        """无 cv2 时的纯 numpy 降级特征（24x24 归一化灰度 + 颜色直方图）。"""
        if np is None or _PILImage is None:
            return None
        try:
            with _PILImage.open(path) as im:
                im = im.convert("RGB").resize((96, 96))
                arr = np.asarray(im, dtype=np.float32)[:, :, ::-1]   # RGB -> BGR，与预览帧一致
            return self._numpy_vec(arr)
        except Exception:                 # noqa: BLE001
            return None

    @staticmethod
    def _numpy_vec(arr):
        """输入 BGR float/uint8 数组，输出归一化灰度向量 + 颜色直方图。"""
        if np is None or _PILImage is None:
            return None
        rgb = arr[:, :, ::-1]
        small = np.asarray(_PILImage.fromarray(
            rgb.astype(np.uint8)).resize((24, 24)), dtype=np.float32) / 255.0
        g = 0.299 * small[:, :, 0] + 0.587 * small[:, :, 1] + 0.114 * small[:, :, 2]
        g = (g - g.mean()) / (g.std() + 1e-5)
        # 8x8x4 颜色直方图（归一化）
        q = (rgb / 32.0).astype(np.int32).clip(0, 7)
        idx = q[:, :, 0] * 64 + q[:, :, 1] * 8 + q[:, :, 2]
        hist = np.bincount(idx.ravel(), minlength=512).astype(np.float32)
        hist /= (hist.sum() + 1e-5)
        return {"gray": g.ravel(), "hist": hist}

    def _refresh_index(self):
        """刷新已绑定照片的特征缓存（仅 mtime/绑定变化时才重算 ORB）。"""
        bound = manual_store.load_links()["photos"]
        items = []
        with self._index_lock:
            valid = set()
            for fn, manual in bound.items():
                p = manual_store.photo_path(fn)
                if not p:
                    continue
                mt = os.path.getmtime(p)
                old = self._index.get(fn)
                if old and old.get("mtime") == mt and old.get("manual") == manual:
                    feat = old
                else:
                    feat = self._features(p)
                    if feat is None:
                        continue
                    feat.update({"name": fn, "manual": manual, "mtime": mt})
                    self._index[fn] = feat
                    _log("index add %s -> %s (n=%s)" % (fn, manual, feat.get("n", "-")))
                valid.add(fn)
                items.append(feat)
            for fn in list(self._index):
                if fn not in valid:
                    del self._index[fn]
        items.sort(key=lambda x: -x.get("mtime", 0))
        return items

    # ---------- 本地匹配 ----------

    def _match_local(self, bgr, index):
        if HAS_CV2:
            return self._match_orb(bgr, index)
        return self._match_numpy(bgr, index)

    @staticmethod
    def _homography_ok(H, inlier_src, shape):
        """检查单应变换的尺度/透视与内点空间分布，排除背景平面造成的虚假匹配。"""
        if H is None or inlier_src is None or len(inlier_src) < 6:
            return False
        try:
            s = np.linalg.svd(H[:2, :2], compute_uv=False)
            if s[0] < 0.25 or s[0] > 4.0:
                return False
            if s[0] / (s[1] + 1e-6) > 3.0 or s[0] / (s[1] + 1e-6) < 0.33:
                return False
            if max(abs(H[2, 0]), abs(H[2, 1])) > 0.015:
                return False
            if abs(H[2, 2] - 1.0) > 0.3:
                return False
            pts = inlier_src.reshape(-1, 2)
            span = pts.max(axis=0) - pts.min(axis=0)
            if float(max(span)) < 0.12 * max(shape):
                return False
            return True
        except Exception:                 # noqa: BLE001
            return False

    def _match_orb(self, bgr, index):
        try:
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            kp, des = self._orb.detectAndCompute(gray, None)
            if des is None or len(kp) < 8:
                return []
            vf = self._visual_vec(bgr)
            out = []
            for e in index:
                pairs = self._bf.knnMatch(des, e["des"], k=2)
                good = [m for m, n in pairs
                        if m.distance < config.PRODUCT_ORB_RATIO * n.distance]
                inliers = 0
                geom_ok = False
                if len(good) >= 6:
                    try:
                        src = np.float32([kp[m.queryIdx].pt
                                          for m in good]).reshape(-1, 1, 2)
                        dst = np.float32([e["kp"][m.trainIdx].pt
                                          for m in good]).reshape(-1, 1, 2)
                        H, mask = cv2.findHomography(src, dst, cv2.RANSAC, 4.0)
                        if mask is not None:
                            inliers = int(mask.sum())
                            inlier_src = src[mask.ravel() == 1]
                            geom_ok = self._homography_ok(H, inlier_src, gray.shape)
                    except cv2.error:
                        inliers = 0
                denom = max(1.0, float(min(len(kp), e.get("n", len(kp)))))
                hc, gc = self._color_sim(vf, e.get("visual"))
                out.append({"photo": e["name"], "manual": e["manual"],
                            "good": len(good), "inliers": inliers,
                            "ratio": round(inliers / max(1.0, float(len(good))), 4),
                            "score": round(inliers / denom, 4),
                            "geom_ok": geom_ok,
                            "color_sim": round(hc, 3), "layout_sim": round(gc, 3)})
            out.sort(key=lambda x: (x["inliers"], x["score"], x["good"]), reverse=True)
            return out
        except Exception as e:            # noqa: BLE001
            _log("match_orb fail: %s" % e)
            return []

    def _match_numpy(self, bgr, index):
        if np is None:
            return []
        try:
            rgb = bgr[:, :, ::-1].astype(np.float32)
            vf = self._numpy_vec(rgb)
            out = []
            for e in index:
                ref = e.get("gray")
                if ref is None:
                    continue
                corr = float(np.dot(vf["gray"], ref) /
                             (np.linalg.norm(vf["gray"]) * np.linalg.norm(ref) + 1e-6))
                hist = float(np.minimum(vf["hist"], e["hist"]).sum())
                score = max(0.0, 0.7 * corr + 0.3 * hist)
                out.append({"photo": e["name"], "manual": e["manual"],
                            "good": 0, "inliers": 0, "geom_ok": True,
                            "score": round(score, 4)})
            out.sort(key=lambda x: -x["score"])
            return out
        except Exception as e:            # noqa: BLE001
            _log("match_numpy fail: %s" % e)
            return []

    @staticmethod
    def _local_strong(local):
        """强匹配判据：绝对内点 + 几何一致率 + 覆盖率 + 相对次优候选领先幅度。"""
        if not local:
            return False, "no-local"
        top = local[0]
        second = local[1] if len(local) > 1 else None
        if not HAS_CV2:
            need = config.PRODUCT_NUMPY_THRESHOLD
            margin = (top["score"] - second["score"]) if second else top["score"]
            if top["score"] >= need and margin >= 0.06:
                return True, "numpy-strong"
            return False, "numpy-weak(%.3f/%.3f)" % (top["score"], margin)
        if top["inliers"] < config.PRODUCT_ORB_MIN_INLIERS:
            return False, "few-inliers(%d<%d)" % (top["inliers"], config.PRODUCT_ORB_MIN_INLIERS)
        if top["ratio"] < config.PRODUCT_ORB_MIN_RATIO:
            return False, "low-ratio(%.2f)" % top["ratio"]
        if top["score"] < config.PRODUCT_ORB_MIN_SCORE:
            return False, "low-score(%.3f)" % top["score"]
        if not top.get("geom_ok", False):
            return False, "bad-geom"
        s_in = second["inliers"] if second else 0
        need = max(config.PRODUCT_ORB_MARGIN_ABS,
                   int(s_in * config.PRODUCT_ORB_MARGIN))
        if top["inliers"] < need:
            return False, "no-margin(%d<%d)" % (top["inliers"], need)
        return True, "orb-strong"

    # ---------- 云端视觉复核 ----------

    def _jpeg_b64(self, bgr, quality=55):
        ok, enc = cv2.imencode(".jpg", bgr,
                               [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not ok:
            return ""
        return base64.b64encode(enc.tobytes()).decode("ascii")

    def _match_cloud(self, bgr, cands):
        """把当前帧与 topK 参考照片交给视觉模型做「同款产品」严格判定。"""
        if not HAS_CV2 or not cands or not qa_engine.has_api():
            return None
        parts = [{"type": "text", "text": MATCH_PROMPT + "\n参考照片列表：" +
                  "\n".join("%d. %s" % (i + 1, c["photo"])
                            for i, c in enumerate(cands)) +
                  "\n图1是当前画面，图2..图%d依次对应上面编号的照片。" % (len(cands) + 1)}]
        # 当前帧只送中央 70%，参考照片送中央 85%：弱化另一件产品与共同桌垫的干扰
        cur = self._jpeg_b64(self._center_crop(bgr, 0.70))
        if not cur:
            return None
        parts.append({"type": "image_url",
                      "image_url": {"url": "data:image/jpeg;base64," + cur}})
        for c in cands:
            p = manual_store.photo_path(c["photo"]) or os.path.join(
                config.PHOTO_DIR, c["photo"])
            ref = cv2.imread(p, cv2.IMREAD_COLOR)
            if ref is None:
                return None
            b64 = self._jpeg_b64(self._center_crop(ref, 0.85))
            if not b64:
                return None
            parts.append({"type": "image_url",
                          "image_url": {"url": "data:image/jpeg;base64," + b64}})
        try:
            reply = qa_engine._post(
                config.API_BASE.rstrip("/") + "/chat/completions",
                {"model": config.VISION_MODEL,
                 "messages": [{"role": "user", "content": parts}]},
                qa_engine.api_key(), config.PRODUCT_CLOUD_TIMEOUT)
        except Exception as e:            # noqa: BLE001
            _log("cloud match fail: %s" % e)
            return None
        hit = self._parse_cloud_reply(reply, cands)
        if hit is None:
            _log("cloud match no hit: %r" % str(reply or "")[:80])
        else:
            _log("cloud match hit: %s -> %s (%r)" %
                 (hit["photo"], hit["manual"], str(reply or "")[:80]))
        return hit

    @staticmethod
    def _parse_cloud_reply(reply, cands):
        """严格解析视觉模型回复：只接受唯一、完整的文件名或唯一编号；NONE 一律否定。"""
        text = str(reply or "").strip()
        low = text.lower()
        # 明确否定或含糊时直接否决，绝不从解释文字里猜候选
        if re.search(r"\bnone\b|\bnothing\b|都不匹配|不确定|无法确认|不是同一",
                     low):
            return None
        # 1) 完整文件名精确命中（忽略大小写）
        names = {c["photo"].lower(): c for c in cands}
        found = [c for key, c in names.items() if key in low]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
        # 2) 去扩展名的文件名命中
        stems = {os.path.splitext(c["photo"])[0].lower(): c for c in cands}
        found = [c for key, c in stems.items() if key and key in low]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
        # 3) 独立编号命中（只允许出现一个编号）
        nums = [int(m.group(1)) - 1 for m in
                re.finditer(r"(?:^|\D)([1-9])[.、)）:：]?\s*(?:$|\D)", text)]
        nums = [i for i in nums if 0 <= i < len(cands)]
        if len(set(nums)) == 1:
            return cands[nums[0]]
        return None

    # ---------- 连续投票与切换滞回 ----------

    @staticmethod
    def _visual_top(local):
        """按中心 70% 区域颜色直方图相似度取视觉最优候选；返回 (top, margin)。"""
        if not HAS_CV2 or not local:
            return None, 0.0
        ranked = sorted(local, key=lambda x: -float(x.get("color_sim", 0)))
        top = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        margin = float(top.get("color_sim", 0)) - (
            float(second.get("color_sim", 0)) if second else 0.0)
        if float(top.get("color_sim", 0)) < config.PRODUCT_VISUAL_MIN_SIM \
                or margin < config.PRODUCT_VISUAL_MIN_MARGIN:
            return None, margin
        return top, margin

    def _visual_vote_and_commit(self, local, page, now):
        """颜色特征连续票：ORB 在近距/过曝下退化时，仍能稳定区分不同外观产品。"""
        top, margin = self._visual_top(local)
        if top is None:
            if self._vis_votes:
                _log("visual cand reset (margin=%.3f, was %s x%d)" %
                     (margin, self._vis_cand, self._vis_votes))
            self._vis_cand, self._vis_votes = "", 0
            return False
        manual = top["manual"]
        if manual == self._vis_cand and now - self._vis_first <= config.PRODUCT_MATCH_VOTE_WINDOW:
            self._vis_votes += 1
        else:
            self._vis_cand, self._vis_first, self._vis_votes = manual, now, 1
        need = config.PRODUCT_VISUAL_VOTES
        reason = ""
        if self._vis_votes < need:
            reason = "wait-visual-vote(%d/%d cs=%.2f m=%.2f)" % (
                self._vis_votes, need, top["color_sim"], margin)
        elif now < self._manual_lock_until and manual != self._committed_manual:
            reason = "manual-lock(%.1fs)" % (self._manual_lock_until - now)
        elif (now - self._last_switch_at < config.PRODUCT_SWITCH_COOLDOWN
              and manual != self._committed_manual):
            reason = "cooldown(%.1fs)" % (config.PRODUCT_SWITCH_COOLDOWN -
                                          (now - self._last_switch_at))
        _log("vote visual(%s) cs=%.2f m=%.2f %d/%d -> %r %s" %
             (top["photo"], top["color_sim"], margin,
              self._vis_votes, need, manual, reason or "READY"))
        if reason:
            return False
        self._vis_votes = 0
        self._cloud_cand, self._cloud_votes = "", 0
        self._commit(dict(top, source="visual"), page, now)
        return True

    def _commit(self, hit, page, now):
        """确认切换或持续确认当前说明书。"""
        manual = hit["manual"]
        same = manual == self._committed_manual
        if not same:
            self._committed_manual = manual
            self._last_switch_at = now
        if now - self._last_push_at >= 4.0 or not same:
            self._last_push_at = now
            _log("COMMIT page=%s manual=%r photo=%s source=%s same=%s "
                 "inliers=%s score=%.3f" %
                 (page, manual, hit["photo"], hit["source"], same,
                  hit.get("inliers", 0), float(hit.get("score", 0))))
            if self._push:
                self._push({"type": "product_match", "ok": True,
                            "manual": manual, "photo": hit["photo"],
                            "source": hit["source"],
                            "score": float(hit.get("score", 0)),
                            "inliers": int(hit.get("inliers", 0))})
        else:
            _log("CONFIRM-SAME %r by %s (skip duplicate push)" %
                 (manual, hit["source"]))

    def _orb_vote_and_commit(self, hit, local, page, now):
        """本地 ORB 强匹配连续票；独立统计，不被云端无命中帧清零。"""
        if hit is None:
            if self._cand_votes:
                _log("orb cand reset (no strong, was %s x%d)" %
                     (self._cand_manual, self._cand_votes))
            self._cand_manual = ""
            self._cand_votes = 0
            self._cand_source = ""
            return
        manual, source = hit["manual"], hit["source"]
        if (manual == self._cand_manual and source == self._cand_source
                and now - self._cand_first <= config.PRODUCT_MATCH_VOTE_WINDOW):
            self._cand_votes += 1
        else:
            self._cand_manual, self._cand_source = manual, source
            self._cand_first, self._cand_votes = now, 1
        need = config.PRODUCT_MATCH_VOTES
        reason = ""
        if self._cand_votes < need:
            reason = "wait-orb-vote(%d/%d)" % (self._cand_votes, need)
        elif now < self._manual_lock_until and manual != self._committed_manual:
            reason = "manual-lock(%.1fs)" % (self._manual_lock_until - now)
        elif (now - self._last_switch_at < config.PRODUCT_SWITCH_COOLDOWN
              and manual != self._committed_manual):
            reason = "cooldown(%.1fs)" % (config.PRODUCT_SWITCH_COOLDOWN -
                                          (now - self._last_switch_at))
        _log("vote %s(%s) %d/%d -> %r %s" %
             (source, hit["photo"], self._cand_votes, need, manual,
              reason or "READY"))
        if reason:
            return
        self._cand_votes = 0
        self._cloud_cand, self._cloud_votes = "", 0   # 本地已确认，清掉旧云端票
        self._commit(hit, page, now)

    def _cloud_vote_and_commit(self, hit, local, page, now):
        """云端视觉连续票；独立窗口累计，不被本地 1.5s 无命中帧打断。"""
        if hit is None:
            if self._cloud_votes:
                _log("cloud cand reset (no hit, was %s x%d)" %
                     (self._cloud_cand, self._cloud_votes))
            self._cloud_cand, self._cloud_votes, self._cloud_photo = "", 0, ""
            return
        manual = hit["manual"]
        if (manual == self._cloud_cand
                and now - self._cloud_first <= config.PRODUCT_CLOUD_VOTE_WINDOW):
            self._cloud_votes += 1
        else:
            self._cloud_cand, self._cloud_photo = manual, hit["photo"]
            self._cloud_first, self._cloud_votes = now, 1
        need = config.PRODUCT_CLOUD_VOTES
        vt, _vm = self._visual_top(local)
        reason = ""
        if self._cloud_votes < need:
            reason = "wait-cloud-vote(%d/%d)" % (self._cloud_votes, need)
        elif now < self._manual_lock_until and manual != self._committed_manual:
            reason = "manual-lock(%.1fs)" % (self._manual_lock_until - now)
        elif (now - self._last_switch_at < config.PRODUCT_SWITCH_COOLDOWN
              and manual != self._committed_manual):
            reason = "cooldown(%.1fs)" % (config.PRODUCT_SWITCH_COOLDOWN -
                                          (now - self._last_switch_at))
        elif local and local[0]["manual"] != manual \
                and local[0]["inliers"] >= config.PRODUCT_CLOUD_CONFLICT_INLIERS:
            reason = "cloud-conflict-local(%s in=%s)" % (
                local[0]["manual"], local[0].get("inliers", 0))
        elif local and local[0]["manual"] != manual \
                and local[0]["inliers"] >= config.PRODUCT_CLOUD_AGREE_MIN_INLIERS:
            # 本地几何持续指向另一款（虽未达强阈值）时，云端单方面判定不足以推翻，
            # 避免模型在两件相似产品间偶发误判导致说明书来回切换
            reason = "cloud-vs-local(%s in=%s)" % (
                local[0]["manual"], local[0].get("inliers", 0))
        elif vt is not None and vt["manual"] != manual:
            # 客观颜色证据明确指向另一款时，否决云端语义误判
            reason = "cloud-vs-visual(%s cs=%.2f)" % (vt["manual"], vt["color_sim"])
        _log("vote cloud(%s) %d/%d -> %r top=%s(%s) %s" %
             (hit["photo"], self._cloud_votes, need, manual,
              local[0]["manual"] if local else "-",
              local[0].get("inliers", 0) if local else 0,
              reason or "READY"))
        if reason:
            return
        self._cloud_votes = 0
        self._commit(dict(hit, source="cloud"), page, now)

    # ---------- 调度主循环 ----------

    def _loop(self):
        while not self._stop.is_set():
            with self._q_lock:
                item = self._q.pop(0) if self._q else None
            if item is None:
                self._stop.wait(0.2)
                continue
            try:
                self._process(item)
            except Exception:              # noqa: BLE001
                _log("loop error:\n" + traceback.format_exc())

    def _process(self, item):
        page, bgr = item
        # 界面手动选书或 PC 管理台改了当前说明书 → 同步基准并进入保护期，避免被自动识别抢回
        stored = manual_store.current_manual() or ""
        if stored and stored != self._committed_manual and \
                time.time() - self._last_switch_at > 1.0:
            self.note_manual_selected(stored)
        index = self._refresh_index()
        if not index:
            return                         # 没有已绑定产品照片，不触发识别
        local = self._match_local(bgr, index)
        top = local[0] if local else None
        second = local[1] if len(local) > 1 else None
        strong, why = self._local_strong(local)
        lum = float(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).mean()) if HAS_CV2 else 0.0
        _log("frame top=%s(%s) in=%s g=%s r=%.2f sc=%.3f geo=%s cs=%.2f ls=%.2f | "
             "2nd=%s in=%s cs=%.2f | lum=%.0f | %s" %
             (top["manual"] if top else "-", top["photo"] if top else "-",
              top.get("inliers", 0) if top else 0, top.get("good", 0) if top else 0,
              top.get("ratio", 0) if top else 0, top.get("score", 0) if top else 0,
              top.get("geom_ok", False) if top else False,
              top.get("color_sim", 0) if top else 0,
              top.get("layout_sim", 0) if top else 0,
              second["manual"] if second else "-",
              second.get("inliers", 0) if second else 0,
              second.get("color_sim", 0) if second else 0, lum, why))

        now = time.time()
        self._orb_vote_and_commit(
            dict(top, source="orb" if HAS_CV2 else "numpy") if strong else None,
            local, page, now)
        visual_committed = self._visual_vote_and_commit(local, page, now)

        # 本地无强匹配才做云端复核；云端票独立累计，且不得推翻明确的本地颜色/几何证据
        cloud_hit = None
        if not strong and not visual_committed and \
                config.PRODUCT_CLOUD_CONFIRM and qa_engine.has_api():
            if now - self._last_cloud_at >= config.PRODUCT_CLOUD_INTERVAL:
                self._last_cloud_at = now
                cands = local[:config.PRODUCT_CLOUD_TOPK]
                if len(cands) < config.PRODUCT_CLOUD_TOPK:
                    seen = {c["photo"] for c in cands}
                    for e in index:
                        if e["name"] not in seen:
                            cands.append({"photo": e["name"], "manual": e["manual"],
                                          "good": 0, "inliers": 0, "score": 0})
                        if len(cands) >= config.PRODUCT_CLOUD_TOPK:
                            break
                cloud_hit = self._match_cloud(bgr, cands)
        self._cloud_vote_and_commit(cloud_hit, local, page, time.time())
