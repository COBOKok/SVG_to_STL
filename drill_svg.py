#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
drill_svg.py — генератор G-code для сверловки отверстий и обрезки по контуру
печатной платы по SVG (EasyEDA).

Отверстия берутся из того же SVG, что и для svg2stl.py (vias, пады, part_hole),
группируются по диаметру. Каждый диаметр — отдельная подпрограмма (блок G-code)
с собственными координатами. В GUI можно выбрать, какие подпрограммы (диаметры)
сверлить. Дополнительно можно обрезать плату по контуру (слой BoardOutLine)
фрезой: со смещением наружу (размер платы сохраняется), по линии или внутрь,
с многопроходной глубиной.

Возможности GUI:
  * выбор стартовой точки / начала координат X0 Y0 (углы, центр, своё смещение);
  * высота подъёма фрезы (безопасный Z);
  * глубина сверления;
  * подача врезания и обороты шпинделя;
  * выбор подпрограмм — галочки по диаметрам отверстий;
  * обрезка по контуру платы: диаметр фрезы, смещение, глубина, глубина за
    проход, подача резания и врезания;
  * один файл (подпрограммы подряд, смена инструмента через M0) или
    отдельный файл на каждый диаметр / контур (CUT);
  * предпросмотр платы с отверстиями, контуром обрезки и текста G-code.
В конце каждой подпрограммы и в конце программы фреза поднимается на
безопасный Z и возвращается в начало координат (X0 Y0).

Запуск GUI:   python drill_svg.py [file.svg]   (или перетащить SVG на drill.bat)
Запуск CLI:   python drill_svg.py file.svg --out file.nc
              [--origin bottom-left|bottom-right|top-left|top-right|center|custom]
              [--origin-x 0] [--origin-y 0]
              [--safe-z 5] [--depth 1.8] [--feed 120] [--spindle 10000]
              [--drills 0.3,0.8] [--tol 0.02] [--split] [--list]
              [--cut] [--no-drills] [--cut-depth 1.8] [--cut-step 0.6]
              [--cut-feed 300] [--cut-plunge-feed 60] [--cut-tool 0.8]
              [--cut-offset outside|center|inside] [--merge]
"""

import argparse
import math
import os
import re
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

# ---------------------- настройки по умолчанию ----------------------
GROUP_TOL_MM = 0.02       # объединять отверстия с диаметрами в пределах ±, мм
DEFAULT_SAFE_Z = 5.0      # безопасная высота подъёма фрезы, мм
DEFAULT_DEPTH = 1.8       # глубина сверления, мм (в G-code уходит в минус)
DEFAULT_FEED = 120.0      # подача врезания (F), мм/мин
DEFAULT_SPINDLE = 10000   # обороты шпинделя (S), об/мин
APPROACH_Z = 0.5          # высота быстрого подвода к поверхности, мм
DEFAULT_CUT_DEPTH = 1.8   # полная глубина обрезки по контуру, мм
DEFAULT_CUT_STEP = 0.6    # глубина за один проход фрезы, мм
DEFAULT_CUT_FEED = 300.0  # подача резания при обрезке, мм/мин
DEFAULT_CUT_PLUNGE = 60.0 # подача вертикального врезания фрезы, мм/мин
DEFAULT_CUT_TOOL = 0.8    # диаметр фрезы для обрезки, мм

ORIGINS = [
    ('bottom-left', 'Нижний левый'),
    ('bottom-right', 'Нижний правый'),
    ('top-left', 'Верхний левый'),
    ('top-right', 'Верхний правый'),
    ('center', 'Центр платы'),
    ('custom', 'Свой (X, Y)'),
]
ORIGIN_EN = {
    'bottom-left': 'bottom-left corner of board',
    'bottom-right': 'bottom-right corner of board',
    'top-left': 'top-left corner of board',
    'top-right': 'top-right corner of board',
    'center': 'board center',
    'custom': 'custom offset from bottom-left corner',
}
CUT_OFFSETS = [
    ('outside', 'Снаружи (размер платы сохраняется)'),
    ('center', 'По линии контура'),
    ('inside', 'Внутри контура'),
]
CUT_OFFSET_EN = {'outside': 'outside', 'center': 'center', 'inside': 'inside'}


# ---------------------- загрузка отверстий из SVG ----------------------

def load_board(svg_file):
    """Читает SVG через svg2stl и возвращает плату с отверстиями в мм.

    Координаты: начало — левый нижний угол контура платы (слой 10),
    X вправо, Y вверх (как у CNC). Если контура нет — габарит по отверстиям.
    """
    import svg2stl

    with open(svg_file, encoding='utf-8') as f:
        svg_text = f.read()

    info = svg2stl.parse_svg_info(svg_text)
    mpu = info['mm_per_unit']
    _copper, hole_ops, outline, _stats = svg2stl.collect_shapes(svg_text)

    raw = []
    for op in hole_ops:
        if op[0] == 'ellipse':
            _, cx, cy, rx, ry, _color = op
            raw.append((cx, cy, (rx + ry) * mpu))
        elif op[0] == 'disc':
            _, pt, rad = op
            raw.append((pt[0], pt[1], 2.0 * rad * mpu))

    # убираем дубли (одинаковый центр и диаметр)
    holes_raw = []
    tol_u = 0.02 / mpu
    for sx, sy, d in raw:
        if any(abs(sx - ux) < tol_u and abs(sy - uy) < tol_u and abs(d - ud) < 0.02
               for ux, uy, ud in holes_raw):
            continue
        holes_raw.append((sx, sy, d))

    # контур платы (слой BoardOutLine)
    outline_polys, out_pts = [], []
    for op in outline:
        if op[0] == 'line':
            outline_polys.append(op[1])
            out_pts.extend(op[1])

    if out_pts:
        sx0 = min(p[0] for p in out_pts)
        sx1 = max(p[0] for p in out_pts)
        sy0 = min(p[1] for p in out_pts)
        sy1 = max(p[1] for p in out_pts)
    elif holes_raw:
        sx0 = min(h[0] for h in holes_raw)
        sx1 = max(h[0] for h in holes_raw)
        sy0 = min(h[1] for h in holes_raw)
        sy1 = max(h[1] for h in holes_raw)
    else:
        raise RuntimeError('В SVG не найдено ни контура платы, ни отверстий')

    width_mm = (sx1 - sx0) * mpu
    height_mm = (sy1 - sy0) * mpu

    def svg_to_board(sx, sy):
        return (sx - sx0) * mpu, (sy1 - sy) * mpu

    outline_mm = [[svg_to_board(x, y) for x, y in poly] for poly in outline_polys]
    holes = []
    for sx, sy, d in holes_raw:
        xb, yb = svg_to_board(sx, sy)
        holes.append({'xb': xb, 'yb': yb, 'd': d})

    return {
        'file': svg_file,
        'width': round(width_mm, 3),
        'height': round(height_mm, 3),
        'outline': outline_mm,
        'holes': holes,
        'mm_per_unit': mpu,
    }


# ---------------------- группировка по диаметрам ----------------------

def group_holes(holes, tol=GROUP_TOL_MM):
    """Группирует отверстия по диаметру (в пределах ±tol мм).

    Возвращает список групп:
        {'d': средний диаметр, 'd_min': ..., 'd_max': ..., 'items': [...]}
    Группы отсортированы по диаметру, отверстия внутри — по Y, затем X.
    """
    ordered = sorted(holes, key=lambda h: h['d'])
    groups = []
    for h in ordered:
        if groups and h['d'] - groups[-1]['d_max'] <= tol:
            g = groups[-1]
            g['_ds'].append(h['d'])
            g['items'].append(h)
            g['d'] = sum(g['_ds']) / len(g['_ds'])
            g['d_min'] = min(g['d_min'], h['d'])
            g['d_max'] = max(g['d_max'], h['d'])
        else:
            groups.append({'d': h['d'], 'd_min': h['d'], 'd_max': h['d'],
                           '_ds': [h['d']], 'items': [h]})
    for g in groups:
        del g['_ds']
        g['items'].sort(key=lambda h: (round(h['yb'], 3), h['xb']))
    return groups


def group_label(g):
    """Подпись диаметра для таблицы: '0.80' или '0.80-0.81'."""
    if g['d_max'] - g['d_min'] > 0.005:
        return f"{g['d_min']:.2f}-{g['d_max']:.2f}"
    return f"{g['d']:.2f}"


def assign_codes(groups):
    """Уникальные коды подпрограмм по минимальному диаметру: D080, D030..."""
    used = set()
    for g in groups:
        base = f'D{int(round(g["d_min"] * 100)):03d}'
        code = base
        n = 1
        while code in used:
            code = base + chr(ord('A') + n)
            n += 1
        used.add(code)
        g['code'] = code
    return groups


def origin_offset(board, origin, ox=0.0, oy=0.0):
    """Смещение X0 Y0 относительно левого нижнего угла платы (мм)."""
    w, h = board['width'], board['height']
    return {
        'bottom-left': (0.0, 0.0),
        'bottom-right': (w, 0.0),
        'top-left': (0.0, h),
        'top-right': (w, h),
        'center': (w / 2.0, h / 2.0),
        'custom': (float(ox), float(oy)),
    }.get(origin, (0.0, 0.0))


# ---------------------- контур обрезки ----------------------

def _signed_area(pts):
    s = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def compute_cut_paths(board, tool_d=0.8, offset_mode='outside'):
    """Строит траектории центра фрезы для обрезки платы по контуру.

    offset_mode:
        'outside' — фреза снаружи контура (размер платы сохраняется);
        'center'  — центр фрезы по линии контура;
        'inside'  — фреза внутри контура.
    Возвращает список замкнутых контуров [[(x, y), ...], ...] в мм
    (координаты платы: от левого нижнего угла, Y вверх).
    """
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    polys = []
    for poly in board.get('outline', []):
        pts = [(float(x), float(y)) for x, y in poly]
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6:
            pts = pts[:-1]
        if len(pts) < 3:
            continue
        p = Polygon(pts)
        if not p.is_valid:
            p = p.buffer(0)
        if not p.is_empty:
            polys.append(p)
    if not polys:
        w, h = board['width'], board['height']
        polys = [Polygon([(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)])]

    geom = unary_union(polys)
    r = float(tool_d) / 2.0
    dist = {'outside': r, 'inside': -r, 'center': 0.0}.get(offset_mode, r)
    if abs(dist) > 1e-9:
        geom = geom.buffer(dist, join_style=1, resolution=8)
    if geom.is_empty:
        return []

    def collect(g):
        out = []
        if g.geom_type == 'Polygon':
            out.append((list(g.exterior.coords), True))
            for ring in g.interiors:
                out.append((list(ring.coords), False))
        elif hasattr(g, 'geoms'):
            for sub in g.geoms:
                out.extend(collect(sub))
        return out

    rings = []
    for coords, exterior in collect(geom):
        pts = [(float(x), float(y)) for x, y in coords]
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6:
            pts = pts[:-1]
        # убираем слишком близкие точки
        clean = [pts[0]]
        for p in pts[1:]:
            if math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 0.005:
                clean.append(p)
        if len(clean) >= 2 and math.hypot(clean[0][0] - clean[-1][0],
                                           clean[0][1] - clean[-1][1]) <= 0.005:
            clean.pop()
        if len(clean) < 3:
            continue
        # направление: снаружи/по линии — по часовой (попутное фрезерование
        # внешнего контура), внутри — против часовой; для отверстий наоборот
        want_cw = (offset_mode != 'inside') if exterior else (offset_mode == 'inside')
        area = _signed_area(clean)
        if (area < 0) != want_cw:
            clean.reverse()
        # старт — ближайшая к левому нижнему углу точка (минимум x + y)
        k = min(range(len(clean)), key=lambda i: clean[i][0] + clean[i][1])
        clean = clean[k:] + clean[:k]
        rings.append(clean)
    return rings


# ---------------------- генерация G-code ----------------------

def fmt(v, nd=3):
    """Форматирование координаты без '-0.000'."""
    if abs(v) < 0.5 * (10 ** (-nd)):
        v = 0.0
    s = f'{v:.{nd}f}'
    if s.startswith('-') and float(s) == 0.0:
        s = s[1:]
    return s


def ascii_comment(s):
    """Комментарий G-code только из ASCII (старые контроллеры не любят UTF-8)."""
    s = s.replace('(', '[').replace(')', ']')
    return s.encode('ascii', 'replace').decode('ascii')


def build_gcode(board, groups, selected_idx, params, origin='bottom-left',
                origin_x=0.0, origin_y=0.0, mode='single', cut=None, merge=False):
    """Генерирует G-code.

    groups       — все группы отверстий (из group_holes + assign_codes)
    selected_idx — индексы выбранных групп (подпрограмм сверловки)
    params       — dict: safe_z, depth, feed, spindle, approach
    mode         — 'single' (один файл со всеми подпрограммами) или
                   'split'  (отдельный файл на каждую группу / контур)
    cut          — None или dict: tool_d, offset ('outside'/'center'/'inside'),
                   depth, step, feed, plunge — обрезка по контуру платы
    merge        — True: все выбранные отверстия сверлятся одним блоком
                   (одним сверлом, без смены инструмента между диаметрами)
    Возвращает dict: {код подпрограммы: текст} (для split) или {'ALL': текст}.
    Коды подпрограмм: диаметр ('D080'), объединённая сверловка — 'DRILL',
    обрезка по контуру — 'CUT'.
    """
    safe_z = float(params['safe_z'])
    depth = abs(float(params['depth']))
    feed = float(params['feed'])
    spindle = int(round(float(params['spindle'])))
    approach = min(float(params.get('approach', APPROACH_Z)), safe_z)

    off_x, off_y = origin_offset(board, origin, origin_x, origin_y)
    sel = [groups[i] for i in selected_idx]
    cut = cut if (cut and cut.get('enabled', True)) else None

    cut_rings = []
    cut_passes = 0
    cut_depth = cut_step = 0.0
    if cut:
        cut_depth = abs(float(cut['depth']))
        cut_step = abs(float(cut['step']))
        cut_rings = compute_cut_paths(board, float(cut['tool_d']),
                                      cut.get('offset', 'outside'))
        cut_passes = max(1, int(math.ceil(cut_depth / cut_step - 1e-9))) if cut_step > 0 else 1

    def header(lines, subtitle):
        lines.append('%')
        lines.append('(PCB DRILLING / CUTTING G-CODE)')
        lines.append(f'(SOURCE: {ascii_comment(os.path.basename(board["file"]))})')
        lines.append(f'(BOARD: {board["width"]:.3f} x {board["height"]:.3f} MM)')
        lines.append(f'(ORIGIN: {ORIGIN_EN.get(origin, origin)})')
        lines.append(f'(SAFE Z: {safe_z:.3f} MM, DRILL DEPTH: {depth:.3f} MM)')
        lines.append(f'(DRILL FEED: {feed:.1f} MM/MIN, SPINDLE: {spindle} RPM)')
        if cut:
            lines.append(f'(CUT: TOOL D={float(cut["tool_d"]):.2f} MM, '
                         f'OFFSET={CUT_OFFSET_EN.get(cut.get("offset", "outside"), "outside")}, '
                         f'DEPTH: {cut_depth:.3f} MM, STEP: {cut_step:.3f} MM, PASSES: {cut_passes})')
            lines.append(f'(CUT FEED: {float(cut["feed"]):.1f} MM/MIN, '
                         f'PLUNGE FEED: {float(cut["plunge"]):.1f} MM/MIN)')
        lines.append(f'({ascii_comment(subtitle)})')
        lines.append('G21 (MM)')
        lines.append('G90 (ABSOLUTE)')
        lines.append('G94 (FEED PER MIN)')
        lines.append('G17 (XY PLANE)')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M5')

    def sub_block(lines, idx, total, grp):
        items = grp['items']
        lines.append('')
        lines.append(f'(=== SUBPROGRAM {idx}/{total}: {grp["code"]} '
                     f'DRILL D={group_label(grp)} MM, {len(items)} HOLES ===)')
        lines.append(f'M3 S{spindle}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        for h in items:
            x = h['xb'] - off_x
            y = h['yb'] - off_y
            lines.append(f'G0 X{fmt(x)} Y{fmt(y)}')
            lines.append(f'G0 Z{fmt(approach)}')
            lines.append(f'G1 Z{fmt(-depth)} F{feed:.1f}')
            lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M5')

    def merged_block(lines):
        """Все выбранные отверстия одним блоком (одно сверло, без M0)."""
        items = []
        for g in sel:
            items.extend(g['items'])
        labels = ', '.join(group_label(g) for g in sel)
        lines.append('')
        lines.append(f'(=== PROGRAM DRILL: ALL SELECTED HOLES, {len(items)} HOLES ===)')
        lines.append(f'(DIAMETERS: {labels} MM - ONE TOOL)')
        lines.append(f'M3 S{spindle}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        for h in items:
            x = h['xb'] - off_x
            y = h['yb'] - off_y
            lines.append(f'G0 X{fmt(x)} Y{fmt(y)}')
            lines.append(f'G0 Z{fmt(approach)}')
            lines.append(f'G1 Z{fmt(-depth)} F{feed:.1f}')
            lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M5')

    def cut_block(lines):
        if not cut or not cut_rings:
            return
        tool_d = float(cut['tool_d'])
        c_feed = float(cut['feed'])
        c_plunge = float(cut['plunge'])
        lines.append('')
        lines.append(f'(=== SUBPROGRAM CUT: BOARD OUTLINE, TOOL D={tool_d:.2f} MM, '
                     f'OFFSET={CUT_OFFSET_EN.get(cut.get("offset", "outside"), "outside").upper()}, '
                     f'DEPTH {cut_depth:.3f} MM, {cut_passes} PASS(ES), '
                     f'{len(cut_rings)} CONTOUR(S) ===)')
        lines.append(f'M3 S{spindle}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        for ring in cut_rings:
            sx = ring[0][0] - off_x
            sy = ring[0][1] - off_y
            lines.append(f'G0 X{fmt(sx)} Y{fmt(sy)}')
            for p in range(1, cut_passes + 1):
                z = -min(cut_depth, cut_step * p) if cut_step > 0 else -cut_depth
                lines.append(f'G0 Z{fmt(approach)}')
                lines.append(f'G1 Z{fmt(z)} F{c_plunge:.1f}')
                for x, y in ring[1:] + [ring[0]]:
                    lines.append(f'G1 X{fmt(x - off_x)} Y{fmt(y - off_y)} F{c_feed:.1f}')
            lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M5')

    def footer(lines):
        lines.append('')
        lines.append('(END OF PROGRAM)')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M30')
        lines.append('%')

    result = {}

    if mode == 'split':
        if merge:
            if sel:
                lines = []
                header(lines, f'PROGRAM DRILL: ALL SELECTED HOLES ({len(sel)} DIAMETERS), ONE TOOL')
                merged_block(lines)
                footer(lines)
                result['DRILL'] = '\n'.join(lines) + '\n'
        else:
            for grp in sel:
                lines = []
                header(lines, f'SUBPROGRAM {grp["code"]}: DRILL D={group_label(grp)} MM, '
                              f'{len(grp["items"])} HOLES')
                sub_block(lines, 1, 1, grp)
                footer(lines)
                result[grp['code']] = '\n'.join(lines) + '\n'
        if cut and cut_rings:
            lines = []
            header(lines, f'SUBPROGRAM CUT: BOARD OUTLINE, TOOL D={float(cut["tool_d"]):.2f} MM, '
                          f'{len(cut_rings)} CONTOUR(S)')
            cut_block(lines)
            footer(lines)
            result['CUT'] = '\n'.join(lines) + '\n'
        return result

    if merge:
        names = (['DRILL'] if sel else []) + (['CUT'] if (cut and cut_rings) else [])
        lines = []
        header(lines, f'PROGRAMS: {len(names)} ({", ".join(names)})')
        total = len(names)
        n = 0
        if sel:
            n += 1
            merged_block(lines)
        if cut and cut_rings:
            n += 1
            if n > 1:
                lines.append('')
                lines.append(f'M0 (CHANGE TOOL: CUT BOARD OUTLINE WITH D={float(cut["tool_d"]):.2f} MM END MILL)')
            cut_block(lines)
        footer(lines)
        result['ALL'] = '\n'.join(lines) + '\n'
        return result

    names = [g['code'] for g in sel] + (['CUT'] if (cut and cut_rings) else [])
    lines = []
    header(lines, f'SUBPROGRAMS: {len(names)} ({", ".join(names)})')
    total = len(names)
    n = 0
    for grp in sel:
        n += 1
        if n > 1:
            lines.append('')
            lines.append(f'M0 (CHANGE TOOL: {grp["code"]} D={group_label(grp)} MM DRILL)')
        sub_block(lines, n, total, grp)
    if cut and cut_rings:
        n += 1
        if n > 1:
            lines.append('')
            lines.append(f'M0 (CHANGE TOOL: CUT BOARD OUTLINE WITH D={float(cut["tool_d"]):.2f} MM END MILL)')
        cut_block(lines)
    footer(lines)
    result['ALL'] = '\n'.join(lines) + '\n'
    return result


def split_filenames(svg_file, codes, out_dir=None):
    """Имена файлов для split-режима: <base>_D080.nc и т.д."""
    base = re.sub(r'\.(svg|nc)$', '', os.path.basename(svg_file), flags=re.I)
    folder = out_dir or os.path.dirname(os.path.abspath(svg_file))
    return {code: os.path.join(folder, f'{base}_{code}.nc') for code in codes}


# ---------------------- CLI ----------------------

def print_groups(board, groups):
    print(f"Плата: {board['width']:.3f} x {board['height']:.3f} мм, "
          f"отверстий {len(board['holes'])}, подпрограмм {len(groups)}")
    print('  №   код   диаметр, мм   кол-во')
    for i, g in enumerate(groups):
        print(f'  [{i:2d}] {g["code"]}  {group_label(g):>11}   {len(g["items"]):3d} отв.')


def select_groups(groups, drills_arg):
    """Индексы групп по списку диаметров (None = все)."""
    if not drills_arg:
        return list(range(len(groups)))
    wanted = [float(x.replace(',', '.')) for x in drills_arg.split(',') if x.strip()]
    idx = []
    for i, g in enumerate(groups):
        for w in wanted:
            if g['d_min'] - 0.01 <= w <= g['d_max'] + 0.01:
                idx.append(i)
                break
    return idx


def make_cut_params(args):
    """dict параметров обрезки из аргументов CLI (или None, если обрезка выкл)."""
    if not getattr(args, 'cut', False):
        return None
    return {
        'enabled': True,
        'tool_d': args.cut_tool,
        'offset': args.cut_offset,
        'depth': args.cut_depth,
        'step': args.cut_step,
        'feed': args.cut_feed,
        'plunge': args.cut_plunge_feed,
    }


def run_cli(args):
    board = load_board(args.input)
    groups = assign_codes(group_holes(board['holes'], args.tol))

    if args.list:
        print_groups(board, groups)
        if args.cut or args.cut_tool:
            rings = compute_cut_paths(board, args.cut_tool, args.cut_offset)
            print(f'  Обрезка по контуру: фреза D={args.cut_tool:.2f} мм, '
                  f'смещение {args.cut_offset}, контуров {len(rings)}, '
                  f'глубина {args.cut_depth:.2f} мм, проходов '
                  f'{max(1, int(math.ceil(args.cut_depth / args.cut_step - 1e-9))) if args.cut_step > 0 else 1}')
        return 0

    cut = make_cut_params(args)
    sel = [] if args.no_drills else select_groups(groups, args.drills)
    if not sel and not cut:
        print('Не выбрано ни одной подпрограммы (--drills) и обрезка выключена (--cut)',
              file=sys.stderr)
        return 1

    params = {
        'safe_z': args.safe_z,
        'depth': args.depth,
        'feed': args.feed,
        'spindle': args.spindle,
        'approach': args.approach,
    }
    kw = dict(origin=args.origin, origin_x=args.origin_x, origin_y=args.origin_y,
              cut=cut, merge=args.merge)

    if args.split:
        if args.merge:
            codes = (['DRILL'] if sel else []) + (['CUT'] if cut else [])
        else:
            codes = [groups[i]['code'] for i in sel]
            if cut:
                codes.append('CUT')
        out_dir = os.path.dirname(os.path.abspath(args.out or args.input))
        if args.out:
            os.makedirs(out_dir, exist_ok=True)
        src_for_names = args.out if args.out else args.input
        files = split_filenames(src_for_names, codes, out_dir)
        res = build_gcode(board, groups, sel, params, mode='split', **kw)
        for code in codes:
            with open(files[code], 'w', encoding='ascii', newline='\n') as f:
                f.write(res[code])
            if code == 'CUT':
                print(f'Записан: {files[code]} (обрезка по контуру)')
            elif code == 'DRILL':
                n = sum(len(groups[i]['items']) for i in sel)
                print(f'Записан: {files[code]} ({n} отв., все одним сверлом)')
            else:
                n = sum(len(groups[i]['items']) for i in sel if groups[i]['code'] == code)
                print(f'Записан: {files[code]} ({n} отв., {code})')
    else:
        out = args.out or (re.sub(r'\.svg$', '', args.input, flags=re.I) + '.nc')
        res = build_gcode(board, groups, sel, params, mode='single', **kw)
        with open(out, 'w', encoding='ascii', newline='\n') as f:
            f.write(res['ALL'])
        total = sum(len(groups[i]['items']) for i in sel)
        extra = ', все одним сверлом' if (args.merge and sel) else ''
        if cut:
            extra += ', + обрезка по контуру'
        print(f'Записан: {out} ({total} отв., подпрограмм {len(sel)}{extra})')
    return 0


# ---------------------- GUI ----------------------

def run_gui(initial_file=None):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title('SVG -> G-code сверловка (CNC)')
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    cx = root.winfo_screenwidth() // 2
    cy = root.winfo_screenheight() // 2
    root.geometry(f'{min(1220, sw - 80)}x{min(800, sh - 110)}+{max(0, cx - 610)}+20')
    root.minsize(900, 560)

    state = {'board': None, 'groups': [], 'selected': []}

    # ------------------- переменные -------------------
    fname_var = tk.StringVar(value='(файл не выбран)')
    status_var = tk.StringVar(value='Откройте SVG файл')
    origin_var = tk.StringVar(value=ORIGINS[0][0])
    ox_var = tk.StringVar(value='0')
    oy_var = tk.StringVar(value='0')
    safe_z_var = tk.StringVar(value=str(DEFAULT_SAFE_Z))
    depth_var = tk.StringVar(value=str(DEFAULT_DEPTH))
    feed_var = tk.StringVar(value=str(DEFAULT_FEED))
    spindle_var = tk.StringVar(value=str(DEFAULT_SPINDLE))
    tol_var = tk.StringVar(value=str(GROUP_TOL_MM))
    mode_var = tk.StringVar(value='single')
    merge_var = tk.BooleanVar(value=False)
    cut_var = tk.BooleanVar(value=False)
    cut_tool_var = tk.StringVar(value=str(DEFAULT_CUT_TOOL))
    cut_offset_label_var = tk.StringVar(value=CUT_OFFSETS[0][1])
    cut_depth_var = tk.StringVar(value=str(DEFAULT_CUT_DEPTH))
    cut_step_var = tk.StringVar(value=str(DEFAULT_CUT_STEP))
    cut_feed_var = tk.StringVar(value=str(DEFAULT_CUT_FEED))
    cut_plunge_var = tk.StringVar(value=str(DEFAULT_CUT_PLUNGE))

    # ------------------- вспомогательные -------------------

    def get_params():
        return {
            'safe_z': float(safe_z_var.get()),
            'depth': float(depth_var.get()),
            'feed': float(feed_var.get()),
            'spindle': float(spindle_var.get()),
            'approach': min(APPROACH_Z, float(safe_z_var.get())),
        }

    def get_cut_offset():
        for key, lab in CUT_OFFSETS:
            if lab == cut_offset_label_var.get():
                return key
        return CUT_OFFSETS[0][0]

    def get_cut():
        """Параметры обрезки по контуру или None."""
        if not cut_var.get():
            return None
        return {
            'enabled': True,
            'tool_d': float(cut_tool_var.get()),
            'offset': get_cut_offset(),
            'depth': float(cut_depth_var.get()),
            'step': float(cut_step_var.get()),
            'feed': float(cut_feed_var.get()),
            'plunge': float(cut_plunge_var.get()),
        }

    def cut_rings_now():
        board = state['board']
        if not board or not cut_var.get():
            return []
        try:
            return compute_cut_paths(board, float(cut_tool_var.get()), get_cut_offset())
        except Exception:
            return []

    def draw_board():
        canvas.delete('all')
        board = state['board']
        if not board:
            return
        cw = max(canvas.winfo_width(), 200)
        ch = max(canvas.winfo_height(), 200)
        margin = 28
        k = min((cw - 2 * margin) / board['width'], (ch - 2 * margin) / board['height'])
        ox = (cw - board['width'] * k) / 2.0
        oy = (ch - board['height'] * k) / 2.0

        def P(x, y):  # доска: Y вверх -> экран: Y вниз
            return ox + x * k, ch - oy - y * k

        for poly in board['outline']:
            pts = []
            for x, y in poly:
                pts.extend(P(x, y))
            if len(pts) >= 4:
                canvas.create_line(*pts, fill='#222', width=2)
        if not board['outline']:
            x0, y0 = P(0, 0)
            x1, y1 = P(board['width'], board['height'])
            canvas.create_rectangle(x0, y1, x1, y0, outline='#222', width=2)

        for i, g in enumerate(state['groups']):
            sel = state['selected'][i] if i < len(state['selected']) else False
            col = '#d62728' if sel else '#bbbbbb'
            for h in g['items']:
                cx, cy = P(h['xb'], h['yb'])
                r = max(2.0, (h['d'] / 2.0) * k)
                canvas.create_oval(cx - r, cy - r, cx + r, cy + r,
                                   outline=col, fill='#ffdddd' if sel else '')

        # контур обрезки фрезой
        for ring in cut_rings_now():
            pts = []
            for x, y in ring + [ring[0]]:
                pts.extend(P(x, y))
            if len(pts) >= 4:
                canvas.create_line(*pts, fill='#ff8c00', width=2, dash=(5, 3))

        try:
            oxm = float(ox_var.get() or 0)
            oym = float(oy_var.get() or 0)
        except ValueError:
            oxm = oym = 0.0
        fx, fy = origin_offset(board, origin_var.get(), oxm, oym)
        pxx, pyy = P(fx, fy)
        canvas.create_line(pxx - 9, pyy, pxx + 9, pyy, fill='#0066cc', width=2)
        canvas.create_line(pxx, pyy - 9, pxx, pyy + 9, fill='#0066cc', width=2)
        canvas.create_oval(pxx - 4, pyy - 4, pxx + 4, pyy + 4, outline='#0066cc')
        canvas.create_text(pxx + 12, pyy - 12, text='X0 Y0', fill='#0066cc', anchor='w')

    def build_current_code():
        board = state['board']
        if not board:
            return None
        sel = [i for i, v in enumerate(state['selected']) if v]
        has_cut = cut_var.get()
        if not sel and not has_cut:
            return None
        try:
            params = get_params()
            cut = get_cut()
            oxm = float(ox_var.get() or 0)
            oym = float(oy_var.get() or 0)
        except ValueError:
            return None
        if params['safe_z'] <= 0 or params['feed'] <= 0 or params['spindle'] <= 0:
            return None
        if sel and params['depth'] <= 0:
            return None
        if cut and (cut['depth'] <= 0 or cut['step'] <= 0 or cut['feed'] <= 0
                    or cut['plunge'] <= 0 or cut['tool_d'] <= 0):
            return None
        kw = dict(origin=origin_var.get(), origin_x=oxm, origin_y=oym, cut=cut,
                  merge=merge_var.get())
        if mode_var.get() == 'split':
            if merge_var.get():
                if not sel:
                    res = build_gcode(board, state['groups'], [], params, mode='split', **kw)
                    return res.get('CUT')
                res = build_gcode(board, state['groups'], sel, params, mode='split', **kw)
                return res.get('DRILL')
            pick = sel[0] if sel else None
            res = build_gcode(board, state['groups'], [pick] if pick is not None else [],
                              params, mode='split', **kw)
            if pick is not None:
                return res[state['groups'][pick]['code']]
            return res.get('CUT')
        res = build_gcode(board, state['groups'], sel, params, mode='single', **kw)
        return res['ALL']

    def update_code_preview(*_):
        if not state['board']:
            return
        code = build_current_code()
        txt = code if code is not None else \
            '(выберите хотя бы одну подпрограмму и проверьте параметры)'
        txt_code.configure(state='normal')
        txt_code.delete('1.0', 'end')
        txt_code.insert('1.0', txt)
        txt_code.configure(state='disabled')

    def refresh_table():
        for iid in tree.get_children():
            tree.delete(iid)
        for i, g in enumerate(state['groups']):
            mark = '☑' if state['selected'][i] else '☐'
            tree.insert('', 'end', iid=str(i),
                        values=(mark, g['code'], group_label(g), len(g['items'])))
        if state['groups']:
            tree.selection_remove(*tree.selection())
        draw_board()
        update_code_preview()
        set_all_btn.configure(state='normal' if state['groups'] else 'disabled')
        clear_btn.configure(state='normal' if state['groups'] else 'disabled')

    def toggle_row(event):
        item = tree.identify_row(event.y)
        if not item:
            return
        i = int(item)
        state['selected'][i] = not state['selected'][i]
        refresh_table()

    def set_all(val):
        state['selected'] = [val] * len(state['groups'])
        refresh_table()

    def regroup():
        board = state['board']
        if not board:
            return
        try:
            tol = max(0.0, float(tol_var.get()))
        except ValueError:
            return
        old_groups = state['groups']
        old_sel = list(state['selected'])
        unselected_d = set()
        for g, s in zip(old_groups, old_sel):
            if not s:
                unselected_d.update(round(it['d'], 3) for it in g['items'])
        groups = assign_codes(group_holes(board['holes'], tol))
        state['groups'] = groups
        state['selected'] = [
            not any(round(it['d'], 3) in unselected_d for it in g['items'])
            for g in groups]
        refresh_table()

    def load_file(f):
        try:
            board = load_board(f)
        except Exception as ex:
            messagebox.showerror('Ошибка', f'Не удалось разобрать SVG:\n{ex}')
            return
        state['board'] = board
        groups = assign_codes(group_holes(board['holes'], float(tol_var.get() or GROUP_TOL_MM)))
        state['groups'] = groups
        state['selected'] = [True] * len(groups)
        fname_var.set(os.path.basename(f))
        status_var.set(f'Плата {board["width"]:.3f} x {board["height"]:.3f} мм, '
                       f'отверстий {len(board["holes"])}, подпрограмм {len(groups)}')
        refresh_table()
        root.after(50, draw_board)

    def open_file():
        f = filedialog.askopenfilename(
            filetypes=[('SVG файлы', '*.svg'), ('Все файлы', '*.*')])
        if f:
            load_file(f)

    def do_generate():
        board = state['board']
        if not board:
            messagebox.showwarning('Нет файла', 'Сначала откройте SVG файл')
            return
        sel = [i for i, v in enumerate(state['selected']) if v]
        has_cut = cut_var.get()
        if not sel and not has_cut:
            messagebox.showwarning('Пусто', 'Выберите хотя бы одну подпрограмму (диаметр) '
                                  'или включите обрезку по контуру')
            return
        try:
            params = get_params()
            cut = get_cut()
            oxm = float(ox_var.get() or 0)
            oym = float(oy_var.get() or 0)
        except ValueError:
            messagebox.showerror('Ошибка', 'Параметры должны быть числами')
            return
        if params['safe_z'] <= 0:
            messagebox.showerror('Ошибка', 'Высота подъёма фрезы должна быть > 0')
            return
        if sel and params['depth'] <= 0:
            messagebox.showerror('Ошибка', 'Глубина сверления должна быть > 0')
            return
        if params['feed'] <= 0 or params['spindle'] <= 0:
            messagebox.showerror('Ошибка', 'Подача и обороты должны быть > 0')
            return
        if cut:
            if cut['tool_d'] <= 0:
                messagebox.showerror('Ошибка', 'Диаметр фрезы для обрезки должен быть > 0')
                return
            if cut['depth'] <= 0 or cut['step'] <= 0:
                messagebox.showerror('Ошибка', 'Глубина и шаг обрезки должны быть > 0')
                return
            if cut['feed'] <= 0 or cut['plunge'] <= 0:
                messagebox.showerror('Ошибка', 'Подачи обрезки должны быть > 0')
                return
            if not compute_cut_paths(board, cut['tool_d'], cut['offset']):
                messagebox.showerror('Ошибка', 'Не удалось построить контур обрезки')
                return

        kw = dict(origin=origin_var.get(), origin_x=oxm, origin_y=oym, cut=cut,
                  merge=merge_var.get())
        if mode_var.get() == 'split':
            folder = filedialog.askdirectory(title='Куда сохранить подпрограммы (.nc)')
            if not folder:
                return
            if merge_var.get():
                codes = (['DRILL'] if sel else []) + (['CUT'] if cut else [])
            else:
                codes = [state['groups'][i]['code'] for i in sel]
                if cut:
                    codes.append('CUT')
            files = split_filenames(board['file'], codes, folder)
            try:
                res = build_gcode(board, state['groups'], sel, params, mode='split', **kw)
                for code in codes:
                    with open(files[code], 'w', encoding='ascii', newline='\n') as f:
                        f.write(res[code])
            except Exception as ex:
                messagebox.showerror('Ошибка записи', str(ex))
                return
            status_var.set(f'Записано файлов: {len(codes)} в {folder}')
            messagebox.showinfo('Готово', f'Записано подпрограмм: {len(codes)}\n{folder}')
        else:
            base = re.sub(r'\.svg$', '', board['file'], flags=re.I)
            out = filedialog.asksaveasfilename(
                title='Сохранить G-code',
                initialdir=os.path.dirname(board['file']),
                initialfile=os.path.basename(base) + '.nc',
                defaultextension='.nc',
                filetypes=[('G-code', '*.nc'), ('Все файлы', '*.*')])
            if not out:
                return
            try:
                res = build_gcode(board, state['groups'], sel, params, mode='single', **kw)
                with open(out, 'w', encoding='ascii', newline='\n') as f:
                    f.write(res['ALL'])
            except Exception as ex:
                messagebox.showerror('Ошибка записи', str(ex))
                return
            total = sum(len(state['groups'][i]['items']) for i in sel)
            extra = ' + обрезка по контуру' if cut else ''
            if merge_var.get() and sel:
                extra += ', одним сверлом'
            status_var.set(f'Готово: {os.path.basename(out)} ({total} отв.{extra})')
            messagebox.showinfo('Готово', f'Записан:\n{out}\n\n'
                                f'Отверстий: {total}, подпрограмм: {len(sel)}{extra}')

    # ------------------- интерфейс -------------------

    top = ttk.Frame(root, padding=8)
    top.pack(side='top', fill='x')
    ttk.Button(top, text='Открыть SVG...', command=open_file).pack(side='left')
    ttk.Label(top, textvariable=fname_var, foreground='#0066cc').pack(side='left', padx=10)

    left = ttk.Frame(root, padding=(8, 0, 4, 8))
    left.pack(side='left', fill='y')

    # нижняя панель (заранее, чтобы всегда была видна)
    btns = ttk.Frame(root, padding=8)
    btns.pack(side='bottom', fill='x')
    ttk.Button(btns, text='Сгенерировать G-code...', command=do_generate).pack(side='right', padx=6)
    ttk.Label(btns, textvariable=status_var, foreground='#666').pack(side='left')

    # стартовая точка / начало координат (компактно: выпадающий список + смещение)
    origin_label_var = tk.StringVar(value=ORIGINS[0][1])
    origin_label_to_key = {lab: key for key, lab in ORIGINS}
    f_orig = ttk.LabelFrame(left, text='Стартовая точка (X0 Y0)', padding=6)
    f_orig.pack(fill='x', pady=(0, 6))
    cb_origin = ttk.Combobox(f_orig, textvariable=origin_label_var, state='readonly',
                             values=[lab for _, lab in ORIGINS], width=22)
    cb_origin.pack(fill='x')

    def _on_origin_select(_evt=None):
        origin_var.set(origin_label_to_key.get(origin_label_var.get(), ORIGINS[0][0]))
        draw_board()
        update_code_preview()

    cb_origin.bind('<<ComboboxSelected>>', _on_origin_select)
    origin_label_var.trace_add('write', lambda *_: _on_origin_select())

    row_o = ttk.Frame(f_orig)
    row_o.pack(fill='x', pady=(4, 0))
    ttk.Label(row_o, text='Смещение X:').pack(side='left')
    e_ox = ttk.Entry(row_o, textvariable=ox_var, width=6)
    e_ox.pack(side='left', padx=2)
    ttk.Label(row_o, text='Y:').pack(side='left')
    e_oy = ttk.Entry(row_o, textvariable=oy_var, width=6)
    e_oy.pack(side='left', padx=2)

    # параметры сверления
    f_par = ttk.LabelFrame(left, text='Параметры сверления', padding=6)
    f_par.pack(fill='x', pady=(0, 6))

    def add_par(row, label, var, hint=''):
        ttk.Label(f_par, text=label).grid(row=row, column=0, sticky='w', pady=2)
        ttk.Entry(f_par, textvariable=var, width=8).grid(row=row, column=1, padx=4, pady=2)
        if hint:
            ttk.Label(f_par, text=hint, foreground='#888').grid(row=row, column=2, sticky='w')

    add_par(0, 'Высота подъёма, мм:', safe_z_var)
    add_par(1, 'Глубина сверления, мм:', depth_var)
    add_par(2, 'Подача F, мм/мин:', feed_var)
    add_par(3, 'Шпиндель S, об/мин:', spindle_var)
    add_par(4, 'Объединять ±, мм:', tol_var)

    # обрезка по контуру
    f_cut = ttk.LabelFrame(left, text='Обрезка по контуру платы', padding=6)
    f_cut.pack(fill='x', pady=(0, 6))
    ttk.Checkbutton(f_cut, text='Обрезать плату фрезой (CUT)',
                    variable=cut_var, command=lambda: (draw_board(), update_code_preview())
                    ).grid(row=0, column=0, columnspan=3, sticky='w', pady=(0, 3))

    def add_cut(row, label, var, hint=''):
        ttk.Label(f_cut, text=label).grid(row=row, column=0, sticky='w', pady=1)
        if var is cut_offset_label_var:
            ttk.Combobox(f_cut, textvariable=var, state='readonly',
                         values=[lab for _, lab in CUT_OFFSETS], width=24
                         ).grid(row=row, column=1, columnspan=2, padx=4, pady=1, sticky='w')
        else:
            ttk.Entry(f_cut, textvariable=var, width=8).grid(row=row, column=1, padx=4, pady=1)
        if hint:
            ttk.Label(f_cut, text=hint, foreground='#888').grid(row=row, column=2, sticky='w')

    add_cut(1, 'Фреза D, мм:', cut_tool_var)
    add_cut(2, 'Смещение:', cut_offset_label_var)
    add_cut(3, 'Глубина, мм:', cut_depth_var)
    add_cut(4, 'За проход, мм:', cut_step_var)
    add_cut(5, 'Подача резания:', cut_feed_var)
    add_cut(6, 'Врезание F, мм/мин:', cut_plunge_var)

    # вывод
    f_mode = ttk.LabelFrame(left, text='Вывод', padding=6)
    f_mode.pack(fill='x', pady=(0, 6))
    ttk.Radiobutton(f_mode, text='Один файл (подпрограммы подряд, M0)',
                    variable=mode_var, value='single',
                    command=update_code_preview).pack(anchor='w')
    ttk.Radiobutton(f_mode, text='Отдельный файл на каждый диаметр / CUT',
                    variable=mode_var, value='split',
                    command=update_code_preview).pack(anchor='w')
    ttk.Checkbutton(f_mode, text='Все выбранные — одним сверлом (без M0)',
                    variable=merge_var, command=update_code_preview).pack(anchor='w', pady=(3, 0))

    for v in (safe_z_var, depth_var, feed_var, spindle_var, ox_var, oy_var, mode_var,
              merge_var, cut_tool_var, cut_offset_label_var, cut_depth_var, cut_step_var,
              cut_feed_var, cut_plunge_var):
        v.trace_add('write', lambda *_: update_code_preview())
    for v in (ox_var, oy_var):
        v.trace_add('write', lambda *_: draw_board())
    for v in (cut_tool_var, cut_offset_label_var):
        v.trace_add('write', lambda *_: draw_board())
    tol_var.trace_add('write', lambda *_: (regroup(), draw_board()))

    # центр: таблица + превью
    center = ttk.Frame(root, padding=(4, 0, 4, 8))
    center.pack(side='left', fill='both', expand=True)

    f_tree = ttk.LabelFrame(center, text='Подпрограммы — клик по строке = сверлить/пропустить',
                            padding=4)
    f_tree.pack(fill='x', pady=(0, 6))
    cols = ('sel', 'code', 'diam', 'count')
    tree = ttk.Treeview(f_tree, columns=cols, show='headings', height=8)
    tree.heading('sel', text='Сверлить')
    tree.heading('code', text='Код')
    tree.heading('diam', text='Диаметр, мм')
    tree.heading('count', text='Отверстий')
    tree.column('sel', width=70, anchor='center', stretch=False)
    tree.column('code', width=60, anchor='center', stretch=False)
    tree.column('diam', width=90, anchor='center', stretch=False)
    tree.column('count', width=70, anchor='center', stretch=False)
    tree.pack(fill='x', side='left', expand=True)
    tree.bind('<Button-1>', toggle_row)
    tree.bind('<space>', lambda e: toggle_row(e) if tree.focus() else None)
    trow = ttk.Frame(f_tree)
    trow.pack(side='left', fill='y', padx=(4, 0))
    set_all_btn = ttk.Button(trow, text='Все', width=6, command=lambda: set_all(True))
    set_all_btn.pack(pady=2)
    clear_btn = ttk.Button(trow, text='Ничего', width=6, command=lambda: set_all(False))
    clear_btn.pack(pady=2)

    f_prev = ttk.LabelFrame(center, text='Предпросмотр платы (красные = выбранные)', padding=4)
    f_prev.pack(fill='both', expand=True)
    canvas = tk.Canvas(f_prev, bg='white', highlightthickness=0, width=420, height=300)
    canvas.pack(fill='both', expand=True)
    canvas.bind('<Configure>', lambda *_: draw_board())

    # правая панель: G-code
    right = ttk.LabelFrame(root, text='G-code (предпросмотр)', padding=4)
    right.pack(side='left', fill='both', expand=True, padx=(4, 8), pady=(0, 8))
    txt_code = tk.Text(right, width=34, wrap='none', font=('Consolas', 9))
    txt_code.pack(fill='both', expand=True)
    txt_code.configure(state='disabled')

    if initial_file:
        root.after(100, lambda: load_file(initial_file))

    root.mainloop()


# ---------------------- main ----------------------

def main():
    ap = argparse.ArgumentParser(
        description='SVG (EasyEDA PCB) -> G-code сверловки для CNC')
    ap.add_argument('input', nargs='?', default=None,
                    help='входной .svg (без --out/--list открывается GUI)')
    ap.add_argument('--out', default=None, help='выходной .nc (включает CLI-режим)')
    ap.add_argument('--origin', default='bottom-left',
                    choices=[k for k, _ in ORIGINS], help='начало координат X0 Y0')
    ap.add_argument('--origin-x', type=float, default=0.0, help='смещение X0 (custom)')
    ap.add_argument('--origin-y', type=float, default=0.0, help='смещение Y0 (custom)')
    ap.add_argument('--safe-z', type=float, default=DEFAULT_SAFE_Z,
                    help='высота подъёма фрезы, мм')
    ap.add_argument('--depth', type=float, default=DEFAULT_DEPTH,
                    help='глубина сверления, мм')
    ap.add_argument('--feed', type=float, default=DEFAULT_FEED,
                    help='подача врезания, мм/мин')
    ap.add_argument('--spindle', type=float, default=DEFAULT_SPINDLE,
                    help='обороты шпинделя, об/мин')
    ap.add_argument('--approach', type=float, default=APPROACH_Z,
                    help='высота быстрого подвода к поверхности, мм')
    ap.add_argument('--drills', default=None,
                    help='диаметры через запятую, напр. 0.3,0.8 (по умолч. все)')
    ap.add_argument('--tol', type=float, default=GROUP_TOL_MM,
                    help='объединять диаметры в пределах ±, мм')
    ap.add_argument('--split', action='store_true',
                    help='отдельный файл на каждый диаметр / контур (<имя>_D080.nc)')
    ap.add_argument('--list', action='store_true',
                    help='только показать список подпрограмм и выйти')
    ap.add_argument('--cut', action='store_true',
                    help='добавить обрезку платы по контуру (подпрограмма CUT)')
    ap.add_argument('--no-drills', action='store_true',
                    help='не сверлить отверстия (только обрезка по контуру)')
    ap.add_argument('--cut-depth', type=float, default=DEFAULT_CUT_DEPTH,
                    help='глубина обрезки по контуру, мм')
    ap.add_argument('--cut-step', type=float, default=DEFAULT_CUT_STEP,
                    help='глубина за один проход фрезы, мм')
    ap.add_argument('--cut-feed', type=float, default=DEFAULT_CUT_FEED,
                    help='подача резания при обрезке, мм/мин')
    ap.add_argument('--cut-plunge-feed', type=float, default=DEFAULT_CUT_PLUNGE,
                    help='подача вертикального врезания фрезы, мм/мин')
    ap.add_argument('--cut-tool', type=float, default=DEFAULT_CUT_TOOL,
                    help='диаметр фрезы для обрезки, мм')
    ap.add_argument('--cut-offset', default='outside', choices=[k for k, _ in CUT_OFFSETS],
                    help='смещение фрезы относительно контура')
    ap.add_argument('--merge', action='store_true',
                    help='все выбранные отверстия одним блоком (одним сверлом, без M0)')
    args = ap.parse_args()

    if args.input and (args.out or args.list):
        sys.exit(run_cli(args))

    run_gui(args.input)


if __name__ == '__main__':
    main()
