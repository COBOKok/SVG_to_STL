#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
svg2stl.py — конвертер SVG печатной платы (экспорт EasyEDA) в STL-рельеф.

Принцип:
  * SVG растеризуется в ч/б изображение с точным масштабом (мм сохраняются 1:1).
    Медные элементы (дорожки, пады, vias) рисуются чёрным своей реальной толщиной,
    отверстия (pad_hole) — белым. Текст/шелкография (слой 3) и рамка (слой 10)
    не рисуются.
  * Из изображения извлекаются субпиксельно гладкие контуры (marching squares).
  * Контуры объединяются в полиганы (с дырками), экструзия: чёрное = +0.2 мм,
    белое = 0. Результат — watertight-меш, бинарный STL.

Запуск:
    python svg2stl.py input.svg [output.stl] [--px 40] [--height 0.2] [--base 0]

Или перетащите .svg файл на convert.bat
"""

import argparse
import re
import sys
import time

import numpy as np
from PIL import Image, ImageDraw
from shapely.geometry import Polygon
from shapely.ops import unary_union
from skimage import measure
import trimesh

# ---------------------- настройки по умолчанию ----------------------
PX_PER_MM = 50        # разрешение растеризации, точек на мм
SUPERSCALE = 2        # суперсэмплинг отрисовки (сглаживание краёв)
BLACK_HEIGHT_MM = 0.2 # высота чёрных областей над белым, мм
BASE_HEIGHT_MM = 0.0  # толщина подложки под рельефом, мм (0 = только рельеф)
SIMPLIFY_MM = 0.015  # упрощение контуров, мм (0.015 ≈ 24k тр. вместо 850k, без потери вида)
MIN_AREA_MM2 = 0.01   # отсев микроскопических осколков, мм²

COPPER_LAYERS = {"1", "2", "11"}  # медные слои EasyEDA:
#   1 — верхняя медь, 2 — нижняя медь, 11 — сквозные пады/переходные
# слой 3 — шелкография/текст
OUTLINE_LAYERS = {"10"}  # граница (контур) платы — рисуется отдельно


# ---------------------- парсинг SVG ----------------------

def parse_attrs(s):
    return {m.group(1).lower(): m.group(2)
            for m in re.finditer(r'([a-zA-Z_:.-]+)="([^"]*)"', s)}


def fnum(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def parse_points(s):
    vals = [float(v) for v in re.split(r'[\s,]+', s.strip()) if v]
    if len(vals) % 2:
        vals = vals[:-1]
    return [(vals[i], vals[i + 1]) for i in range(0, len(vals), 2)]


def parse_path_d(d):
    """Разбирает SVG path 'd' в список ломаных [(x,y), ...].

    Поддерживает команды M, m, L, l, Z, z (штриховой шрифт EasyEDA использует
    только их). Каждый подпуть (после M) — отдельная ломаная.
    """
    tokens = re.findall(r'[MmLlZz]|[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?', d)
    polys = []
    cur = []
    cx = cy = 0.0
    i = 0
    cmd = 'M'
    while i < len(tokens):
        tok = tokens[i]
        if tok in 'MmLlZz':
            cmd = tok
            i += 1
            if cmd in 'Zz':
                if cur:
                    cur.append(cur[0])
                    polys.append(cur)
                    cur = []
                continue
            continue
        # числа по паре
        if i + 1 >= len(tokens):
            break
        x = float(tokens[i])
        y = float(tokens[i + 1])
        i += 2
        if cmd in 'Mm':
            if cur and len(cur) >= 2:
                polys.append(cur)
            cur = []
            cx, cy = (x, y) if cmd == 'M' else (cx + x, cy + y)
            cur = [(cx, cy)]
            cmd = 'L' if cmd == 'M' else 'l'
        else:  # L / l
            if cmd == 'l':
                cx, cy = cx + x, cy + y
            else:
                cx, cy = x, y
            cur.append((cx, cy))
    if len(cur) >= 2:
        polys.append(cur)
    return polys


def parse_svg_info(svg_text):
    m = re.search(r'<svg[^>]*>', svg_text, re.I)
    if not m:
        raise RuntimeError('Не найден тег <svg>')
    a = parse_attrs(m.group(0))
    vb = [float(x) for x in re.split(r'[\s,]+', (a.get('viewbox') or '').strip()) if x]
    if len(vb) != 4:
        raise RuntimeError('Не найден viewBox в SVG')
    vb_x, vb_y, vb_w, vb_h = vb
    width_mm = fnum((a.get('width') or '').replace('mm', ''), vb_w)
    height_mm = fnum((a.get('height') or '').replace('mm', ''), vb_h)
    mm_per_unit = width_mm / vb_w
    return {
        'vb_x': vb_x, 'vb_y': vb_y, 'vb_w': vb_w, 'vb_h': vb_h,
        'width_mm': width_mm, 'height_mm': height_mm,
        'mm_per_unit': mm_per_unit,
    }


def collect_shapes(svg_text):
    """Собирает графические операции. Возвращает (copper, holes, stats).

    Учитывает вложенность групп EasyEDA: дочерние элементы (<circle>, <ellipse>,
    <polygon>, <polyline>) часто НЕ имеют своего layerid — слой наследуется от
    объемлющего <g>. Vias и пады заданы именно так.

    copper — чёрные операции (медь), holes — белые (сверловка).
    """
    # убираем <style> и <title>, чтобы селекторы не приняли за <g>
    body = re.sub(r'<style[^>]*>.*?</style>', '', svg_text, flags=re.S | re.I)
    body = re.sub(r'<title[^>]*>.*?</title>', '', body, flags=re.S | re.I)

    copper, holes = [], []
    outline = []
    stats = {'polyline': 0, 'polygon': 0, 'circle': 0, 'ellipse': 0,
             'skip_text': 0, 'skip_silk': 0, 'skip_frame': 0, 'holes': 0,
             'via': 0, 'outline': 0}

    token_re = re.compile(
        r'<g\b([^>]*)>|</g>|<(rect|polyline|polygon|circle|ellipse|path)\b([^>]*)>',
        re.I)

    stack = []   # список контекстов групп: (layerid, partid, etype)

    def eff_layer(own):
        if own:
            return own
        for ctx in reversed(stack):
            if ctx[0]:
                return ctx[0]
        return ''

    def in_group(partid):
        return any(ctx[1] == partid for ctx in stack)

    for m in token_re.finditer(body):
        if m.group(0).startswith('</'):
            if stack:
                stack.pop()
            continue
        if m.group(1) is not None:              # открытие <g ...>
            a = parse_attrs(m.group(1))
            stack.append((a.get('layerid', ''),
                          a.get('c_partid', ''),
                          a.get('c_etype', '')))
            if a.get('c_partid') == 'part_via':
                stats['via'] += 1
            continue

        tag = m.group(2).lower()
        a = parse_attrs(m.group(3))
        layer = eff_layer(a.get('layerid', ''))
        etype = (a.get('c_etype') or '').lower()

        # пропускаем фон/рамку/текст
        if tag == 'rect':
            stats['skip_frame'] += 1
            continue

        is_hole = (etype == 'pad_hole') or in_group('part_hole')
        is_pad_shell = (etype == 'pad_shell')
        is_via = in_group('part_via')
        is_copper_layer = layer in COPPER_LAYERS

        # граница платы (слой 10 / BoardOutLine) — контурная линия
        if layer in OUTLINE_LAYERS:
            if tag in ('polyline', 'polygon', 'path'):
                if tag == 'path':
                    polys = parse_path_d(a.get('d', ''))
                else:
                    pts = parse_points(a.get('points', ''))
                    polys = [pts] if len(pts) >= 2 else []
                w = fnum(a.get('stroke-width')) or 1.0
                for poly in polys:
                    if len(poly) >= 2:
                        outline.append(('line', poly, w))
                        stats['outline'] = stats.get('outline', 0) + 1
            continue

        # отверстия рисуем всегда (они белые поверх меди)
        if is_hole:
            if tag in ('circle', 'ellipse'):
                cx, cy = fnum(a.get('cx')), fnum(a.get('cy'))
                if tag == 'circle':
                    rx = ry = fnum(a.get('r'))
                else:
                    rx, ry = fnum(a.get('rx')), fnum(a.get('ry'))
                if rx > 0 and ry > 0:
                    holes.append(('ellipse', cx, cy, rx, ry, 255))
                    stats['holes'] += 1
            elif tag == 'polyline':
                # сверловка, закодированная толстым штрихом короткого отрезка
                pts = parse_points(a.get('points', ''))
                w = fnum(a.get('stroke-width'))
                if len(pts) >= 1 and w > 0:
                    holes.append(('disc', pts[0], w / 2.0))
                    stats['holes'] += 1
            continue

        # медь: только медь-слои
        if not (is_copper_layer or is_via):
            if layer == '3':
                stats['skip_silk'] += 1
            else:
                stats['skip_frame'] += 1
            continue

        if tag == 'polyline':
            w = fnum(a.get('stroke-width'))
            pts = parse_points(a.get('points', ''))
            if len(pts) < 2 or w <= 0:
                continue
            copper.append(('line', pts, w, 0))
            stats['polyline'] += 1

        elif tag == 'polygon':
            pts = parse_points(a.get('points', ''))
            if len(pts) < 3:
                continue
            copper.append(('poly', pts))
            stats['polygon'] += 1

        elif tag in ('circle', 'ellipse'):
            cx, cy = fnum(a.get('cx')), fnum(a.get('cy'))
            if tag == 'circle':
                rx = ry = fnum(a.get('r'))
            else:
                rx, ry = fnum(a.get('rx')), fnum(a.get('ry'))
            if rx <= 0 or ry <= 0:
                continue
            color = 0 if is_pad_shell else 0   # всё медное — чёрное
            copper.append(('ellipse', cx, cy, rx, ry, color))
            stats['circle' if tag == 'circle' else 'ellipse'] += 1

        elif tag == 'path':
            # текст на медном слое: штриховой шрифт EasyEDA (M/L/Z),
            # рисуется линией толщиной stroke-width
            d = a.get('d', '')
            w = fnum(a.get('stroke-width'))
            if not d or w <= 0:
                stats['skip_text'] += 1
                continue
            for poly in parse_path_d(d):
                if len(poly) >= 2:
                    copper.append(('line', poly, w, 0))
            stats['text'] = stats.get('text', 0) + 1

    return copper, holes, outline, stats


# ---------------------- растеризация ----------------------

def render(svg_info, copper, holes, outline, px_per_mm, supersample):
    mpu = svg_info['mm_per_unit']
    ppu = px_per_mm * mpu          # пикселей на единицу viewBox
    W1 = max(1, int(round(svg_info['vb_w'] * ppu)))
    H1 = max(1, int(round(svg_info['vb_h'] * ppu)))
    W2, H2 = W1 * supersample, H1 * supersample

    img = Image.new('L', (W2, H2), 255)  # белый фон
    d = ImageDraw.Draw(img)
    k = ppu * supersample
    ox, oy = svg_info['vb_x'], svg_info['vb_y']

    def P(pt):
        return ((pt[0] - ox) * k, (pt[1] - oy) * k)

    # 1) медь (чёрным)
    for op in copper:
        kind = op[0]
        if kind == 'line':
            _, pts, w_units, color = op
            xy = [P(p) for p in pts]
            wpx = w_units * k
            d.line(xy, fill=color, width=max(1, int(round(wpx))), joint='curve')
            r = wpx / 2.0
            for q in (xy[0], xy[-1]):  # круглые торцы (stroke-linecap: round)
                d.ellipse([q[0] - r, q[1] - r, q[0] + r, q[1] + r], fill=color)
        elif kind == 'poly':
            d.polygon([P(p) for p in op[1]], fill=0)
        elif kind == 'ellipse':
            _, cx, cy, rx, ry, color = op
            (x0, y0), (x1, y1) = P((cx - rx, cy - ry)), P((cx + rx, cy + ry))
            d.ellipse([x0, y0, x1, y1], fill=color)

    # 2) отверстия (белым поверх меди)
    for op in holes:
        kind = op[0]
        if kind == 'ellipse':
            _, cx, cy, rx, ry, color = op
            (x0, y0), (x1, y1) = P((cx - rx, cy - ry)), P((cx + rx, cy + ry))
            d.ellipse([x0, y0, x1, y1], fill=color)
        elif kind == 'disc':
            _, c, rad_units = op
            (cx, cy), rpx = P(c), rad_units * k
            d.ellipse([cx - rpx, cy - rpx, cx + rpx, cy + rpx], fill=255)

    # 3) граница платы (контур, чёрным)
    for op in outline:
        _, pts, w_units = op
        xy = [P(p) for p in pts]
        wpx = max(1, int(round(w_units * k)))
        d.line(xy, fill=0, width=wpx, joint='curve')
        r = wpx / 2.0
        for q in (xy[0], xy[-1]):
            d.ellipse([q[0] - r, q[1] - r, q[0] + r, q[1] + r], fill=0)

    if supersample > 1:
        img = img.resize((W1, H1), Image.LANCZOS)
    return img


# ---------------------- контуры -> 2D-геометрия ----------------------

def image_to_solid2d(img, px_per_mm, simplify_mm):
    arr = np.asarray(img, dtype=np.float64) / 255.0
    H, W = arr.shape
    mm_per_px = 1.0 / px_per_mm

    contours = measure.find_contours(arr, 0.5)
    rings = []
    for c in contours:
        if len(c) < 3:
            continue
        xs = c[:, 1] * mm_per_px - W * mm_per_px / 2.0
        ys = H * mm_per_px / 2.0 - c[:, 0] * mm_per_px  # Y вверх, центр в (0,0)
        rings.append(np.column_stack([xs, ys]))

    def signed_area(r):
        x, y = r[:, 0], r[:, 1]
        return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(np.roll(x, -1), y))

    entries = []
    area_pos = area_neg = 0.0
    for r in rings:
        a = signed_area(r)
        p = Polygon(r)
        if p.area < 1e-12:
            continue
        if not p.is_valid:
            p = p.buffer(0)
        if p.is_empty:
            continue
        entries.append((p, a))
        if a >= 0:
            area_pos += p.area
        else:
            area_neg += p.area

    if not entries:
        raise RuntimeError('Контуры не найдены — проверьте содержимое SVG')

    # Класс ориентации с большей суммарной площадью = внешние контуры,
    # противоположный = дырки (у find_contours ориентация стабильна).
    outer_is_ccw = area_pos >= area_neg
    outers = [p for p, a in entries if (a >= 0) == outer_is_ccw]
    holes = [p for p, a in entries if (a >= 0) != outer_is_ccw]

    solid = unary_union(outers)
    if holes:
        solid = solid.difference(unary_union(holes))
    # морфологическое закрытие: убирает точечные касания полигонов,
    # из-за которых в STL появляются рёбра, общие для 4 граней
    try:
        solid = solid.buffer(0.01, join_style=1).buffer(-0.01, join_style=1)
    except Exception:
        pass
    if simplify_mm > 0:
        solid = solid.simplify(simplify_mm)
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


# ---------------------- экструзия и экспорт ----------------------

def extrude_solid(solid2d, z0, height):
    meshes = []
    for p in as_polygons(solid2d):
        if p.area < MIN_AREA_MM2:
            continue
        m = trimesh.creation.extrude_polygon(p, height)
        m.apply_translation([0, 0, z0])
        meshes.append(m)
    if not meshes:
        raise RuntimeError('Нечего экструзировать — рельеф пуст')
    return trimesh.util.concatenate(meshes)


def print_ascii_preview(img, cols=100):
    W, H = img.size
    rows = max(1, int(round(H / W * cols * 0.45)))
    small = np.asarray(img.resize((cols, rows), Image.BOX))
    for row in small:
        print(''.join('#' if v < 128 else '.' for v in row))


# ---------------------- main ----------------------

def main():
    ap = argparse.ArgumentParser(description='SVG (EasyEDA PCB) -> STL рельеф')
    ap.add_argument('input', nargs='?', default='1.svg', help='входной .svg')
    ap.add_argument('output', nargs='?', default=None, help='выходной .stl')
    ap.add_argument('--px', type=float, default=PX_PER_MM, help='точек на мм (по умолч. 40)')
    ap.add_argument('--height', type=float, default=BLACK_HEIGHT_MM, help='высота чёрного, мм (по умолч. 0.2)')
    ap.add_argument('--base', type=float, default=BASE_HEIGHT_MM, help='толщина подложки, мм (по умолч. 0)')
    ap.add_argument('--simplify', type=float, default=SIMPLIFY_MM, help='упрощение контуров, мм (0 = выкл)')
    ap.add_argument('--no-preview', action='store_true', help='не сохранять preview.png')
    args = ap.parse_args()

    svg_file = args.input
    out_file = args.output or (re.sub(r'\.svg$', '', svg_file, flags=re.I) + '.stl')

    t0 = time.perf_counter()
    print(f'Чтение: {svg_file}')
    with open(svg_file, encoding='utf-8') as f:
        svg_text = f.read()

    info = parse_svg_info(svg_text)
    print(f"  плата: {info['width_mm']:.3f} x {info['height_mm']:.3f} мм "
          f"(viewBox {info['vb_w']} x {info['vb_h']} ед.)")

    shapes, holes, outline, stats = collect_shapes(svg_text)
    print(f"  меди: дорожек {stats['polyline']}, полигонов {stats['polygon']}, "
          f"кругов {stats['circle']}, эллипсов {stats['ellipse']}, "
          f"текста {stats.get('text', 0)}")
    print(f"  отверстий {stats['holes']}, vias {stats['via']}, "
          f"граница платы: {stats.get('outline', 0)} сегм.")
    print(f"  пропущено: шелкография {stats['skip_silk']}, рамка/прочее {stats['skip_frame']}")

    print(f"Растеризация ({args.px:g} px/мм, суперсэмплинг x2)...")
    img = render(info, shapes, holes, [], args.px, SUPERSCALE)
    print(f"  холст {img.size[0]} x {img.size[1]} px")

    if not args.no_preview:
        img.save(out_file.rsplit('.', 1)[0] + '.preview.png')

    print('Извлечение контуров...')
    solid2d = image_to_solid2d(img, args.px, args.simplify)

    # граница платы обрабатывается отдельным изображением, затем объединяется
    # в 2D (иначе внутренность рамки принимается за дырку и вычитает медь)
    if outline:
        img_ol = render(info, [], [], outline, args.px, SUPERSCALE)
        if not args.no_preview:
            img_ol.save(out_file.rsplit('.', 1)[0] + '.preview_outline.png')
        solid_ol = image_to_solid2d(img_ol, args.px, args.simplify)
        solid2d = unary_union([solid2d, solid_ol])

    polys = as_polygons(solid2d)
    n_holes = sum(len(p.interiors) for p in polys)
    print(f"  полигонов {len(polys)}, отверстий {n_holes}")

    print('Экструзия и объединение...')
    relief = extrude_solid(solid2d, args.base, args.height)

    if args.base > 0:
        W2m, H2m = info['width_mm'], info['height_mm']
        plate_poly = Polygon([(-W2m / 2, -H2m / 2), (W2m / 2, -H2m / 2),
                              (W2m / 2, H2m / 2), (-W2m / 2, H2m / 2)])
        plate = extrude_solid(plate_poly, 0.0, args.base)
        try:
            mesh = trimesh.boolean.union([plate, relief])
        except Exception:
            print('  (union не удался — сохраняю как две оболочки)')
            mesh = trimesh.util.concatenate([plate, relief])
    else:
        mesh = relief

    print(f"  треугольников {len(mesh.faces)}, watertight: {mesh.is_watertight}")
    b = mesh.bounds
    print(f"  габариты: X {b[1][0]-b[0][0]:.3f}  Y {b[1][1]-b[0][1]:.3f}  Z {b[1][2]-b[0][2]:.3f} мм")

    mesh.export(out_file)
    import os
    size_mb = os.path.getsize(out_file) / 1e6
    print(f"Записан: {out_file} ({size_mb:.2f} МБ), время {time.perf_counter()-t0:.1f} с")

    if not args.no_preview:
        print('\nВид сверху (# = чёрное, +0.2 мм):')
        print_ascii_preview(img)


if __name__ == '__main__':
    main()
