"""HWP/HWPX를 원본과 같은 쪽 배치의 '진짜 HTML 문서'로 바꾼다.

글은 <p>, 표는 <table>, 사진은 <img>로 만들고 선·도형만 작은 <svg>로 넣는다.
쪽·줄·칸의 위치는 rhwp가 계산한 배치를 쓰므로 한글 프로그램이 필요 없다.

    python hwp_doc.py 문서.hwpx [-o 결과.html]
"""
import argparse
import base64
import html
import io
import json
import logging
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from hwp2html import find_rhwp

SVG = "{http://www.w3.org/2000/svg}"
HREF = "{http://www.w3.org/1999/xlink}href"
ET.register_namespace("", "http://www.w3.org/2000/svg")


def n(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


# ───────────────────────── 글꼴 ─────────────────────────
class Fonts:
    """rhwp가 고른 글꼴 목록에서 이 PC에 있는 첫 글꼴을 찾아, 쓴 글자만 문서에 넣는다."""

    def __init__(self):
        self.files = {}      # (이름, 굵게) -> (파일, 번호)
        self.loaded = {}
        self.faces = {}      # (파일, 번호, 장평) -> [css 이름, 글자 집합]
        self.cache = {}
        self._scan()

    def _scan(self):
        from fontTools.ttLib import TTCollection, TTFont
        cache = Path(tempfile.gettempdir()) / "hwp_doc_fonts.json"
        folders = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
                   Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts"]
        files = sorted(str(p) for d in folders if d.is_dir() for p in d.iterdir()
                       if p.suffix.lower() in (".ttf", ".ttc", ".otf"))
        stamp = [[f, os.path.getmtime(f)] for f in files]
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if saved["stamp"] == stamp:
                self.files = {(a, bool(b)): (f, i) for a, b, f, i in saved["fonts"]}
                return
        except (OSError, ValueError, KeyError):
            pass
        for file in files:
            try:
                fonts = TTCollection(file, lazy=True).fonts if file.lower().endswith(".ttc") else [TTFont(file, lazy=True)]
                for index, font in enumerate(fonts):
                    style = str(font["name"].getDebugName(2) or "").lower()
                    if "italic" in style or "oblique" in style:
                        continue
                    bold = bool(font["OS/2"].fsSelection & 32) or "bold" in style
                    for record in font["name"].names:
                        if record.nameID in (1, 4, 16):
                            try:
                                name = record.toUnicode()
                            except UnicodeDecodeError:
                                continue
                            names = {name}
                            try:  # 옛 한글 글꼴은 이름이 깨진 채 등록돼 있다
                                names.add(name.encode("latin1").decode("cp949"))
                            except UnicodeError:
                                pass
                            for item in names:
                                self.files.setdefault((item.lower(), bold), (file, index))
            except Exception:
                continue
        cache.write_text(json.dumps({"stamp": stamp, "fonts": [[a, b, f, i] for (a, b), (f, i) in self.files.items()]}),
                         encoding="utf-8")

    def _load(self, key):
        if key not in self.loaded:
            from fontTools.ttLib import TTFont
            font = TTFont(key[0], fontNumber=key[1], lazy=True)
            self.loaded[key] = (font.getBestCmap() or {}, font["hmtx"], font["head"].unitsPerEm)
        return self.loaded[key]

    def pick(self, chain, bold, scale, char):
        """-> (css 이름, 1em 기준 글자 폭, 합성 굵게 필요 여부)"""
        key = (chain, bold, scale, char)
        if key in self.cache:
            return self.cache[key]
        result = None
        names = [name.strip().strip("'\"").lower() for name in chain.split(",")]
        for name in names + ["malgun gothic", "haansoft batang", "segoe ui symbol", "arial unicode ms", "gulim"]:
            for want in ((True, False) if bold else (False, True)):
                file = self.files.get((name, want))
                if not file:
                    continue
                cmap, metrics, upm = self._load(file)
                if ord(char) in cmap:
                    face = self.faces.setdefault((*file, scale), [f"f{len(self.faces)}", set()])
                    face[1].add(ord(char))
                    result = (face[0], metrics[cmap[ord(char)]][0] / upm * scale, bold and not want)
                    break
            if result:
                break
        self.cache[key] = result or ("serif", 1.0 * scale, bold)
        return self.cache[key]

    def css(self):
        from fontTools import subset
        from fontTools.ttLib import TTFont
        logging.getLogger("fontTools").setLevel(logging.ERROR)
        rules = []
        for (file, index, scale), (name, chars) in self.faces.items():
            font = TTFont(file, fontNumber=index)
            options = subset.Options(layout_features=[], hinting=False, notdef_outline=True, name_IDs=[],
                                     drop_tables=["GSUB", "GPOS", "GDEF", "BASE", "vhea", "vmtx", "VORG", "kern",
                                                  "EBDT", "EBLC", "EBSC", "DSIG", "STAT", "meta", "morx", "mort"],
                                     ignore_missing_glyphs=True, ignore_missing_unicodes=True)
            options.flavor = "woff2"
            subsetter = subset.Subsetter(options)
            subsetter.populate(unicodes=chars | {32})
            subsetter.subset(font)
            if scale != 1:
                self._condense(font, scale)
            data = io.BytesIO()
            font.flavor = "woff2"
            font.save(data)
            rules.append(f"@font-face{{font-family:{name};ascent-override:80%;descent-override:20%;line-gap-override:0%;"
                         f"src:url(data:font/woff2;base64,{base64.b64encode(data.getvalue()).decode()})}}")
        return "\n".join(rules)

    @staticmethod
    def _condense(font, scale):
        """장평: 글자 윤곽과 폭을 가로로만 줄인다."""
        if "glyf" in font:
            glyf = font["glyf"]
            for glyph_name in font.getGlyphOrder():
                glyph = glyf[glyph_name]
                if glyph.isComposite():
                    for part in glyph.components:
                        part.x = round(part.x * scale)
                elif glyph.numberOfContours > 0:
                    glyph.coordinates.scale((scale, 1))
                    glyph.coordinates.toInt()
            for glyph_name in font.getGlyphOrder():
                glyf[glyph_name].recalcBounds(glyf)
        else:
            from fontTools.pens.t2CharStringPen import T2CharStringPen
            from fontTools.pens.transformPen import TransformPen
            glyphs = font.getGlyphSet()
            top = font["CFF "].cff.topDictIndex[0]
            new = {}
            for glyph_name in font.getGlyphOrder():
                pen = T2CharStringPen(glyphs[glyph_name].width * scale, glyphs)
                glyphs[glyph_name].draw(TransformPen(pen, (scale, 0, 0, 1, 0, 0)))
                old = top.CharStrings[glyph_name]
                new[glyph_name] = pen.getCharString(old.private, old.globalSubrs)
            for glyph_name, value in new.items():
                top.CharStrings[glyph_name] = value
        for glyph_name, (advance, bearing) in list(font["hmtx"].metrics.items()):
            font["hmtx"].metrics[glyph_name] = (round(advance * scale), round(bearing * scale))


# ───────────────────────── SVG 읽기 ─────────────────────────
class Item:
    """SVG 요소 하나. box = (x0, y0, x1, y1)"""
    __slots__ = ("el", "box", "order", "used", "x", "y", "style", "text")

    def __init__(self, el, box, order):
        self.el, self.box, self.order, self.used = el, box, order, False


def _f(el, name, default=0.0):
    return float(el.get(name, default))


def _box(el):
    tag = el.tag.replace(SVG, "")
    pad = _f(el, "stroke-width") / 2 if el.get("stroke", "none") != "none" else 0
    if tag in ("rect", "image", "svg"):
        x, y = _f(el, "x"), _f(el, "y")
        box = (x, y, x + _f(el, "width"), y + _f(el, "height"))
    elif tag == "line":
        xs, ys = sorted((_f(el, "x1"), _f(el, "x2"))), sorted((_f(el, "y1"), _f(el, "y2")))
        box = (xs[0], ys[0], xs[1], ys[1])
    elif tag == "circle":
        x, y, r = _f(el, "cx"), _f(el, "cy"), _f(el, "r")
        box = (x - r, y - r, x + r, y + r)
    elif tag == "ellipse":
        x, y, a, b = _f(el, "cx"), _f(el, "cy"), _f(el, "rx"), _f(el, "ry")
        box = (x - a, y - b, x + a, y + b)
    elif tag in ("path", "polygon", "polyline"):
        from fontTools.pens.boundsPen import BoundsPen
        from fontTools.svgLib.path import parse_path
        d = el.get("d") or "M" + el.get("points", "")
        pen = BoundsPen(None)
        try:
            parse_path(d, pen)
        except Exception:
            return None
        box = pen.bounds
        if not box:
            return None
    else:
        return None
    return (box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad)


def read_svg(path):
    """-> (도형 Item 목록, 글자 Item 목록, {id: defs 요소})"""
    shapes, chars, defs, order = [], [], {}, 0

    def walk(el):
        nonlocal order
        tag = el.tag.replace(SVG, "")
        if tag == "defs":
            for child in el:
                if child.get("id"):
                    defs[child.get("id")] = child
            return
        if tag == "style":
            return
        if tag == "g" and not el.get("transform"):
            for child in el:
                walk(child)
            return
        order += 1
        if tag == "text":
            match = re.match(r"translate\(([-\d.]+),([-\d.]+)\)(?:\s*scale\(([\d.]+),1\))?$", el.get("transform", ""))
            scale = 1.0
            if match:
                x, y, scale = float(match[1]) + _f(el, "x"), float(match[2]) + _f(el, "y"), float(match[3] or 1)
            elif el.get("transform") or not el.text or el.get("text-anchor"):
                item = Item(el, (_f(el, "x"), _f(el, "y") - 10, _f(el, "x") + 10, _f(el, "y")), order)
                shapes.append(item)
                return
            else:
                x, y = _f(el, "x"), _f(el, "y")
            size = _f(el, "font-size")
            item = Item(el, (x, y - size, x + size, y), order)
            item.x, item.y, item.text = x, y, el.text
            item.style = (el.get("font-family", ""), size, el.get("font-weight") == "bold", scale,
                          el.get("fill", "#000000"), el.get("stroke") and (el.get("stroke"), _f(el, "stroke-width")),
                          el.get("font-style") == "italic")
            chars.append(item)
            return
        box = _box(el)
        if box:
            shapes.append(Item(el, box, order))

    for child in ET.parse(path).getroot():
        walk(child)
    return shapes, chars, defs


# ───────────────────────── 쪽 만들기 ─────────────────────────
class Page:
    def __init__(self, number, svg, tree, fonts, rotations):
        self.number, self.fonts, self.rotations = number, fonts, rotations
        self.tree = json.loads(Path(tree).read_text(encoding="utf-8"))
        self.shapes, self.chars, self.defs = read_svg(svg)
        self.left_over = 0
        self.cells = []          # (box, 배치할 도형 목록)
        self._dots()
        self.rows = defaultdict(list)
        for item in self.chars:
            self.rows[int(item.y // 8)].append(item)

    def _dots(self):
        """가운뎃점은 투명 글자 + 원으로 나온다. 글자를 보이게 하고 원은 뺀다."""
        circles = [s for s in self.shapes if s.el.tag == SVG + "circle"]
        for item in self.chars:
            if item.el.get("fill-opacity") != "0":
                continue
            size = item.style[1]
            near = [c for c in circles if not c.used and -1 <= _f(c.el, "cx") - item.x <= size
                    and 0 <= item.y - _f(c.el, "cy") <= size]
            if near:
                near[0].used = True
                chain, size, bold, scale = item.style[:4]
                item.x = _f(near[0].el, "cx") - self.fonts.pick(chain, bold, scale, "·")[1] * size / 2

    # ── 글 ──
    def take(self, run):
        """배치 트리의 글 조각에 해당하는 SVG 글자들을 찾는다."""
        b = run["bbox"]
        found = [c for k in range(int(b["y"] // 8) - 1, int((b["y"] + b["h"]) // 8) + 2) for c in self.rows.get(k, ())
                 if not c.used and b["y"] <= c.y <= b["y"] + b["h"] + 2
                 and b["x"] - 1 <= c.x <= b["x"] + b["w"] + 0.5]
        want = [c for c in run["text"] if not c.isspace()]
        found.sort(key=lambda c: c.order)
        picked, k = [], 0
        for item in found:                         # 겹친 글상자가 있으면 글자가 맞는 것만
            if k >= len(want):
                break
            chunk = item.text.strip()
            if not chunk:
                continue
            if "".join(want[k:k + len(chunk)]) == chunk or ord(want[k]) >= 0xE000:
                picked.append(item)
                k += len(chunk)
        if k < len(want):
            picked = found[:]
        for item in picked:
            item.used = True
        return picked

    def line(self, node, left, width, height):
        """한 줄 -> <span class=l>. 글자 좌표에 맞춰 자간을 정한다."""
        glyphs, spaces = [], 0      # [글자, x, y, style] / 공백은 x=None
        for run in node.get("children", []):
            if run["type"] != "TextRun":
                continue
            items = self.take(run)
            text = run["text"]
            flat = [(ch, it.x if i == 0 else None, it) for it in items for i, ch in enumerate(it.text) if not ch.isspace()]
            k = 0
            for ch in text:
                if ch.isspace():
                    glyphs.append([" ", None, None, None])
                elif k < len(flat):
                    glyphs.append([flat[k][0], flat[k][1], flat[k][2].y, flat[k][2].style])
                    k += 1
            for ch, x, it in flat[k:]:
                glyphs.append([ch, x, it.y, it.style])
        while glyphs and glyphs[0][3] is None:
            glyphs.pop(0)
        if not any(g[3] for g in glyphs):
            return None
        for i, g in enumerate(glyphs):
            if g[3] is None:
                g[2], g[3] = glyphs[i - 1][2], glyphs[i - 1][3]
        baselines = [g[2] for g in glyphs]
        base = max(set(baselines), key=baselines.count)

        # 같은 모양끼리 묶는다
        groups = []
        for ch, x, y, style in glyphs:
            chain, size, bold, scale, *_ = style
            face, advance, fake = self.fonts.pick(chain, bold, scale, "·" if ch == "\u2024" else ch)
            key = (face, fake, y, style)
            if not groups or groups[-1][0] != key:
                groups.append((key, []))
            groups[-1][1].append((ch, x, advance * size))
        flat = [(ch, x, adv, gi) for gi, (_, items) in enumerate(groups) for ch, x, adv in items]
        end = node["bbox"]["x"] + node["bbox"]["w"]
        out, cursor, at = [], left, 0
        for gi, (key, items) in enumerate(groups):
            face, fake, y, (chain, size, bold, scale, fill, stroke, italic) = key
            start = items[0][1] if items[0][1] is not None else cursor
            deltas, gaps = [], []
            for i, (ch, x, adv) in enumerate(items):
                following = flat[at + i + 1] if at + i + 1 < len(flat) else None
                if ch != " " and x is not None and following and following[0] != " " and following[1] is not None:
                    deltas.append(following[1] - x - adv)
            spacing = statistics.median(deltas) if deltas else 0
            if abs(spacing) < 0.02 or abs(spacing) > size * 0.6:
                spacing = 0
            # 단어 간격
            i = 0
            while i < len(items):
                if items[i][0] == " ":
                    j = i
                    while j < len(items) and items[j][0] == " ":
                        j += 1
                    nxt = flat[at + j] if at + j < len(flat) else None
                    if i and nxt and nxt[1] is not None and items[i - 1][1] is not None:
                        gap = nxt[1] - items[i - 1][1] - items[i - 1][2] - spacing
                        gaps.append(gap / (j - i) - items[i][2] - spacing)
                    i = j
                else:
                    i += 1
            word = statistics.median(gaps) if gaps else 0
            css = [f"font:{'italic ' if italic else ''}{'bold ' if fake else ''}{n(size)}px/0 {face}"]
            if fill not in ("#000000", "black"):
                css.append(f"color:{fill}")
            if stroke:
                css.append(f"-webkit-text-stroke:{n(stroke[1])}px {stroke[0]}")
            if spacing:
                css.append(f"letter-spacing:{n(spacing)}px")
            if abs(word) >= 0.02:
                css.append(f"word-spacing:{n(word)}px")
            if abs(y - base) > 0.05:
                css.append(f"vertical-align:{n(base - y)}px")
            text, piece_start, shift = "", start, start - cursor
            cursor = start

            def emit(shift, text):
                if text:
                    move = f";margin-left:{n(shift)}px" if abs(shift) >= 0.15 else ""
                    out.append((";".join(css) + move, text))

            for ch, x, adv in items:
                if x is not None and abs(x - cursor) > 0.45 and text:
                    emit(shift, text)
                    text, shift = "", x - cursor
                    cursor = x
                text += ch
                cursor += adv + spacing + (word if ch == " " else 0)
            emit(shift, text)
            at += len(items)
        inner = "".join(f'<span style="{css}">{html.escape(text)}</span>' for css, text in out)
        top = node["bbox"]["y"]
        return f'<span class="l" style="height:{n(height)}px;line-height:{n(2 * (base - top))}px">{inner}</span>'

    # ── 표 ──
    def table(self, node):
        cells = [c for c in node.get("children", []) if c["type"] == "Cell"]
        if not cells:
            return ""

        def edges(axis, size):
            values = sorted(v for c in cells for v in (c["bbox"][axis], c["bbox"][axis] + c["bbox"][size]))
            merged = []
            for v in values:
                if not merged or v - merged[-1] > 1.2:
                    merged.append(v)
            return merged

        xs, ys = edges("x", "w"), edges("y", "h")

        def index(values, v):
            return min(range(len(values)), key=lambda i: abs(values[i] - v))

        grid, placed = {}, defaultdict(list)
        for c in cells:
            b = c["bbox"]
            x0, x1 = index(xs, b["x"]), index(xs, b["x"] + b["w"])
            y0, y1 = index(ys, b["y"]), index(ys, b["y"] + b["h"])
            x1, y1 = max(x1, x0 + 1), max(y1, y0 + 1)
            if (y0, x0) in grid:
                continue
            for r in range(y0, y1):
                for k in range(x0, x1):
                    grid[r, k] = True
            placed[y0].append((x0, x1, y1, c))
        for r in range(len(ys) - 1):
            for k in range(len(xs) - 1):
                if (r, k) not in grid:
                    placed[r].append((k, k + 1, r + 1, None))

        rows = []
        for r in range(len(ys) - 1):
            tds = []
            for x0, x1, y1, cell in sorted(placed[r], key=lambda t: t[0]):
                box = (xs[x0], ys[r], xs[x1], ys[y1])
                attrs = (f' colspan="{x1 - x0}"' if x1 - x0 > 1 else "") + (f' rowspan="{y1 - r}"' if y1 - r > 1 else "")
                style, left, top = self.decorate(box)
                inner = ""
                if cell is not None:
                    holder = []
                    self.cells.append((box, holder))
                    body = self.flow(cell.get("children", []), box[0], box[1], box[2] - box[0])
                    move = f"margin:{n(-top)}px 0 0 {n(-left)}px;" if left or top else ""
                    inner = Cell(f'<div class="c" style="{move}width:{n(box[2] - box[0])}px">', body, holder)
                tds.append((f'<td{attrs}{f" style={chr(34)}{style}{chr(34)}" if style else ""}>', inner))
            rows.append((ys[r + 1] - ys[r], tds))
        return TableOut(xs, rows)

    def decorate(self, box):
        """칸을 둘러싼 SVG 선·배경을 CSS 테두리·배경으로 바꾼다."""
        x0, y0, x1, y1 = box
        css, widths = [], {}
        for side in ("top", "right", "bottom", "left"):
            hits = []
            for s in self.lines:
                a, b, c, d = s.box
                if side in ("top", "bottom"):
                    at, lo, hi, mid, flat = y0 if side == "top" else y1, a, c, (x0 + x1) / 2, d - b < 6 and c - a > d - b
                    pos = (b + d) / 2
                else:
                    at, lo, hi, mid, flat = x0 if side == "left" else x1, b, d, (y0 + y1) / 2, c - a < 6 and d - b > c - a
                    pos = (a + c) / 2
                if flat and abs(pos - at) < 2.6 and lo <= mid <= hi:
                    hits.append((pos, s))
            if not hits:
                continue
            for _, s in hits:
                s.used = True
            el = max(hits, key=lambda h: _f(h[1].el, "stroke-width"))[1].el
            width = _f(el, "stroke-width", 1)
            spread = max(h[0] for h in hits) - min(h[0] for h in hits)
            kind = "solid"
            dash = el.get("stroke-dasharray")
            if spread > 1:
                kind, width = "double", max(3, spread + width)
            elif dash:
                first = float(re.split(r"[ ,]+", dash)[0])
                kind = "dotted" if first <= width * 1.6 else "dashed"
            shown = max(1, round(width)) if width >= 0.75 else width
            css.append(f"border-{side}:{n(shown)}px {kind} {el.get('stroke')}")
            widths[side] = max(1, int(shown))
        for s in self.fills:
            a, b, c, d = s.box
            if a <= x0 + 1.5 and b <= y0 + 1.5 and c >= x1 - 1.5 and d >= y1 - 1.5 and \
                    (c - a) * (d - b) < (x1 - x0) * (y1 - y0) * 1.3 + 40:
                paint = self.paint(s.el.get("fill"), box)
                if paint:
                    css.append(f"background:{paint}")
                    s.used = True
        return ";".join(css), widths.get("left", 0) / 2, widths.get("top", 0) / 2

    def paint(self, fill, box):
        match = re.match(r"url\(#(.+)\)", fill or "")
        if not match:
            return fill if fill and fill != "none" else None
        gradient = self.defs.get(match[1])
        if gradient is None or gradient.tag != SVG + "linearGradient":
            return None
        dx, dy = _f(gradient, "x2") - _f(gradient, "x1"), _f(gradient, "y2") - _f(gradient, "y1")
        if abs(dx) > 0.5 and abs(dy) > 0.5:
            return None
        side = ("right" if dx > 0 else "left") if abs(dx) > abs(dy) else ("bottom" if dy > 0 else "top")
        stops = simplify_stops(gradient)
        return f"linear-gradient(to {side},{','.join(f'{color} {n(at)}%' for at, color in stops)})"

    # ── 흐름 배치 ──
    def flow(self, nodes, left, top, width):
        """문단과 표를 위에서 아래로 놓는다. 간격은 margin으로 맞춘다."""
        out, cursor = [], top
        blocks = []
        for node in nodes:
            kind = node["type"]
            if kind == "TextLine":
                if blocks and blocks[-1][0] == "p" and blocks[-1][1][-1].get("pi") == node.get("pi") \
                        and node["bbox"]["y"] > blocks[-1][1][-1]["bbox"]["y"] + 1:
                    blocks[-1][1].append(node)
                else:
                    blocks.append(("p", [node]))
            elif kind == "Table":
                blocks.append(("table", node))
            elif kind == "TextBox":
                self.boxes.append(node)
            elif node.get("children"):
                for child in node["children"]:
                    if child["type"] in ("TextBox", "Group", "Rect", "Ellipse", "Path"):
                        blocks.extend(self._nested(child))
                    elif child["type"] in ("TextLine", "Table"):
                        self.floats.append(child)
        for kind, data in blocks:
            if kind == "p":
                lines, x = [], min(l["bbox"]["x"] for l in data)
                first = data[0]["bbox"]["y"]
                bottom = first
                for i, line in enumerate(data):
                    y = line["bbox"]["y"]
                    height = data[i + 1]["bbox"]["y"] - y if i + 1 < len(data) else line["bbox"]["h"]
                    made = self.line(line, x, width, height)
                    if made is None:
                        if len(data) == 1:
                            continue
                        made = f'<span class="l" style="height:{n(height)}px"></span>'
                    lines.append(made)
                    bottom = y + height
                if not lines:
                    continue
                w = max(l["bbox"]["x"] + l["bbox"]["w"] for l in data) - x
                out.append(f'<p style="margin:{n(first - cursor)}px 0 0 {n(x - left)}px;width:{n(w)}px">{"".join(lines)}</p>')
                cursor = bottom
            else:
                b = data["bbox"]
                made = self.table(data)
                if made:
                    made.margin = (b["y"] - cursor, made.xs[0] - left)
                    out.append(made)
                    cursor = b["y"] + sum(h for h, _ in made.rows)
        return out

    def _nested(self, node):
        if node["type"] == "TextBox":
            self.boxes.append(node)
        for child in node.get("children", []):
            self._nested(child)
        return []

    # ── 도형 ──
    def shape_html(self, items, origin, level):
        """남은 도형을 이어진 것끼리 묶어 <img>/<svg>로 만든다."""
        out, cluster = [], []

        def flush():
            if not cluster:
                return
            x0, y0 = min(i.box[0] for i in cluster) - 1, min(i.box[1] for i in cluster) - 1
            x1, y1 = max(i.box[2] for i in cluster) + 1, max(i.box[3] for i in cluster) + 1
            body, needed = [], {}
            for i in cluster:
                text = to_svg(i.el)
                for ref in re.findall(r"url\(#([^)]+)\)", text):
                    if ref in self.defs:
                        needed[ref] = self.defs[ref]
                body.append(text)
            defs = "".join(to_svg(simple_gradient(d)) for d in needed.values())
            text = (f"<defs>{defs}</defs>" if defs else "") + "".join(body)
            text = re.sub(r'(url\(#|\bid=")', rf"\g<1>p{self.number}", text)
            out.append(f'<svg class="s" style="left:{n(x0 - origin[0])}px;top:{n(y0 - origin[1])}px{level}" '
                       f'width="{n(x1 - x0)}" height="{n(y1 - y0)}" '
                       f'viewBox="{n(x0)} {n(y0)} {n(x1 - x0)} {n(y1 - y0)}">{text}</svg>')
            cluster.clear()

        for item in sorted(items, key=lambda i: i.order):
            tag = item.el.tag.replace(SVG, "")
            if tag == "image" or (tag == "svg" and len(item.el) == 1 and item.el[0].tag == SVG + "image"):
                flush()
                out.append(self.image(item, origin, level))
                continue
            if cluster:
                a, b, c, d = item.box
                x0, y0 = min(i.box[0] for i in cluster) - 4, min(i.box[1] for i in cluster) - 4
                x1, y1 = max(i.box[2] for i in cluster) + 4, max(i.box[3] for i in cluster) + 4
                if a > x1 or c < x0 or b > y1 or d < y0:
                    flush()
            cluster.append(item)
        flush()
        return "".join(out)

    def image(self, item, origin, level):
        el = item.el
        inner = el if el.tag == SVG + "image" else el[0]
        href = inner.get("href") or inner.get(HREF)
        x, y, w, h = _f(el, "x"), _f(el, "y"), _f(el, "width"), _f(el, "height")
        # rhwp는 기울어진 그림을 대각선이 같은 바로 선 상자로 그린다. 중심은 같으므로 크기와 각도만 되돌린다.
        turn = ""
        for shown_w, shown_h, real_w, real_h, angle in self.rotations:
            if abs(shown_w - w) < 1 and abs(shown_h - h) < 1:
                x, y, w, h = x + (w - real_w) / 2, y + (h - real_h) / 2, real_w, real_h
                turn = f";transform:rotate({n(angle)}deg)"
                break
        place = f"left:{n(x - origin[0])}px;top:{n(y - origin[1])}px;width:{n(w)}px;height:{n(h)}px{level}{turn}"
        if inner is not el:                         # 잘라낸 그림
            vx, vy, vw, vh = (float(v) for v in re.split(r"[ ,]+", el.get("viewBox")))
            sx, sy = w / vw, h / vh
            return (f'<div class="s" style="{place};overflow:hidden"><img alt="" src="{href}" style="position:absolute;'
                    f'left:{n((_f(inner, "x") - vx) * sx)}px;top:{n((_f(inner, "y") - vy) * sy)}px;'
                    f'width:{n(_f(inner, "width") * sx)}px;height:{n(_f(inner, "height") * sy)}px"></div>')
        return f'<img class="s" alt="" src="{href}" style="{place}">'

    def render(self):
        self.boxes, self.floats = [], []
        self.lines = [s for s in self.shapes if s.el.tag == SVG + "line"]
        self.fills = [s for s in self.shapes if s.el.tag == SVG + "rect" and s.el.get("stroke", "none") == "none"]
        width, height = self.tree["bbox"]["w"], self.tree["bbox"]["h"]
        parts = []
        for node in self.tree["children"]:
            if node["type"] in ("Body", "Header", "Footer"):
                name = {"Body": "main", "Header": "header", "Footer": "footer"}[node["type"]]
                columns = [c for c in node.get("children", []) if c["type"] == "Column"] or [node]
                for column in columns:
                    b = column["bbox"]
                    parts.append((name, b, self.flow(column.get("children", []), b["x"], b["y"], b["w"])))
            elif node["type"] not in ("PageBg",):
                self.flow([{"type": "Holder", "children": [node]}], 0, 0, width)
        boxes = []
        while self.boxes or self.floats:
            if self.boxes:
                node = self.boxes.pop(0)
                b = node["bbox"]
                boxes.append((b, self.flow(node.get("children", []), b["x"], b["y"], b["w"])))
            else:
                node = self.floats.pop(0)
                b = node["bbox"]
                boxes.append((b, self.flow([node], b["x"], b["y"], b["w"])))

        # 쪽 바탕과 같은 흰 사각형은 뺀다
        rest = [s for s in self.shapes if not s.used and not (
            s.el.tag == SVG + "rect" and s.el.get("fill") == "#ffffff" and s.el.get("stroke", "none") == "none"
            and (s.box[2] - s.box[0]) > width * 0.7 and (s.box[3] - s.box[1]) > height * 0.7)]
        page_level = []
        for s in rest:
            cx, cy = (s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2
            home = [c for c in self.cells if c[0][0] - 1 <= s.box[0] and c[0][2] + 1 >= s.box[2]
                    and c[0][1] - 1 <= s.box[1] and c[0][3] + 1 >= s.box[3] and c[0][0] <= cx <= c[0][2] and c[0][1] <= cy <= c[0][3]]
            if home:
                min(home, key=lambda c: (c[0][2] - c[0][0]) * (c[0][3] - c[0][1]))[1].append(s)
            else:
                page_level.append(s)
        out = [self.shape_html(page_level, (0, 0), "")]
        for name, b, body in parts:
            if body:
                out.append(f'<{name} style="left:{n(b["x"])}px;top:{n(b["y"])}px;width:{n(b["w"])}px">{self.join(body)}</{name}>')
        for b, body in boxes:
            if body:
                out.append(f'<div class="b" style="left:{n(b["x"])}px;top:{n(b["y"])}px;width:{n(b["w"])}px">{self.join(body)}</div>')
        loose = []                                    # 배치 트리에 없는 글자(쪽 번호 등)
        for c in self.chars:
            if c.used or not c.text.strip():
                continue
            if loose and loose[-1].style == c.style and loose[-1].y == c.y and 0 < c.x - loose[-1].x < c.style[1] * 1.5 * len(loose[-1].text):
                loose[-1].text += c.text
            else:
                loose.append(c)
        self.left_over = len(loose)
        if loose:
            for c in loose:
                face, _, fake = [self.fonts.pick(*c.style[:1], c.style[2], c.style[3], ch) for ch in c.text][0]
                out.append(f'<span class="x" style="left:{n(c.x)}px;top:{n(c.y - c.style[1] * 0.8)}px;'
                               f'font:{"bold " if fake else ""}{n(c.style[1])}px/1 {face};color:{c.style[4]}">{html.escape(c.text)}</span>')
        return (f'<section class="page" id="page{self.number}" style="width:{n(width)}px;height:{n(height)}px">'
                f'{"".join(out)}</section>')

    def join(self, body):
        return "".join(part if isinstance(part, str) else part.html(self) for part in body)


class Cell:
    def __init__(self, head, body, holder):
        self.head, self.body, self.holder = head, body, holder


class TableOut:
    def __init__(self, xs, rows):
        self.xs, self.rows, self.margin = xs, rows, (0, 0)

    def html(self, page):
        out = [f'<table style="margin:{n(self.margin[0])}px 0 0 {n(self.margin[1])}px;width:{n(self.xs[-1] - self.xs[0])}px"><colgroup>'
               + "".join(f'<col style="width:{n(b - a)}px">' for a, b in zip(self.xs, self.xs[1:])) + "</colgroup><tbody>"]
        for height, tds in self.rows:
            out.append(f'<tr style="height:{n(height)}px">')
            for head, cell in tds:
                out.append(head)
                if cell:
                    out.append(cell.head)
                    if cell.holder:
                        box = next(c[0] for c in page.cells if c[1] is cell.holder)
                        out.append(page.shape_html(cell.holder, box, ""))
                    out.append(page.join(cell.body) + "</div>")
                out.append("</td>")
            out.append("</tr>")
        return "".join(out) + "</tbody></table>"


# ───────────────────────── SVG 정리 ─────────────────────────
def simplify_stops(gradient):
    """100단계로 쪼갠 그러데이션에서 직선으로 이어지는 중간 단계를 뺀다."""
    stops = []
    for stop in gradient:
        color = stop.get("stop-color", "#000000")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            return [(float(s.get("offset", "0").rstrip("%")), s.get("stop-color")) for s in gradient]
        stops.append((float(stop.get("offset", "0").rstrip("%")), tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))))
    if len(stops) > 40:                               # 계단 -> 단계의 가운데 값
        steps = [(stops[0][0], stops[0][1])]
        steps += [((a[0] + b[0]) / 2, a[1]) for a, b in zip(stops, stops[1:]) if a[1] == b[1] and b[0] > a[0]]
        stops = steps + [stops[-1]]

    def reduce(points):
        if len(points) < 3:
            return points
        (p0, c0), (p1, c1) = points[0], points[-1]
        worst, where = 0, 0
        for i in range(1, len(points) - 1):
            t = (points[i][0] - p0) / ((p1 - p0) or 1)
            error = max(abs(points[i][1][k] - (c0[k] + (c1[k] - c0[k]) * t)) for k in range(3))
            if error > worst:
                worst, where = error, i
        if worst <= 4:
            return [points[0], points[-1]]
        return reduce(points[:where + 1])[:-1] + reduce(points[where:])

    return [(at, "#%02x%02x%02x" % color) for at, color in reduce(stops)]


def simple_gradient(el):
    if el.tag not in (SVG + "linearGradient", SVG + "radialGradient") or el.get("simple"):
        return el
    stops = simplify_stops(el)
    for child in list(el):
        el.remove(child)
    for at, color in stops:
        ET.SubElement(el, SVG + "stop", {"offset": f"{n(at)}%", "stop-color": color})
    return el


def to_svg(el):
    text = ET.tostring(el, encoding="unicode")
    text = re.sub(r'\s+xmlns(:\w+)?="[^"]*"', "", text)
    text = re.sub(r"\d+\.\d{3,}", lambda m: n(float(m[0])), text)
    return re.sub(r">\s+<", "><", text).strip()


def read_rotations(source, work):
    """HWPX에서 기울어진 그림의 [rhwp가 그린 폭·높이, 실제 폭·높이, 각도]를 읽는다."""
    if source.suffix.lower() != ".hwpx":
        target = Path(work) / "source.hwpx"
        subprocess.run([find_rhwp(), "export-hwpx", str(source), "-o", str(target)], capture_output=True)
        source = target
    result = []
    try:
        archive = zipfile.ZipFile(source)
    except (OSError, zipfile.BadZipFile):
        return result
    for name in archive.namelist():
        if not re.search(r"Contents/(section|masterpage)\d+\.xml$", name):
            continue
        for pic in ET.fromstring(archive.read(name)).iter():
            if not pic.tag.endswith("}pic"):
                continue
            part = {child.tag.split("}")[1]: child for child in pic}
            if "renderingInfo" not in part or "orgSz" not in part:
                continue
            steps = [tuple(float(m.get(k, 0)) for k in ("e1", "e2", "e4", "e5"))
                     for m in part["renderingInfo"] if not m.tag.endswith("transMatrix")]
            a, b, c, d = 1.0, 0.0, 0.0, 1.0           # (크기, 회전) 짝을 안쪽(뒤)부터 적용한다
            for k in range(len(steps) - 2, -1, -2):
                for e1, e2, e4, e5 in steps[k:k + 2]:
                    a, b, c, d = e1 * a + e2 * c, e1 * b + e2 * d, e4 * a + e5 * c, e4 * b + e5 * d
            if abs(math.atan2(c, a)) < 0.005 or a * d - b * c <= 0:
                continue
            w, h = float(part["orgSz"].get("width")) / 75, float(part["orgSz"].get("height")) / 75
            result.append((abs(a * w + b * h), abs(c * w + d * h), math.hypot(a, c) * w, math.hypot(b, d) * h,
                           math.degrees(math.atan2(c, a))))
    return result


def share_styles(text):
    """여러 번 나오는 글자·칸 모양을 CSS 클래스로 뺀다."""
    count = Counter(re.findall(r'<(?:span|td)[^>]*? style="([^";]+(?:;(?!margin-left)[^";]+)*)', text))
    names = {css: f"t{i}" for i, (css, times) in enumerate(count.most_common()) if times > 2}

    def change(match):
        head, css, rest = match.groups()
        if css not in names:
            return match[0]
        extra = f' style="{rest[1:]}"' if rest else ""
        return f'{head} class="{names[css]}"{extra}'

    text = re.sub(r'(<(?:span|td)(?! class)[^>]*?) style="([^";]+(?:;(?!margin-left)[^";]+)*)((?:;margin-left[^"]*)?)"', change, text)
    return text, "\n".join(f".{name}{{{css}}}" for css, name in names.items() if f'class="{name}"' in text)


# ───────────────────────── 실행 ─────────────────────────
STYLE = """body{margin:0;background:#d8d8d8;color:#000}
.page{position:relative;margin:12px auto;background:#fff;overflow:hidden}
main,header,footer,.b,.s,.x{position:absolute}
main,header,footer,.c{display:flow-root}
main,header,footer{z-index:1}.b,.x{z-index:2}
p{position:relative;z-index:1;margin:0;font-size:0;line-height:0}
.l{display:inline-block;width:100%;white-space:pre;vertical-align:top;font-size:0}
table{position:relative;border-collapse:collapse;table-layout:fixed;border-spacing:0}
td{padding:0;vertical-align:top}
.c{position:relative;height:0}
.x{white-space:pre}
@media print{body{background:none}.page{margin:0;break-after:page}}"""


def convert(source, output):
    source, output = Path(source).resolve(), Path(output)
    with tempfile.TemporaryDirectory() as work:
        for command, folder in (("export-svg", "svg"), ("export-render-tree", "tree")):
            result = subprocess.run([find_rhwp(), command, str(source), "-o", str(Path(work) / folder)],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace")
            if result.returncode:
                raise RuntimeError(f"rhwp {command} 실패: {result.stderr.strip()[-300:]}")
        svgs, trees = sorted((Path(work) / "svg").glob("*.svg")), sorted((Path(work) / "tree").glob("*.json"))
        if not svgs or len(svgs) != len(trees):
            raise RuntimeError(f"쪽 수가 맞지 않습니다: {len(svgs)} / {len(trees)}")
        fonts, pages, left_over = Fonts(), [], 0
        rotations = read_rotations(source, work)
        for number, (svg, tree) in enumerate(zip(svgs, trees), 1):
            page = Page(number, svg, tree, fonts, rotations)
            pages.append(page.render())
            left_over += page.left_over
        body, classes = share_styles("\n".join(pages))
        size = re.search(r'style="width:([\d.]+)px;height:([\d.]+)px"', pages[0])
        output.write_text(f'<!DOCTYPE html>\n<html lang="ko"><head><meta charset="utf-8">'
                          f'<meta name="viewport" content="width=device-width,initial-scale=1">\n'
                          f"<title>{html.escape(source.stem)}</title>\n<style>\n{STYLE}\n"
                          f"@page{{size:{size[1]}px {size[2]}px;margin:0}}\n</style>\n"
                          f"<style>\n{classes}\n</style>\n<style>\n{fonts.css()}\n</style></head>\n<body>\n" + body + "\n</body></html>\n",
                          encoding="utf-8")
    return len(pages), left_over


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source")
    parser.add_argument("-o", "--output")
    args = parser.parse_args()
    output = Path(args.output) if args.output else Path(args.source).with_suffix(".html")
    pages, left_over = convert(args.source, output)
    print(f"{output} ({pages}쪽, {output.stat().st_size / 1e6:.1f}MB, 줄에 넣지 못한 글자 {left_over}개)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
