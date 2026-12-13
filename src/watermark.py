# -*- coding: utf-8 -*-
"""烧录水印处理：直接把图片最下面那条水印带**裁掉**。

微博有两类图：
  1. 博主没开水印 —— /large/ 拿到的就是干净原图，什么都不用做
  2. 博主开了水印 —— 服务端把「微博 logo + @昵称」烧进所有尺寸（large/original/mw2000 全带），
     换 URL 段没用

之前试过从像素上抹（上下镜像 / 纯色填充），在白底文字海报上会把正文一起毁掉，
或者把上方那行字倒着复制一遍。裁掉是最稳的：水印带本来就在图片最底下，
损失 4~5% 的高度，换来 100% 干净。

**几何按宽度定比例，不是按高度。** 实测 16 张图（690~2000px 宽）拟合：

    宽    实测文字带高   实测底边距
    690   17px(2.5%W)   10px(1.4%W)
    967   23px(2.4%W)   12px(1.2%W)
    1080  27px(2.5%W)   13px(1.2%W)
    1280  31px(2.4%W)   16px(1.3%W)
    1672  46px(2.8%W)   19px(1.1%W)

所以裁掉的高度 = 3.2%W（带高）+ 1.4%W（底边距）+ 4px 余量。
不用 OpenCV：纯 numpy 切片做检测，裁剪是 PIL 原生操作。
"""
from __future__ import annotations

import numpy as np
from PIL import Image

# 水印几何（相对图宽）
BAND_H = 0.032
BOTTOM = 0.014
PAD = 4
LEFT = 0.45          # 昵称最长时实测最左到 55%W，检测框再往左留一截
EDGE_MIN = 0.0015    # 框内高频边缘像素占比超过此值判定有水印（淡水印也压得住）
WHITE_MIN = 200      # 水印文字 / logo 本体是近白色
WHITE_ROWS = 3       # 至少这么多行出现成片近白像素才算有水印


def box_for(size: tuple[int, int]) -> tuple[int, int, int, int]:
    """按图宽算出水印框 (x0, y0, x1, y1)。框一直贴到图片右/下边界。"""
    w, h = size
    band = int(w * BAND_H) + int(w * BOTTOM) + PAD
    band = max(8, min(band, h // 3))       # 极矮的图别把整张都裁了
    return int(w * LEFT), h - band, w, h


def crop_height(size: tuple[int, int]) -> int:
    """要裁掉的底部高度（像素）。"""
    return size[1] - box_for(size)[1]


def _white_rows(arr: np.ndarray, box: tuple[int, int, int, int], width: int) -> int:
    """框内有多少行出现了成片的近白像素（水印文字一行是连着的）。"""
    x0, y0, x1, y1 = box
    sub = arr[y0:y1, x0:x1]
    if sub.size == 0:
        return 0
    white = sub.min(axis=2) > WHITE_MIN
    per_row = white.sum(axis=1)
    return int((per_row >= max(6, int(width * 0.012))).sum())


def detect(img: Image.Image) -> tuple[bool, tuple[int, int, int, int]]:
    """返回 (是否有水印, 水印框)。

    两个条件都要满足：框内有高频边缘（文字是密集边缘），且有成片近白像素
    （纯色浅背景边缘密度高但没有成片近白，不会误判）。
    """
    box = box_for(img.size)
    x0, y0, x1, y1 = box
    if (y1 - y0) < 12 or (x1 - x0) < 40:
        return False, box
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    region = rgb[y0:y1, x0:x1]
    lum = region.mean(axis=2)
    gx = np.abs(np.diff(lum, axis=1))[:-1, :]
    gy = np.abs(np.diff(lum, axis=0))[:, :-1]
    density = float(((gx + gy) * 0.5 > 9).mean())
    if density <= EDGE_MIN:
        return False, box
    return _white_rows(rgb, box, img.size[0]) >= WHITE_ROWS, box


def remove(img: Image.Image, detect_only: bool = False) -> tuple[Image.Image, bool]:
    """裁掉底部水印带。返回 (处理后的图, 是否检测到水印)。

    检测不到水印时原样返回，不裁。
    """
    has, box = detect(img)
    if not has or detect_only:
        return img, has

    cut = box[1]                     # 保留 [0, cut)，丢掉下面整条
    if cut < 8:
        return img, False
    return img.crop((0, 0, img.size[0], cut)), True
