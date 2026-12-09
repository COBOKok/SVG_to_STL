#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dxf2stl.py — конвертер DXF печатной платы (экспорт EasyEDA/JLCEDA) в STL-рельеф
с графическим интерфейсом: предпросмотр слоёв и выбор, что экспортировать.

Модель рельефа:
  * выбранные слои рисуются чёрным (выступы +0.2 мм), остальное — белое (0 мм)
  * отверстия (слой Hole и/или вырезы) — белые (0 мм)
  * масштаб 1:1 (единицы DXF = мм)
  * результат — watertight-меш, бинарный STL

Запуск GUI:      python dxf2stl.py            (или convert.bat)
Запуск CLI:      python dxf2stl.py input.dxf output.stl --layers TopLayer --height 0.2
"""

import argparse
import os
import re
import sys
import threading

import numpy as np
from PIL import Image, ImageDraw

import ezdxf
from shapely.geometry import Polygon, Point
from shapely.ops import unary_union
from skimage import measure
import trimesh

# ---------------------- настройки по умолчанию ----------------------
PX_PER_MM = 50
SUPERSCALE = 2
BLACK_HEIGHT_MM = 0.2
BASE_HEIGHT_MM = 0.0
SIMPLIFY_MM = 0.01
MIN_AREA_MM2 = 0.01

# Слои в DXF экспорте EasyEDA
LAYER_COPPER = ['TopLayer', 'BottomLayer']
LAYER_PADS = 'Multi-Layer'      # пады и переходные отверстия (медные пояса)
LAYER_HOLES = 'Hole'            # сверловка (вырезы)
LAYER_MASK = ['TopSolderMaskLayer', 'BottomSolderMaskLayer']
LAYER_SILK = ['TopSilkLayer', 'BottomSilkLayer']
LAYER_OUTLINE = 'BoardOutLine'
LAYER_DOC = ['Document', 'Defpoints']

ARC_SEGMENTS = 64               # сегментов на полный круг при растеризации дуг


# ======================= ПАРСИНГ DXF =======================

def dxf_units_to_mm(doc):
    """EasyEDA экспортирует DXF в мм. Проверяем $INSUNITS."""
    try:
        insunits = doc.header.get('$INSUNITS', 0)
        # 4 = mm, 1 = inches, 2 = feet, 5 = cm, 6 = m
        k = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 8: 0.001, 9: 0.0254}.get(insunits, 1.0)
        return k
    except Exception:
        return 1.0


def layer_summary(doc):
    """Статистика по слоям: количество объектов и типов."""
    msp = doc.modelspace()
    from collections import Counter
    info = {}
    for e in msp:
        if e.dxftype() == 'TEXT':
            continue
        layer = e.dxf.layer
        st = info.setdefault(layer, {'count': 0, 'types': Counter()})
        st['count'] += 1
        st['types'][e.dxftype()] += 1
    return info


# ======================= РАСТЕРИЗАЦИЯ =======================

class Rasterizer:
    """Рисует объекты DXF в изображение (чёрное = рельеф)."""

    def __init__(self, doc, px_per_mm, bounds, supersample=2):
        self.doc = doc
        self.ppm = px_per_mm * supersample
        self.ss = supersample
        self.x0, self.y0, self.x1, self.y1 = bounds
        w_mm = self.x1 - self.x0
        h_mm = self.y1 - self.y0
        self.W = max(1, int(round(w_mm * px_per_mm)))
        self.H = max(1, int(round(h_mm * px_per_mm)))
        self.img = Image.new('L', (self.W * supersample, self.H * supersample), 255)
        self.d = ImageDraw.Draw(self.img)

    def px(self, x, y):
        """DXF (мм, Y вверх) -> пиксель (Y вниз)."""
        u = (x - self.x0) * self.ppm
        v = (self.y1 - y) * self.ppm
        return (u, v)

    def poly_pts(self, pts):
        return [self.px(p[0], p[1]) for p in pts]

    def draw_lwpolyline(self, e, color=0):
        pts = list(e.vertices())
        if len(pts) < 2:
            return
        ppx = self.poly_pts(pts)
        w = float(e.dxf.const_width or 0)
        closed = bool(e.closed)
        if closed and len(pts) == 2:
            # капсула-слот из EasyEDA: ширина неизвестна в самом объекте,
            # берём из ARC того же места, либо дефолт 1.0 мм
            w = self._slot_width_mm(pts) or 1.0
        if w > 0:
            wpix = w * self.ppm
            line_pts = ppx if closed else ppx
            self.d.line(line_pts, fill=color, width=max(1, int(round(wpix))), joint='curve')
            # круглые торцы у разомкнутых
            if not closed:
                r = wpix / 2.0
                for p in (ppx[0], ppx[-1]):
                    self.d.ellipse([p[0]-r, p[1]-r, p[0]+r, p[1]+r], fill=color)
                # при замкнутой 2pt-линии торцы даст ellipse ниже (slot)
            if closed and len(pts) == 2:
                r = wpix / 2.0
                for p in ppx:
                    self.d.ellipse([p[0]-r, p[1]-r, p[0]+r, p[1]+r], fill=color)
        else:
            if closed and len(ppx) > 2:
                self.d.polygon(ppx, fill=color)
            else:
                self.d.line(ppx, fill=color, width=1)

    def _slot_width_mm(self, pts):
        """Ищет ARC/CIRCLE Multi-Layer с центром на конце/середине капсулы
        для определения ширины слота."""
        msp = self.doc.modelspace()
        p1, p2 = pts[0], pts[1]
        mid = ((p1[0]+p2[0])/2, (p1[1]+p2[1])/2)
        line_len = np.hypot(p2[0]-p1[0], p2[1]-p1[1])
        best_r = None
        for e in msp.query('ARC[layer=="Multi-Layer"]'):
            c = (e.dxf.center.x, e.dxf.center.y)
            for p in (p1, p2, mid):
                if np.hypot(c[0]-p[0], c[1]-p[1]) < 0.01:
                    # радиус ARC = полуширина слота
                    if e.dxf.radius > line_len / 2:
                        best_r = max(best_r or 0, e.dxf.radius * 2)
        return best_r

    def draw_circle(self, e, color=0):
        c = self.px(e.dxf.center.x, e.dxf.center.y)
        r = e.dxf.radius * self.ppm
        self.d.ellipse([c[0]-r, c[1]-r, c[0]+r, c[1]+r], fill=color)

    def draw_arc(self, e, color=0, stroke_mm=None):
        c = self.px(e.dxf.center.x, e.dxf.center.y)
        r = e.dxf.radius * self.ppm
        sa, ea = float(e.dxf.start_angle), float(e.dxf.end_angle)
        if ea <= sa:
            ea += 360
        # Полная отрисовка дуги полигоном (толщина = 0.254 мм или const_width)
        w_mm = stroke_mm if stroke_mm is not None else float(getattr(e.dxf, 'const_width', 0) or 0.254)
        if w_mm <= 0:
            w_mm = 0.254
        n = max(8, int(ARC_SEGMENTS * (ea - sa) / 360))
        # внешний и внутренний контур дуги (кольцо)
        outer, inner = [], []
        for i in range(n + 1):
            a = np.radians(sa + (ea - sa) * i / n)
            outer.append((e.dxf.center.x + e.dxf.radius * np.cos(a),
                          e.dxf.center.y + e.dxf.radius * np.sin(a)))
            rin = e.dxf.radius - w_mm / 2
            rout = e.dxf.radius + w_mm / 2
            inner.append((e.dxf.center.x + rin * np.cos(a),
                          e.dxf.center.y + rin * np.sin(a)))
            outer[-1] = (e.dxf.center.x + rout * np.cos(a),
                         e.dxf.center.y + rout * np.sin(a))
        ring = outer + inner[::-1]
        if len(ring) > 2:
            self.d.polygon(self.poly_pts(ring), fill=color)

    def draw_hatch(self, e, color=0):
        for path in e.paths:
            if hasattr(path, 'vertices'):
                vs = list(path.vertices)
                if len(vs) == 2:
                    # слот (2 точки): в EasyEDA это диаметральная линия-заполнитель
                    # пада (длина = 2*R), а не самостоятельная фигура. Ширину
                    # восстанавливаем из ARC/CIRCLE рядом; иначе — тонкая линия.
                    ppx = self.poly_pts([(float(vs[0][0]), float(vs[0][1])),
                                         (float(vs[1][0]), float(vs[1][1]))])
                    w = self._slot_width_mm([(float(vs[0][0]), float(vs[0][1])),
                                             (float(vs[1][0]), float(vs[1][1]))])
                    if w:
                        wpix = w * self.ppm
                        self.d.line(ppx, fill=color, width=max(1, int(round(wpix))))
                        r = wpix / 2
                        for p in ppx:
                            self.d.ellipse([p[0]-r, p[1]-r, p[0]+r, p[1]+r], fill=color)
                    else:
                        self.d.line(ppx, fill=color, width=1)
                elif len(vs) > 2 and path.is_closed:
                    self.d.polygon(self.poly_pts([(float(v[0]), float(v[1])) for v in vs]), fill=color)
            elif hasattr(path, 'edges'):
                # EdgePath: собираем полигон из граней
                pts = []
                for ed in path.edges:
                    t = type(ed).__name__
                    if t == 'LineEdge':
                        if not pts:
                            pts.append((ed.start[0], ed.start[1]))
                        pts.append((ed.end[0], ed.end[1]))
                    elif t == 'ArcEdge':
                        sa, ea = ed.start_angle, ed.end_angle
                        if ea <= sa:
                            ea += 360
                        n = max(8, int(ARC_SEGMENTS * (ea - sa) / 360))
                        for i in range(n + 1):
                            a = np.radians(sa + (ea - sa) * i / n)
                            pts.append((ed.center[0] + ed.radius * np.cos(a),
                                        ed.center[1] + ed.radius * np.sin(a)))
                if len(pts) > 2:
                    try:
                        self.d.polygon(self.poly_pts(pts), fill=color)
                    except Exception:
                        pass

    def draw_text(self, e, color=0):
        """Текст рисуем как заполненный прямоугольник по bbox (гравировка опущена)."""
        try:
            insert = e.dxf.insert
            h = e.dxf.height
            text = e.dxf.text or ''
            w = h * 0.6 * max(1, len(text))
            p1 = self.px(insert.x, insert.y + h)
            p2 = self.px(insert.x + w, insert.y)
            self.d.rectangle([p1[0], p1[1], p2[0], p2[1]], fill=color)
        except Exception:
            pass

    def finish(self):
        if self.ss > 1:
            self.img = self.img.resize((self.W, self.H), Image.LANCZOS)
        return self.img


def render_layers(doc, layers_black, layers_hole, px_per_mm, supersample=2):
    """Рисует слои: layers_black — чёрным, layers_hole — белым (вырез).
    Возвращает (img, bounds_mm).

    Особая обработка Multi-Layer (пады/переходные):
      * круги группируются по центру: большой = медный пояс (чёрный),
        малые = отверстия (вырезаются белым)
      * HATCH слоты = продолговатые пады; круглые отверстия в их центрах
        вырезаются белым
      * технические капсулы LWPOLYLINE (2 точки, длиной < 0.2 мм) пропускаются
    """
    msp = doc.modelspace()
    k = dxf_units_to_mm(doc)

    # границы по выбранным слоям (или по BoardOutLine)
    bounds = compute_bounds(doc, layers_black)
    x0, y0, x1, y1 = bounds
    rz = Rasterizer(doc, px_per_mm, bounds, supersample)

    # --- предрасчёт Multi-Layer: тела падов и отверстия ---
    from collections import Counter
    ml_hole_circles = set()   # (cx,cy,r) круги, вырезаемые белым
    ml_synth_holes = []       # (cx,cy,r) отверстия без отдельного CIRCLE
    ml_obround_centers = {}   # (cx,cy) -> (a, b, hole_r, vertical) овальные пады
    if LAYER_PADS in layers_black:
        ml_circles = [(float(e.dxf.center.x), float(e.dxf.center.y),
                       float(e.dxf.radius))
                      for e in msp.query(f'CIRCLE[layer=="{LAYER_PADS}"]')]

        groups = {}
        for cx, cy, r in ml_circles:
            groups.setdefault((round(cx, 3), round(cy, 3)), []).append(r)
        # группы (медный пояс + отверстия): малые круги = отверстия
        for c, rs in groups.items():
            if len(rs) > 1:
                rmax = max(rs)
                for r in rs:
                    if r < rmax - 1e-9:
                        ml_hole_circles.add((c[0], c[1], round(r, 3)))

        # полигональные HATCH-пады
        ml_polys = []
        for e in msp.query(f'HATCH[layer=="{LAYER_PADS}"]'):
            for path in e.paths:
                if hasattr(path, 'vertices'):
                    vs = list(path.vertices)
                    if len(vs) >= 3:
                        pts = [(float(v[0]), float(v[1])) for v in vs]
                        try:
                            poly = Polygon(pts)
                        except Exception:
                            continue
                        if poly.is_empty:
                            continue
                        bx0, by0, bx1, by1 = poly.bounds
                        ml_polys.append((poly, bx1 - bx0, by1 - by0))

        # дуги ML кодируют сверловку падов
        ml_arcs = [(float(e.dxf.center.x), float(e.dxf.center.y),
                    float(e.dxf.radius))
                   for e in msp.query(f'ARC[layer=="{LAYER_PADS}"]')]
        _drills = [r for (_x, _y, r) in ml_arcs if r > 0.1]
        _mode_drill = (Counter(round(r, 3) for r in _drills).most_common(1)[0][0]
                       if _drills else None)

        poly_objs = [p for (p, _w, _h) in ml_polys]

        for poly, w, h in ml_polys:
            a, b = min(w, h), max(w, h)   # a = короткая сторона
            bx0, by0, bx1, by1 = poly.bounds
            cx, cy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0
            inside = [(ccx, ccy, rr) for (ccx, ccy, rr) in ml_circles
                      if poly.contains(Point(ccx, ccy))]
            obround = False
            for (ccx, ccy, rr) in inside:
                d = 2.0 * rr
                if d <= a - 0.05:
                    # круг заметно меньше пада — это сверловка
                    ml_hole_circles.add((round(ccx, 3), round(ccy, 3),
                                         round(rr, 3)))
                elif a + 0.05 < d < b - 0.05:
                    # овальный пад: тело — «стадион», круг — сверловка
                    vertical = h < w
                    ml_obround_centers[(round(cx, 3), round(cy, 3))] = (
                        a, b, rr, vertical)
                    ml_hole_circles.add((round(ccx, 3), round(ccy, 3),
                                         round(rr, 3)))
                    obround = True
            # пад без круга, но со сверловкой, заданной дугами
            if not inside and not obround:
                arcs_in = [r for (ax, ay, r) in ml_arcs
                           if poly.contains(Point(ax, ay))
                           and 0.1 < r < a / 2.0 - 0.01]
                if arcs_in:
                    ml_synth_holes.append((cx, cy, min(arcs_in)))

        # одиночные круглые пады: сверловка из дуг или типового диаметра
        hole_centers = {(round(e.dxf.center.x, 3), round(e.dxf.center.y, 3))
                        for e in msp.query(f'CIRCLE[layer=="{LAYER_HOLES}"]')}
        for c, rs in groups.items():
            if len(rs) != 1:
                continue
            ccx, ccy = c
            rr = rs[0]
            if rr < 0.7:
                continue                       # мелкие: сверловка из слоя Hole
            if c in hole_centers:
                continue                       # отверстие даст слой Hole
            if any(p.contains(Point(ccx, ccy)) for p in poly_objs):
                continue                       # полигональные пады уже обработаны
            cand = [ar for (ax, ay, ar) in ml_arcs
                    if np.hypot(ax - ccx, ay - ccy) < 0.15
                    and 0.1 < ar < rr - 0.01]
            drill = min(cand) if cand else _mode_drill
            if drill and drill < rr - 0.01:
                ml_synth_holes.append((ccx, ccy, drill))

    def is_ml_hole_circle(e):
        """Круг Multi-Layer, который надо вырезать белым."""
        if e.dxf.layer != LAYER_PADS:
            return False
        return (round(float(e.dxf.center.x), 3),
                round(float(e.dxf.center.y), 3),
                round(float(e.dxf.radius), 3)) in ml_hole_circles

    def _is_obround_hatch(hatch_e):
        for path in hatch_e.paths:
            if hasattr(path, 'vertices'):
                vs = list(path.vertices)
                if len(vs) >= 3:
                    xs = [float(v[0]) for v in vs]
                    ys = [float(v[1]) for v in vs]
                    key = (round((min(xs) + max(xs)) / 2.0, 3),
                           round((min(ys) + max(ys)) / 2.0, 3))
                    if key in ml_obround_centers:
                        return True
        return False

    # --- проход 1: чёрные слои ---
    for e in msp:
        t = e.dxftype()
        if t == 'TEXT':
            continue
        layer = e.dxf.layer
        if layer not in layers_black:
            continue
        if t == 'LWPOLYLINE':
            # технические капсулы ML (2 точки, closed, крошечные) пропускаем
            if layer == LAYER_PADS and e.closed and len(list(e.vertices())) == 2:
                vs = list(e.vertices())
                seg = np.hypot(float(vs[1][0]) - float(vs[0][0]),
                               float(vs[1][1]) - float(vs[0][1]))
                if seg < 0.2:
                    continue
            rz.draw_lwpolyline(e)
        elif t == 'CIRCLE':
            if is_ml_hole_circle(e):
                # круг-отверстие: рисуем позже белым (после всех чёрных)
                continue
            rz.draw_circle(e)
        elif t == 'ARC':
            # в Multi-Layer дуги — служебные (кодируют сверловку/половинки
            # круга); сами по себе не рисуются
            if layer == LAYER_PADS:
                continue
            rz.draw_arc(e)
        elif t == 'HATCH':
            drawn = False
            if layer == LAYER_PADS and ml_obround_centers:
                # овальный пад: тело = стадион (прямоугольник + 2 полукруга)
                for path in e.paths:
                    vs = list(getattr(path, 'vertices', []))
                    if len(vs) < 3:
                        continue
                    xs = [float(v[0]) for v in vs]
                    ys = [float(v[1]) for v in vs]
                    key = (round((min(xs) + max(xs)) / 2.0, 3),
                           round((min(ys) + max(ys)) / 2.0, 3))
                    if key not in ml_obround_centers:
                        continue
                    a, b, _hole_r, vertical = ml_obround_centers[key]
                    cx, cy = key
                    R = b / 2.0            # радиус торцов = половина ширины
                    off = a / 2.0          # смещение центров торцов
                    rz.d.polygon(rz.poly_pts([(x, y) for x, y in zip(xs, ys)]),
                                 fill=0)
                    cap_c = ([(cx, cy - off), (cx, cy + off)] if vertical
                             else [(cx - off, cy), (cx + off, cy)])
                    rpix = R * rz.ppm
                    for cxp, cyp in cap_c:
                        pc = rz.px(cxp, cyp)
                        rz.d.ellipse([pc[0]-rpix, pc[1]-rpix,
                                      pc[0]+rpix, pc[1]+rpix], fill=0)
                    drawn = True
            if not drawn:
                rz.draw_hatch(e)
        elif t == 'TEXT':
            rz.draw_text(e)

    # --- проход 2: отверстия ML (поверх медных поясов) ---
    if LAYER_PADS in layers_black:
        for e in msp.query(f'CIRCLE[layer=="{LAYER_PADS}"]'):
            if is_ml_hole_circle(e):
                rz.draw_circle(e, color=255)
        # отверстия круглых падов, заданные дугами
        for cx, cy, dr in ml_synth_holes:
            c = rz.px(cx, cy)
            r = dr * rz.ppm
            rz.d.ellipse([c[0]-r, c[1]-r, c[0]+r, c[1]+r], fill=255)

    # --- проход 3: слой Hole (белым поверх всего) ---
    if layers_hole:
        for e in msp:
            t = e.dxftype()
            if t == 'TEXT':
                continue
            if e.dxf.layer in layers_hole:
                if t == 'CIRCLE':
                    rz.draw_circle(e, color=255)
                elif t == 'LWPOLYLINE':
                    rz.draw_lwpolyline(e, color=255)
                elif t == 'ARC':
                    rz.draw_arc(e, color=255)
                elif t == 'HATCH':
                    rz.draw_hatch(e, color=255)

    return rz.finish(), bounds


def compute_bounds(doc, layers):
    msp = doc.modelspace()
    xs, ys = [], []

    def add(x, y):
        xs.append(x); ys.append(y)

    # приоритет: BoardOutLine задаёт границы платы
    outline = msp.query(f'LWPOLYLINE[layer=="{LAYER_OUTLINE}"]')
    if len(outline):
        for e in outline:
            for p in e.vertices():
                add(p[0], p[1])
        if not xs:
            pass
        else:
            # небольшой отступ
            return (min(xs) - 0.5, min(ys) - 0.5, max(xs) + 0.5, max(ys) + 0.5)

    # иначе — по всем объектам выбранных слоёв
    for e in msp:
        if e.dxf.layer not in layers:
            continue
        t = e.dxftype()
        try:
            if t == 'CIRCLE' or t == 'ARC':
                add(e.dxf.center.x - e.dxf.radius, e.dxf.center.y - e.dxf.radius)
                add(e.dxf.center.x + e.dxf.radius, e.dxf.center.y + e.dxf.radius)
            elif t == 'LWPOLYLINE':
                for p in e.vertices():
                    add(p[0], p[1])
            elif t == 'HATCH':
                for path in e.paths:
                    if hasattr(path, 'vertices'):
                        for v in path.vertices:
                            add(v[0], v[1])
                    elif hasattr(path, 'edges'):
                        for ed in path.edges:
                            if hasattr(ed, 'start'):
                                add(ed.start[0], ed.start[1])
                            if hasattr(ed, 'end'):
                                add(ed.end[0], ed.end[1])
                            if hasattr(ed, 'center'):
                                add(ed.center[0] - ed.radius, ed.center[1] - ed.radius)
                                add(ed.center[0] + ed.radius, ed.center[1] + ed.radius)
            elif t == 'TEXT':
                add(e.dxf.insert.x, e.dxf.insert.y)
        except Exception:
            pass

    if not xs:
        return (0.0, 0.0, 100.0, 75.0)
    return (min(xs), min(ys), max(xs), max(ys))


# ======================= КОНТУРЫ -> 2D =======================

def image_to_solid2d(img, px_per_mm, simplify_mm):
    arr = np.asarray(img, dtype=np.float64) / 255.0
    H, W = arr.shape
    mm_per_px = 1.0 / px_per_mm

    contours = measure.find_contours(arr, 0.5)
    entries = []
    area_pos = area_neg = 0.0
    for c in contours:
        if len(c) < 3:
            continue
        xs = c[:, 1] * mm_per_px - W * mm_per_px / 2.0
        ys = H * mm_per_px / 2.0 - c[:, 0] * mm_per_px
        ring = np.column_stack([xs, ys])
        p = Polygon(ring)
        if p.area < 1e-12:
            continue
        if not p.is_valid:
            p = p.buffer(0)
        if p.is_empty:
            continue
        x, y = ring[:, 0], ring[:, 1]
        a = 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(np.roll(x, -1), y))
        entries.append((p, a))
        if a >= 0:
            area_pos += p.area
        else:
            area_neg += p.area

    if not entries:
        raise RuntimeError('Контуры не найдены')

    outer_is_ccw = area_pos >= area_neg
    outers = [p for p, a in entries if (a >= 0) == outer_is_ccw]
    holes = [p for p, a in entries if (a >= 0) != outer_is_ccw]

    solid = unary_union(outers)
    if holes:
        solid = solid.difference(unary_union(holes))
    # морфологическое закрытие: убирает точечные касания полигонов
    # (иначе в STL появляются рёбра, общие для 4 граней, — не watertight)
    try:
        solid = solid.buffer(0.01, join_style=1).buffer(-0.01, join_style=1)
    except Exception:
        pass
    if simplify_mm > 0:
        solid = solid.simplify(max(simplify_mm, 0.015))
    return solid


def as_polygons(geom):
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    out = []
    if hasattr(geom, 'geoms'):
        for sub in geom.geoms:
            out.extend(as_polygons(sub))
    return out


def extrude_solid(solid2d, z0, height):
    meshes = []
    for p in as_polygons(solid2d):
        if p.area < MIN_AREA_MM2:
            continue
        m = trimesh.creation.extrude_polygon(p, height)
        m.apply_translation([0, 0, z0])
        meshes.append(m)
    if not meshes:
        raise RuntimeError('Нечего экструзировать')
    mesh = trimesh.util.concatenate(meshes)
    try:
        mesh.merge_vertices()
        mesh.process(validate=True)
    except Exception:
        pass
    return mesh


# ======================= КОНВЕРТАЦИЯ =======================

def convert(doc, layers_black, layers_hole, out_file,
            px_per_mm=PX_PER_MM, height=BLACK_HEIGHT_MM, base=BASE_HEIGHT_MM,
            simplify=SIMPLIFY_MM, save_preview=True):
    t0 = __import__('time').perf_counter()
    img, bounds = render_layers(doc, layers_black, layers_hole, px_per_mm, SUPERSCALE)
    print(f'  холст {img.size[0]}x{img.size[1]} px, границы {bounds}')

    if save_preview:
        base_name = re.sub(r'\.stl$', '', out_file, flags=re.I)
        img.save(base_name + '.preview.png')

    solid2d = image_to_solid2d(img, px_per_mm, simplify)
    polys = as_polygons(solid2d)
    n_holes = sum(len(p.interiors) for p in polys)
    print(f'  полигонов {len(polys)}, отверстий {n_holes}')

    relief = extrude_solid(solid2d, base, height)

    if base > 0:
        x0, y0, x1, y1 = bounds
        plate_poly = Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        plate = extrude_solid(plate_poly, 0.0, base)
        try:
            mesh = trimesh.boolean.union([plate, relief])
        except Exception:
            mesh = trimesh.util.concatenate([plate, relief])
    else:
        mesh = relief
        try:
            mesh.merge_vertices()
            mesh.process(validate=True)
        except Exception:
            pass

    print(f'  треугольников {len(mesh.faces)}, watertight: {mesh.is_watertight}')
    b = mesh.bounds
    print(f'  габариты: X {b[1][0]-b[0][0]:.3f}  Y {b[1][1]-b[0][1]:.3f}  Z {b[1][2]-b[0][2]:.3f} мм')

    mesh.export(out_file)
    size_mb = os.path.getsize(out_file) / 1e6
    print(f'Записан: {out_file} ({size_mb:.2f} МБ)')


# ======================= GUI =======================

def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    from PIL import ImageTk

    root = tk.Tk()
    root.title('DXF -> STL конвертер рельефа')
    root.geometry('1050x780')

    state = {'doc': None, 'fname': None, 'layer_checks': {}}
    photo = {'img': None}          # держим ссылку на PhotoImage (иначе GC удалит)

    # ------------------- переменные параметров -------------------
    holes_var = tk.BooleanVar(value=True)          # вырезать слой Hole
    height_var = tk.StringVar(value='0.2')         # высота чёрного, мм
    base_var = tk.StringVar(value='0')             # подложка, мм
    px_var = tk.StringVar(value='50')              # пикс/мм при экспорте
    status_var = tk.StringVar(value='Откройте DXF файл')

    # ------------------- вспомогательные функции -------------------

    def get_layers_black():
        return [n for n, v in state['layer_checks'].items() if v.get()]

    def get_layers_hole():
        return [LAYER_HOLES] if holes_var.get() else []

    def update_preview():
        if not state['doc']:
            return
        layers_black = get_layers_black()
        layers_hole = get_layers_hole()
        try:
            img = render_layers(state['doc'], layers_black, layers_hole,
                                px_per_mm=10, supersample=2)[0]
        except Exception as ex:
            messagebox.showerror('Ошибка превью', str(ex))
            return
        cw = max(canvas.winfo_width(), 200)
        ch = max(canvas.winfo_height(), 200)
        iw, ih = img.size
        k = min(cw / iw, ch / ih)
        nw, nh = max(1, int(iw * k)), max(1, int(ih * k))
        small = img.resize((nw, nh), Image.BILINEAR)
        photo['img'] = ImageTk.PhotoImage(small)
        canvas.delete('all')
        canvas.create_image(cw // 2, ch // 2, image=photo['img'], anchor='center')

    preview_job = {'after_id': None}

    def update_preview_debounced(*_):
        # отложенное обновление при изменении размера окна (чтобы не тормозило)
        if preview_job['after_id'] is not None:
            root.after_cancel(preview_job['after_id'])
        preview_job['after_id'] = root.after(150, update_preview)

    def build_layer_list():
        for w in layer_frame.winfo_children():
            w.destroy()
        state['layer_checks'] = {}
        info = layer_summary(state['doc'])
        # порядок: медные сверху, затем остальные
        order = LAYER_COPPER + [LAYER_PADS, LAYER_OUTLINE] + LAYER_MASK + \
                LAYER_SILK + [LAYER_HOLES] + LAYER_DOC
        names = [n for n in order if n in info] + \
                [n for n in sorted(info) if n not in order]
        for name in names:
            var = tk.BooleanVar(value=name in LAYER_COPPER + [LAYER_PADS])
            cb = ttk.Checkbutton(layer_frame, text=f'{name} ({info[name]["count"]})',
                                 variable=var, command=update_preview)
            cb.pack(anchor='w')
            state['layer_checks'][name] = var

    def open_file():
        f = filedialog.askopenfilename(
            filetypes=[('DXF файлы', '*.dxf'), ('Все файлы', '*.*')])
        if not f:
            return
        try:
            doc = ezdxf.readfile(f)
        except Exception as ex:
            messagebox.showerror('Ошибка', f'Не удалось открыть DXF:\n{ex}')
            return
        state['doc'] = doc
        state['fname'] = f
        fname_var.set(os.path.basename(f))
        build_layer_list()
        update_preview()
        status_var.set(f'Открыт: {os.path.basename(f)}')

    def do_export():
        if not state['doc']:
            messagebox.showwarning('Нет файла', 'Сначала откройте DXF файл')
            return
        layers_black = get_layers_black()
        if not layers_black:
            messagebox.showwarning('Пусто', 'Выберите хотя бы один слой для рельефа')
            return
        layers_hole = get_layers_hole()
        base_name = re.sub(r'\.dxf$', '', state['fname'], flags=re.I)
        suffix = '_'.join(layers_black)
        out = base_name + '_' + suffix + '.stl'
        try:
            height = float(height_var.get())
            base = float(base_var.get())
            px = float(px_var.get())
        except ValueError:
            messagebox.showerror('Ошибка', 'Параметры должны быть числами')
            return
        if height <= 0:
            messagebox.showerror('Ошибка', 'Высота чёрного должна быть > 0')
            return
        if px < 5 or px > 300:
            messagebox.showerror('Ошибка', 'Пикс/мм: от 5 до 300')
            return

        status_var.set('Конвертация... (окно может подвиснуть)')
        btn_export.configure(state='disabled')
        root.update_idletasks()
        try:
            convert(state['doc'], layers_black, layers_hole, out,
                    px_per_mm=px, height=height, base=base)
            status_var.set(f'Готово: {os.path.basename(out)}')
            messagebox.showinfo('Готово', f'Записан:\n{out}')
        except Exception as ex:
            status_var.set('Ошибка конвертации')
            messagebox.showerror('Ошибка конвертации', str(ex))
        finally:
            btn_export.configure(state='normal')

    # ------------------- построение интерфейса -------------------

    # верхняя панель: файл + статус
    top = ttk.Frame(root, padding=8)
    top.pack(fill='x')
    ttk.Button(top, text='Открыть DXF...', command=open_file).pack(side='left')
    fname_var = tk.StringVar(value='(файл не выбран)')
    ttk.Label(top, textvariable=fname_var, foreground='#0066cc').pack(side='left', padx=10)

    # левая панель: слои
    left = ttk.LabelFrame(root, text='Слои (чёрное = рельеф)', padding=8)
    left.pack(side='left', fill='y', padx=(8, 4), pady=8)

    ttk.Label(left, text='Рисовать чёрным:').pack(anchor='w')
    layer_frame = ttk.Frame(left)
    layer_frame.pack(fill='both', expand=True)

    ttk.Separator(left).pack(fill='x', pady=6)
    ttk.Checkbutton(left, text='Вырезать отверстия (слой Hole)',
                    variable=holes_var, command=update_preview).pack(anchor='w')

    # средняя панель: параметры
    params = ttk.LabelFrame(root, text='Параметры', padding=8)
    params.pack(side='left', fill='y', padx=4, pady=8)

    def add_param(row, label, var):
        ttk.Label(params, text=label).grid(row=row, column=0, sticky='w', pady=2)
        ttk.Entry(params, textvariable=var, width=8).grid(row=row, column=1, padx=4, pady=2)

    add_param(0, 'Высота чёрного, мм:', height_var)
    add_param(1, 'Подложка, мм:', base_var)
    add_param(2, 'Пикс/мм:', px_var)
    ttk.Label(params, text='(50 = точность\n0.02 мм)', foreground='#888').grid(row=3, column=0, columnspan=2, sticky='w')

    # правая панель: превью
    preview_frame = ttk.LabelFrame(root, text='Предпросмотр (чёрное = выступ)', padding=4)
    preview_frame.pack(side='left', fill='both', expand=True, padx=(4, 8), pady=8)

    canvas = tk.Canvas(preview_frame, bg='white', highlightthickness=0)
    canvas.pack(fill='both', expand=True)
    canvas.bind('<Configure>', update_preview_debounced)

    # нижняя панель: кнопки + статус
    btns = ttk.Frame(root, padding=8)
    btns.pack(side='bottom', fill='x')
    btn_export = ttk.Button(btns, text='Экспорт в STL', command=do_export)
    btn_export.pack(side='right', padx=6)
    ttk.Button(btns, text='Обновить превью', command=update_preview).pack(side='right')
    ttk.Label(btns, textvariable=status_var, foreground='#666').pack(side='left')

    root.mainloop()


# ======================= CLI =======================

def main():
    args_cli = [a for a in sys.argv[1:]]

    if not args_cli or args_cli[0].lower() == '--gui':
        run_gui()
        return

    ap = argparse.ArgumentParser(description='DXF (EasyEDA PCB) -> STL рельеф')
    ap.add_argument('input', help='входной .dxf')
    ap.add_argument('output', nargs='?', default=None)
    ap.add_argument('--layers', default='TopLayer,Multi-Layer',
                    help='слои чёрного (через запятую)')
    ap.add_argument('--no-holes', action='store_true', help='не вырезать слой Hole')
    ap.add_argument('--px', type=float, default=PX_PER_MM)
    ap.add_argument('--height', type=float, default=BLACK_HEIGHT_MM)
    ap.add_argument('--base', type=float, default=BASE_HEIGHT_MM)
    ap.add_argument('--simplify', type=float, default=SIMPLIFY_MM)
    args = ap.parse_args()

    doc = ezdxf.readfile(args.input)
    layers_black = [s.strip() for s in args.layers.split(',') if s.strip()]
    layers_hole = [] if args.no_holes else [LAYER_HOLES]
    out = args.output or re.sub(r'\.dxf$', '', args.input, flags=re.I) + '.stl'

    print(f'Чтение: {args.input}')
    info = layer_summary(doc)
    for name in layers_black + layers_hole:
        if name in info:
            print(f'  слой {name}: {info[name]["count"]} объектов')
    convert(doc, layers_black, layers_hole, out,
            px_per_mm=args.px, height=args.height, base=args.base, simplify=args.simplify)


if __name__ == '__main__':
    main()
