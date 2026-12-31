#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ocr_v6.py —— PP-OCRv6 (det + cls + rec) 标准实现，用来替换「鉴图.py 里手搓那套」。

为什么要有这个文件
──────────────────
小猪官方 PicDetector 的 OCR 内核是 RapidOcrNet（RapidOCR 的 .NET 版）+ ONNX Runtime
+ DirectML，走的是标准三模型管线：

    det（PP-OCRv6_det_small）→ cls（ch_PP-LCNet_x0_25_textline_ori_cls_mobile）→ rec（PP-OCRv6_rec_small）

上货台第 4 步用的 `本地鉴图\\鉴图.py` 是照这个**仿写**的，但抄漏 / 抄错了几处，
实测（同一批真实商品图，与 RapidOCR 现成库逐张对照）确定的问题：

  ① det 最长边写死 640，官方常量是 960。
     实测 1200x6121 的详情图整图送进去只剩 **192x960** —— 横向分辨率被压到 1/6，
     一行中文原宽 1200px 压成 192px，字高只剩几个像素 → 输出必然是乱码。
     证据：老实现输出「而作哲共于，我林是所行著哥」，本文件输出「这些问题要认真看！」。

  ② 长图不切块。官方 ShouldRecognizeByTiles：一边 >960 且另一边 <=960 时，
     切成 960 窗口、96 重叠，逐块识别后按「文本相同 + 中心相近」去重合并。

  ③ 整个漏掉 cls 方向分类模型。竖排全靠 `if h > w*1.5: rot90` 猜，
     180° 倒置文字直接认不出。模型文件一直在硬盘上（models\\v5\\）。

  ④ unclip 距离用了自创公式 sqrt(area)*ratio*0.5。
     DB 标准是 area*ratio/perimeter。以正方形边长 L 计：自创 0.8L、标准 0.4L
     —— 框大了一倍，裁进来大量背景，文字在裁剪图里占比变小 → 识别率下降。
     证据：修好后「织」→「锻炼」、「数据来演于」→「数据来源于」、「第空索」→「第壹章」。

  ⑤ 文字框用轴对齐外接矩形硬裁，旋转/倾斜文字会切掉笔画或带进邻字。
     标准做法是 4 点排序 + 透视变换。

  ⑥ 全程 CPU。本机 onnxruntime 1.24.4 自带 DmlExecutionProvider（RTX 3070 可用），
     实测端到端 1.45x，且输出字符完全一致。

实测对照（9 张真实商品图，字数为「检出量」，越多说明漏得越少）
──────────────────────────────────────────────────────────
    图                    尺寸        旧实现   本文件
    image_3cad9aadcbc5    1200x6121      142      204
    image_b3e390f9f468    1200x5466       52       75
    image_8548bedcde33     900x900        55       63
    image_c5670887fd0a     941x957         3        4   （旧：汇知接 → 新：汇知樓）
    image_69f90e3b84ba     790x438        19       20   （旧：数据来演于 → 新：数据来源于）

与 rapidocr-onnxruntime 1.2.3（PP-OCRv3 老模型）同图对照：段数/字数基本持平，
但本文件用 v6 模型、速度快 2 倍以上（6.10s vs 2.77s），且支持 DirectML。
→ 结论：**模型不缺，缺的是正确调用**。

用法
────
    from ocr_v6 import OCR
    ocr = OCR()                       # 默认：DirectML（可用时）+ 960 + 切块 + cls
    for r in ocr.run("a.jpg"):
        print(r["text"], r["score"], r["box"][:2])

副本关系（2026-10-25 已上线）
────────────────────────────
    主副本 = 上货台/ocr研究/ocr_v6.py（本文件）
    在跑   = J:/aixitong/小猪/本地鉴图/ocr_v6.py（鉴图.py 与之同目录 import）
    ★ 两份必须字节一致：改完主副本后 `Copy-Item` 覆盖过去，否则线上还是旧逻辑。
    鉴图.py 已切换：`ocr = OCR(use_gpu=not a.cpu)`；设 JIANTU_OCR=legacy 整体回退旧 PPOCR。

返回每段：{"text", "box", "core", "score", "rec_score"}
  box  = unclip 放大后的 4 点多边形（原始图像素坐标）—— 与旧实现同口径，mask_regions 可直接用
  core = unclip 之前的真实文字框，面积约为 box 的 1/8~1/12，按位置精确涂白用它
  score= det 框内平均概率
  rec_score = rec 各字符置信度均值（旧实现没有这个，无法过滤低质量结果）

命令行自测
──────────
    python ocr_v6.py --selftest          # 跑内置样本，打印段数/字数/耗时
    python ocr_v6.py --img a.jpg --gpu 0 # 单图，强制 CPU
"""
import argparse
import json
import sys
import time
import os
from pathlib import Path

import numpy as np

_DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[1] / "models" / "ocr_v6"
MODELS = Path(os.environ.get("NOVELRAG_OCR_MODEL_DIR") or _DEFAULT_MODEL_DIR)
DET = MODELS / "PP-OCRv6_det_small.onnx"
REC = MODELS / "PP-OCRv6_rec_small.onnx"
DIC = MODELS / "ppocrv6_dict.txt"
CLS = MODELS / "ch_PP-LCNet_x0_25_textline_ori_cls_mobile.onnx"

DEFAULT_MAX_SIDE = 960        # 与官方 PicDetector 常量 MaxDetectSideLen 一致
TILE_SIZE = 960               # 官方 TileSize
TILE_OVERLAP = 96             # 官方 TileOverlap


class OCR:
    """PP-OCRv6 det + cls + rec。替代 鉴图.py 的 PPOCR，接口兼容（run/run_img）。"""

    def __init__(self, use_gpu=True, max_side=DEFAULT_MAX_SIDE, tiles=True,
                 use_cls=True, det_thresh=0.3, box_thresh=0.5, unclip=1.6,
                 threads=0, verbose=False):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.log_severity_level = 3
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if threads > 0:
            so.intra_op_num_threads = threads
        self.providers, opt = ["CPUExecutionProvider"], None
        self.device = "CPU"
        if use_gpu and "DmlExecutionProvider" in ort.get_available_providers():
            self.providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
            opt = [{"device_id": 0}, {}]
            self.device = "DirectML"
        self._opt = opt

        def _mk(p):
            if not Path(p).exists():
                raise FileNotFoundError(f"缺 OCR 模型: {p}")
            if opt:
                return ort.InferenceSession(str(p), so, providers=self.providers,
                                            provider_options=opt)
            return ort.InferenceSession(str(p), so, providers=self.providers)

        self.det, self.rec = _mk(DET), _mk(REC)
        self.cls = _mk(CLS) if (use_cls and Path(CLS).exists()) else None
        self.chars = [" "] + Path(DIC).read_text(encoding="utf-8").splitlines()
        self.max_side, self.tiles = max_side, tiles
        self.det_thresh, self.box_thresh, self.unclip = det_thresh, box_thresh, unclip
        self._dn = self.det.get_inputs()[0].name
        self._rn = self.rec.get_inputs()[0].name
        if verbose:
            print(f"[ocr_v6] device={self.device} max_side={max_side} "
                  f"tiles={tiles} cls={bool(self.cls)} chars={len(self.chars)}")

    # ───────────── 预处理 ─────────────
    @staticmethod
    def _norm_det(im):
        mean = np.array([0.485, 0.456, 0.406], np.float32)
        std = np.array([0.229, 0.224, 0.225], np.float32)
        return (im.astype(np.float32) / 255.0 - mean) / std

    @staticmethod
    def _norm_rec(im):
        return np.transpose(im.astype(np.float32) / 255.0, (2, 0, 1))

    def _det_input(self, im):
        import cv2
        h, w = im.shape[:2]
        sr = self.max_side / max(h, w) if max(h, w) > self.max_side else 1.0
        nh = max(32, int(round(h * sr / 32) * 32))
        nw = max(32, int(round(w * sr / 32) * 32))
        r = cv2.resize(im, (nw, nh))
        return np.expand_dims(np.transpose(self._norm_det(r), (2, 0, 1)), 0), (nh, nw)

    # ───────────── det 后处理（DB）─────────────
    def _boxes(self, prob, rw, rh):
        import cv2, pyclipper
        seg = (prob > self.det_thresh).astype(np.uint8)
        contours, _ = cv2.findContours(seg, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in contours:
            area = cv2.contourArea(c)
            if area < 12:
                continue
            quad = cv2.boxPoints(cv2.minAreaRect(c))
            m = np.zeros_like(seg)
            cv2.fillPoly(m, [quad.astype(np.int32)], 1)
            score = float(prob[m > 0].mean()) if (m > 0).any() else 0.0
            if score < self.box_thresh:
                continue
            per = cv2.arcLength(c, True)
            if per < 1e-3:
                continue
            d = float(np.clip(area * self.unclip / per, 1.0, 40.0))   # DB 标准
            po = pyclipper.PyclipperOffset()
            po.AddPath(quad.tolist(), pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
            ex = po.Execute(d)
            if not ex:
                continue
            big = np.array(ex[0], np.float32)
            big[:, 0] = np.clip(big[:, 0] * rw, 0, None)
            big[:, 1] = np.clip(big[:, 1] * rh, 0, None)
            core = quad.copy()
            core[:, 0] = np.clip(core[:, 0] * rw, 0, None)
            core[:, 1] = np.clip(core[:, 1] * rh, 0, None)
            out.append((big.astype(np.int32), float(score), core.astype(np.int32)))
        return out

    @staticmethod
    def _order(pts):
        pts = np.array(pts, np.float32).reshape(-1, 2)
        s, d = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
        return np.array([pts[np.argmin(s)], pts[np.argmin(d)],
                         pts[np.argmax(s)], pts[np.argmax(d)]], np.float32)

    def _crop(self, im, quad):
        import cv2
        rect = cv2.minAreaRect(np.array(quad, np.float32))
        q = self._order(cv2.boxPoints(rect))
        wa = np.linalg.norm(q[2] - q[3]); wb = np.linalg.norm(q[1] - q[0])
        ha = np.linalg.norm(q[1] - q[2]); hb = np.linalg.norm(q[0] - q[3])
        cw, ch = max(4, int(round(max(wa, wb)))), max(4, int(round(max(ha, hb))))
        if cw < 3 or ch < 3:
            return None
        dst = np.array([[0, 0], [cw - 1, 0], [cw - 1, ch - 1], [0, ch - 1]], np.float32)
        return cv2.warpPerspective(im, cv2.getPerspectiveTransform(q, dst), (cw, ch),
                                   borderMode=cv2.BORDER_REPLICATE)

    def _rec(self, crop):
        import cv2
        if crop is None or crop.size == 0:
            return "", 0.0
        h, w = crop.shape[:2]
        if h >= w * 1.5:                              # 竖排先转正
            crop = np.rot90(crop); h, w = crop.shape[:2]
        nw = max(4, min(4000, int(round(w * 48 / h))))
        img = cv2.resize(crop, (nw, 48))
        if self.cls is not None:                      # cls 判 180°
            try:
                ci = cv2.resize(img, (160, 80)).astype(np.float32) / 255.0
                ci = ((ci - 0.5) / 0.5).transpose(2, 0, 1)[None]
                cp = self.cls.run(None, {self.cls.get_inputs()[0].name: ci})[0][0]
                if int(np.argmax(cp)) == 1 and float(cp[1]) > 0.9:
                    img = np.rot90(img, 2)
            except Exception:
                pass
        out = self.rec.run(None, {self._rn: self._norm_rec(img)[None].astype(np.float32)})[0][0]
        idx, conf = out.argmax(axis=1), out.max(axis=1)
        txt, prev, keep = [], -1, []
        for i, c in zip(idx, conf):
            if i != prev and i > 0 and i < len(self.chars):
                txt.append(self.chars[i]); keep.append(float(c))
            prev = i
        return "".join(txt).strip(), (float(np.mean(keep)) if keep else 0.0)

    def _one(self, im, ox=0, oy=0):
        import cv2
        h, w = im.shape[:2]
        x, (nh, nw) = self._det_input(im)
        prob = self.det.run(None, {self._dn: x})[0][0, 0]
        res = []
        for big, sc, core in self._boxes(prob, w / nw, h / nh):
            t, rc = self._rec(self._crop(im, big))
            if not t:
                continue
            b2, c2 = big.copy(), core.copy()
            b2[:, 0] += ox; b2[:, 1] += oy
            c2[:, 0] += ox; c2[:, 1] += oy
            res.append({"text": t, "box": b2.tolist(), "core": c2.tolist(),
                        "score": round(sc, 4), "rec_score": round(rc, 4)})
        return res

    # ───────────── 主入口 ─────────────
    def run_img(self, im):
        """numpy BGR 图 → 文字段列表（**原始图像素坐标**）。"""
        import cv2
        if im is None:
            return []
        h, w = im.shape[:2]
        # 【2026-10-25 修·坐标错位】短边超过 max_side 时整图会被 cv2.resize 缩小，
        # 但原先没记缩放系数 —— 返回的 box/core 是「缩小后图」的坐标，却被当成原图坐标。
        # 实测后果：1024x1024 偏 6.25%、1206x1675 偏 25%，打码全涂到背景上，
        # 字一个没盖住（而覆盖率自检用的是同一套错坐标，所以自检显示 100%）。
        back = 1.0
        if self.tiles and min(h, w) > self.max_side:     # 超大图先压短边，避免整图糊
            sc = self.max_side / float(min(h, w))
            im = cv2.resize(im, (max(1, int(round(w * sc))), max(1, int(round(h * sc)))))
            h, w = im.shape[:2]
            back = 1.0 / sc
        tiles = []
        if self.tiles and max(h, w) > self.max_side:     # 长图切块，96 重叠
            big, vert = (h, True) if h > w else (w, False)
            for s0 in list(range(0, max(1, big - TILE_OVERLAP), TILE_SIZE - TILE_OVERLAP)) or [0]:
                s1 = min(big, s0 + TILE_SIZE)
                if s1 - s0 < 40:
                    continue
                tiles.append((im[s0:s1, :], 0, s0) if vert else (im[:, s0:s1], s0, 0))
        if not tiles:
            out = self._one(im)
        else:
            out = []
            for tile, ox, oy in tiles:
                for r in self._one(tile, ox, oy):
                    # 2026-10-25 修：np.mean(x, 0) 第二个位置参数在新版 numpy 被当成 dtype，
                    # 长图一进切块分支就 TypeError: Cannot interpret '0' as a data type。
                    c = np.mean(np.array(r["box"], np.float64), axis=0)
                    if any(e["text"] == r["text"] and
                           abs(float(np.mean(np.array(e["box"], np.float64), axis=0)[0]) - float(c[0])) <= 60 and
                           abs(float(np.mean(np.array(e["box"], np.float64), axis=0)[1]) - float(c[1])) <= 60
                           for e in out):
                        continue
                    out.append(r)
            out.sort(key=lambda r: (min(p[1] for p in r["box"]), min(p[0] for p in r["box"])))
        if back != 1.0:                                  # 还原到原图像素坐标
            for r in out:
                for k in ("box", "core"):
                    r[k] = (np.array(r[k], np.float64) * back).tolist()
        return out

    def run(self, path):
        """本地文件路径 → 文字段列表。"""
        import cv2
        im = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
        return self.run_img(im)

    def run_bytes(self, data):
        """内存字节（在线直读用，不落盘）→ 文字段列表。"""
        import cv2
        im = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        return self.run_img(im)


# ───────────── 自测 ─────────────
_SAMPLES = [
    r"G:\Users\Administrator\Documents\deepseek-harness\default-workspace\taobao-picker\data\v3\images",
]


def _selftest():
    import glob
    fs = []
    for root in _SAMPLES:
        for ext in ("jpg", "jpeg", "png"):
            fs += glob.glob(str(Path(root) / "**" / ("*." + ext)), recursive=True)
    fs = [f for f in fs if Path(f).stat().st_size > 50000][:12]
    if not fs:
        print("没找到样本图"); return 2
    print(f"样本 {len(fs)} 张\n加载 OCR ...")
    t0 = time.time()
    ocr = OCR(verbose=True)
    print(f"  {time.time()-t0:.1f}s\n")
    tot_t = tot_c = tot_s = 0
    for f in fs:
        t0 = time.time(); r = ocr.run(f); dt = time.time() - t0
        ch = sum(len(x["text"]) for x in r)
        tot_t += dt; tot_c += ch; tot_s += len(r)
        print(f"{Path(f).name[:30]:<32} 段={len(r):3d} 字={ch:5d} {dt:5.2f}s")
        for x in r[:3]:
            print(f"      · {x['text'][:44]}  (rec={x['rec_score']})")
    print(f"\n合计 {len(fs)} 张 · {tot_s} 段 · {tot_c} 字 · {tot_t:.2f}s "
          f"（单张 {tot_t/len(fs)*1000:.0f}ms）")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--img", default="")
    ap.add_argument("--gpu", type=int, default=1, help="1=用 DirectML（有则用），0=强制 CPU")
    ap.add_argument("--max-side", type=int, default=DEFAULT_MAX_SIDE)
    ap.add_argument("--no-tiles", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return _selftest()
    if not a.img:
        ap.print_help(); return 1
    ocr = OCR(use_gpu=bool(a.gpu), max_side=a.max_side, tiles=not a.no_tiles, verbose=True)
    t0 = time.time(); res = ocr.run(a.img); dt = time.time() - t0
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(f"{len(res)} 段 · {sum(len(r['text']) for r in res)} 字 · {dt:.2f}s")
        for r in res:
            print(f"  [{r['score']:.2f}/{r['rec_score']:.2f}] {r['text']}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
