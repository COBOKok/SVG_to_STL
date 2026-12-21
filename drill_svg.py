#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
drill_svg.py — генератор G-code для сверловки отверстий печатной платы по SVG (EasyEDA).

Отверстия берутся из того же SVG, что и для svg2stl.py (vias, пады, part_hole),
группируются по диаметру. Каждый диаметр — отдельная подпрограмма (блок G-code)
с собственными координатами. В GUI можно выбрать, какие подпрограммы (диаметры)
сверлить.

Возможности GUI:
  * выбор стартовой точки / начала координат X0 Y0 (углы, центр, своё смещение);
  * высота подъёма фрезы (безопасный Z);
  * глубина сверления;
  * подача врезания и обороты шпинделя;
  * выбор подпрограмм — галочки по диаметрам отверстий;
  * один файл (подпрограммы подряд, смена инструмента через M0) или
    отдельный файл на каждый диаметр;
  * предпросмотр платы с отверстиями и текста G-code.
В конце каждой подпрограммы и в конце программы фреза поднимается на
безопасный Z и возвращается в начало координат (X0 Y0).

Запуск GUI:   python drill_svg.py [file.svg]   (или перетащить SVG на drill.bat)
Запуск CLI:   python drill_svg.py file.svg --out file.nc
              [--origin bottom-left|bottom-right|top-left|top-right|center|custom]
              [--origin-x 0] [--origin-y 0]
              [--safe-z 5] [--depth 1.8] [--feed 120] [--spindle 10000]
              [--drills 0.3,0.8] [--tol 0.02] [--split] [--list]
"""

import argparse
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

ORIGINS = [
    ('bottom-left', 'Нижний левый угол платы'),
    ('bottom-right', 'Нижний правый угол платы'),
    ('top-left', 'Верхний левый угол платы'),
    ('top-right', 'Верхний правый угол платы'),
    ('center', 'Центр платы'),
    ('custom', 'Свой (X, Y от нижнего левого угла)'),
]
ORIGIN_EN = {
    'bottom-left': 'bottom-left corner of board',
    'bottom-right': 'bottom-right corner of board',
    'top-left': 'top-left corner of board',
    'top-right': 'top-right corner of board',
    'center': 'board center',
    'custom': 'custom offset from bottom-left corner',
}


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
                origin_x=0.0, origin_y=0.0, mode='single'):
    """Генерирует G-code.

    groups       — все группы отверстий (из group_holes + assign_codes)
    selected_idx — индексы выбранных групп (подпрограмм)
    params       — dict: safe_z, depth, feed, spindle, approach
    mode         — 'single' (один файл со всеми подпрограммами) или
                   'split'  (отдельный файл на каждую группу)
    Возвращает dict: {код подпрограммы: текст} (для split) или {'ALL': текст}.
    """
    safe_z = float(params['safe_z'])
    depth = abs(float(params['depth']))
    feed = float(params['feed'])
    spindle = int(round(float(params['spindle'])))
    approach = min(float(params.get('approach', APPROACH_Z)), safe_z)

    off_x, off_y = origin_offset(board, origin, origin_x, origin_y)
    sel = [groups[i] for i in selected_idx]

    def header(lines, subtitle, only_code=None):
        lines.append('%')
        lines.append('(PCB DRILLING G-CODE)')
        lines.append(f'(SOURCE: {ascii_comment(os.path.basename(board["file"]))})')
        lines.append(f'(BOARD: {board["width"]:.3f} x {board["height"]:.3f} MM)')
        lines.append(f'(ORIGIN: {ORIGIN_EN.get(origin, origin)})')
        lines.append(f'(SAFE Z: {safe_z:.3f} MM, DEPTH: {depth:.3f} MM)')
        lines.append(f'(FEED: {feed:.1f} MM/MIN, SPINDLE: {spindle} RPM)')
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

    def footer(lines):
        lines.append('')
        lines.append('(END OF PROGRAM)')
        lines.append(f'G0 Z{fmt(safe_z)}')
        lines.append('G0 X0.000 Y0.000')
        lines.append('M30')
        lines.append('%')

    result = {}

    if mode == 'split':
        for grp in sel:
            lines = []
            header(lines, f'SUBPROGRAM {grp["code"]}: DRILL D={group_label(grp)} MM, '
                          f'{len(grp["items"])} HOLES')
            sub_block(lines, 1, 1, grp)
            footer(lines)
            result[grp['code']] = '\n'.join(lines) + '\n'
        return result

    lines = []
    names = ', '.join(g['code'] for g in sel)
    header(lines, f'SUBPROGRAMS: {len(sel)} ({names})')
    for n, grp in enumerate(sel, 1):
        if n > 1:
            lines.append('')
            lines.append(f'M0 (CHANGE TOOL: {grp["code"]} D={group_label(grp)} MM DRILL)')
        sub_block(lines, n, len(sel), grp)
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


def run_cli(args):
    board = load_board(args.input)
    groups = assign_codes(group_holes(board['holes'], args.tol))

    if args.list:
        print_groups(board, groups)
        return 0

    sel = select_groups(groups, args.drills)
    if not sel:
        print('Не выбрано ни одной подпрограммы (--drills)', file=sys.stderr)
        return 1

    params = {
        'safe_z': args.safe_z,
        'depth': args.depth,
        'feed': args.feed,
        'spindle': args.spindle,
        'approach': args.approach,
    }
    kw = dict(origin=args.origin, origin_x=args.origin_x, origin_y=args.origin_y)

    if args.split:
        codes = [groups[i]['code'] for i in sel]
        out_dir = os.path.dirname(os.path.abspath(args.out or args.input))
        if args.out:
            os.makedirs(out_dir, exist_ok=True)
        src_for_names = args.out if args.out else args.input
        files = split_filenames(src_for_names, codes, out_dir)
        res = build_gcode(board, groups, sel, params, mode='split', **kw)
        for code in codes:
            with open(files[code], 'w', encoding='ascii', newline='\n') as f:
                f.write(res[code])
            n = sum(len(groups[i]['items']) for i in sel if groups[i]['code'] == code)
            print(f'Записан: {files[code]} ({n} отв., {code})')
    else:
        out = args.out or (re.sub(r'\.svg$', '', args.input, flags=re.I) + '.nc')
        res = build_gcode(board, groups, sel, params, mode='single', **kw)
        with open(out, 'w', encoding='ascii', newline='\n') as f:
            f.write(res['ALL'])
        total = sum(len(groups[i]['items']) for i in sel)
        print(f'Записан: {out} ({total} отв., подпрограмм {len(sel)})')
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

    # ------------------- вспомогательные -------------------

    def get_params():
        return {
            'safe_z': float(safe_z_var.get()),
            'depth': float(depth_var.get()),
            'feed': float(feed_var.get()),
            'spindle': float(spindle_var.get()),
            'approach': min(APPROACH_Z, float(safe_z_var.get())),
        }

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
        if not sel:
            return None
        try:
            params = get_params()
            oxm = float(ox_var.get() or 0)
            oym = float(oy_var.get() or 0)
        except ValueError:
            return None
        if params['safe_z'] <= 0 or params['depth'] <= 0 or params['feed'] <= 0 or params['spindle'] <= 0:
            return None
        if mode_var.get() == 'split':
            res = build_gcode(board, state['groups'], [sel[0]], params,
                              origin=origin_var.get(), origin_x=oxm, origin_y=oym,
                              mode='split')
            return res[state['groups'][sel[0]]['code']]
        res = build_gcode(board, state['groups'], sel, params,
                          origin=origin_var.get(), origin_x=oxm, origin_y=oym,
                          mode='single')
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
        if not sel:
            messagebox.showwarning('Пусто', 'Выберите хотя бы одну подпрограмму (диаметр)')
            return
        try:
            params = get_params()
            oxm = float(ox_var.get() or 0)
            oym = float(oy_var.get() or 0)
        except ValueError:
            messagebox.showerror('Ошибка', 'Параметры должны быть числами')
            return
        if params['safe_z'] <= 0:
            messagebox.showerror('Ошибка', 'Высота подъёма фрезы должна быть > 0')
            return
        if params['depth'] <= 0:
            messagebox.showerror('Ошибка', 'Глубина сверления должна быть > 0')
            return
        if params['feed'] <= 0 or params['spindle'] <= 0:
            messagebox.showerror('Ошибка', 'Подача и обороты должны быть > 0')
            return

        kw = dict(origin=origin_var.get(), origin_x=oxm, origin_y=oym)
        if mode_var.get() == 'split':
            folder = filedialog.askdirectory(title='Куда сохранить подпрограммы (.nc)')
            if not folder:
                return
            codes = [state['groups'][i]['code'] for i in sel]
            files = split_filenames(board['file'], codes, folder)
            try:
                res = build_gcode(board, state['groups'], sel, params, mode='split', **kw)
                for code in codes:
                    with open(files[code], 'w', encoding='ascii', newline='\n') as f:
                        f.write(res[code])
            except Exception as ex:
                messagebox.showerror('Ошибка записи', str(ex))
                return
            status_var.set(f'Записано файлов: {len(sel)} в {folder}')
            messagebox.showinfo('Готово', f'Записано подпрограмм: {len(sel)}\n{folder}')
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
            status_var.set(f'Готово: {os.path.basename(out)} ({total} отв.)')
            messagebox.showinfo('Готово', f'Записан:\n{out}\n\n'
                                f'Отверстий: {total}, подпрограмм: {len(sel)}')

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

    # стартовая точка / начало координат
    f_orig = ttk.LabelFrame(left, text='Стартовая точка (X0 Y0)', padding=6)
    f_orig.pack(fill='x', pady=(0, 6))
    for key, lab in ORIGINS:
        ttk.Radiobutton(f_orig, text=lab, value=key, variable=origin_var,
                        command=lambda: (draw_board(), update_code_preview())).pack(anchor='w')
    row_o = ttk.Frame(f_orig)
    row_o.pack(fill='x', pady=(4, 0))
    ttk.Label(row_o, text='Смещение X:').pack(side='left')
    e_ox = ttk.Entry(row_o, textvariable=ox_var, width=7)
    e_ox.pack(side='left', padx=2)
    ttk.Label(row_o, text='Y:').pack(side='left')
    e_oy = ttk.Entry(row_o, textvariable=oy_var, width=7)
    e_oy.pack(side='left', padx=2)
    ttk.Label(f_orig, text='(для «Свой»; мм от нижн. левого угла)',
              foreground='#888').pack(anchor='w')

    # параметры сверления
    f_par = ttk.LabelFrame(left, text='Параметры сверления', padding=6)
    f_par.pack(fill='x', pady=(0, 6))

    def add_par(row, label, var, hint=''):
        ttk.Label(f_par, text=label).grid(row=row, column=0, sticky='w', pady=2)
        ttk.Entry(f_par, textvariable=var, width=8).grid(row=row, column=1, padx=4, pady=2)
        if hint:
            ttk.Label(f_par, text=hint, foreground='#888').grid(row=row, column=2, sticky='w')

    add_par(0, 'Высота подъёма, мм:', safe_z_var, '(безопасный Z)')
    add_par(1, 'Глубина сверления, мм:', depth_var, '(врезание)')
    add_par(2, 'Подача F, мм/мин:', feed_var)
    add_par(3, 'Шпиндель S, об/мин:', spindle_var)
    add_par(4, 'Объединять ±, мм:', tol_var, '(диаметры)')

    # вывод
    f_mode = ttk.LabelFrame(left, text='Вывод', padding=6)
    f_mode.pack(fill='x', pady=(0, 6))
    ttk.Radiobutton(f_mode, text='Один файл (подпрограммы подряд, M0)',
                    variable=mode_var, value='single',
                    command=update_code_preview).pack(anchor='w')
    ttk.Radiobutton(f_mode, text='Отдельный файл на каждый диаметр',
                    variable=mode_var, value='split',
                    command=update_code_preview).pack(anchor='w')

    for v in (safe_z_var, depth_var, feed_var, spindle_var, ox_var, oy_var, mode_var):
        v.trace_add('write', lambda *_: update_code_preview())
    for v in (ox_var, oy_var):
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
                    help='отдельный файл на каждый диаметр (<имя>_D080.nc)')
    ap.add_argument('--list', action='store_true',
                    help='только показать список подпрограмм и выйти')
    args = ap.parse_args()

    if args.input and (args.out or args.list):
        sys.exit(run_cli(args))

    run_gui(args.input)


if __name__ == '__main__':
    main()
