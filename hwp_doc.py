"""HWP/HWPX를 원본과 같은 쪽 배치의 '진짜 HTML 문서'로 바꾼다.

글은 <p>, 표는 <table>, 사진은 <img>로 만들고 선·도형만 작은 <svg>로 넣는다.
쪽·줄·칸의 위치는 rhwp가 계산한 배치를 쓰므로 한글 프로그램이 필요 없다.
수식은 원본 수식 스크립트를 KaTeX로 그리고, 끝나면 원본과 결과를 견줘 빠진 것을 알린다.

    python hwp_doc.py 문서.hwpx [-o 결과.html] [--report 보고서.json] [--media 폴더]

--media를 주면 그리기 개체를 편집용 .gtree와 표시용 .svg 한 쌍으로도 저장한다.
"""
import argparse
import base64
import copy
import html
import io
import json
import logging
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import hml2html
from gtree_to_svg import render as render_gtree, render_object
from hml2html import hwp_script_to_latex
from hml_to_gtree import SVG_SCALE, GTreeBuilder
from hwp2html import find_rhwp
from hwp_connectors import apply_connector_directions
from hwpx_to_hml import convert_file

SVG = "{http://www.w3.org/2000/svg}"
KATEX = Path(__file__).resolve().parent / "katex"
MATH = ("수식",)                    # 줄 안에서 수식 자리를 나타내는 모양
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
def private(ch):
    """한글 전용 문자(사용자 정의 영역)인가"""
    return 0xE000 <= ord(ch) < 0xF900 or ord(ch) >= 0xF0000


class Item:
    """SVG 요소 하나. box = (x0, y0, x1, y1)"""
    __slots__ = ("el", "box", "order", "used", "x", "y", "style", "text", "group", "painted")

    def __init__(self, el, box, order):
        self.el, self.box, self.order, self.used, self.group = el, box, order, False, None
        self.painted = []                         # 표 선에서 칸 테두리로 옮긴 구간


def _f(el, name, default=0.0):
    return float(el.get(name, default))


GROUP_MOVE = re.compile(r"translate\(([-\d.e]+),([-\d.e]+)\)(?:\s*scale\(([-\d.e]+)(?:,([-\d.e]+))?\))?$")


def _box(el):
    tag = el.tag.replace(SVG, "")
    pad = _f(el, "stroke-width") / 2 if el.get("stroke", "none") != "none" else 0
    matrix = re.match(r"matrix\(([^)]*)\)$", el.get("transform", "")) if tag == "g" else None
    if matrix:                                # 그림자: 도형을 통째로 옮겨 한 번 더 그린 묶음
        a, b, c, d, e, f = (float(v) for v in re.split(r"[ ,]+", matrix[1].strip()))
        ends = [(a * x + c * y + e, b * x + d * y + f) for box in map(_box, el) if box
                for x in (box[0], box[2]) for y in (box[1], box[3])]
        if not ends:
            return None
        xs, ys = zip(*ends)
        return (min(xs), min(ys), max(xs), max(ys))
    if tag == "g":                            # 수식 등: translate(x,y) scale(a,b) 안에 상대 좌표로 그린 묶음
        move = GROUP_MOVE.match(el.get("transform", ""))
        if not move:
            return None
        x, y, sx, sy = float(move[1]), float(move[2]), float(move[3] or 1), float(move[4] or move[3] or 1)
        parts = []
        for child in el:
            shift = re.match(r"matrix\(([^)]*)\)", child.get("transform", ""))
            if child.tag == SVG + "text":
                size = _f(child, "font-size")
                e, f = ([float(v) for v in re.split(r"[ ,]+", shift[1].strip())][4:] if shift else (0.0, 0.0))
                parts.append((_f(child, "x") + e, _f(child, "y") + f - size, _f(child, "x") + e + size, _f(child, "y") + f + size * 0.3))
            else:
                parts.append(_box(child))
        parts = [b for b in parts if b]
        if not parts:
            return (x, y, x, y)
        return (x + sx * min(b[0] for b in parts), y + sy * min(b[1] for b in parts),
                x + sx * max(b[2] for b in parts), y + sy * max(b[3] for b in parts))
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


def is_arrowhead(el, stroke):
    """el이 선 stroke의 한쪽 끝에 붙은 세모인가"""
    if el.tag != SVG + "path" or stroke.tag not in (SVG + "path", SVG + "line") or el.get("stroke", "none") != "none":
        return False
    d = el.get("d", "")
    if re.sub(r"[^A-Za-z]", "", d) != "MLLZ":
        return False
    number = r"-?\d+(?:\.\d+)?"
    tip = [float(v) for v in re.findall(number, d)[:2]]
    line = [float(v) for v in re.findall(number, stroke.get("d", ""))] or [_f(stroke, key) for key in ("x1", "y1", "x2", "y2")]
    return any(math.dist(tip, end) < 0.1 for end in (line[:2], line[-2:]))


def read_svg(path):
    """-> (도형 Item 목록, 글자 Item 목록, {id: defs 요소}, 읽지 못한 요소 수)"""
    shapes, chars, defs, order, dropped = [], [], {}, 0, Counter()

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
                x, y, w, h = _f(el, "x"), _f(el, "y"), 10, 10
                matrix = re.match(r"matrix\(([^)]*)\)$", el.get("transform", ""))
                if matrix:                            # 원문자의 속 글자 등: 좌표가 transform에 들어 있다
                    a, b, c, d, e, f = (float(v) for v in re.split(r"[ ,]+", matrix[1].strip()))
                    if not b and not c:
                        x, y, w, h = a * x + e, d * y + f, a * _f(el, "font-size", 10), d * _f(el, "font-size", 10)
                item = Item(el, (x, y - h, x + w, y), order)
                shapes.append(item)
                return
            else:
                x, y = _f(el, "x"), _f(el, "y")
            size = _f(el, "font-size")
            item = Item(el, (x, y - size, x + size, y), order)
            item.x, item.y, item.text = x, y, el.text
            item.style = (el.get("font-family", ""), size, el.get("font-weight") == "bold", scale,
                          el.get("fill", "#000000"), el.get("stroke") and (el.get("stroke"), _f(el, "stroke-width")),
                          el.get("font-style", "normal"))   # "oblique 18.418deg"처럼 각도까지 적혀 있다
            chars.append(item)
            return
        box = _box(el)
        if box:
            if tag == "g" and el.get("transform", "").startswith("matrix"):
                el.set("class", "shadow")             # 수식 묶음과 가린다
            shapes.append(Item(el, box, order))
        elif tag not in ("title", "desc", "metadata"):
            dropped[tag] += 1

    for child in ET.parse(path).getroot():
        walk(child)
    return shapes, chars, defs, dropped


# ───────────────────────── 쪽 만들기 ─────────────────────────
class Page:
    def __init__(self, number, svg, tree, fonts, rotations, equations=()):
        self.number, self.fonts, self.rotations = number, fonts, rotations
        self.tree = tree
        self.shapes, self.chars, self.defs, self.dropped = svg
        self.equations = equations                # 이 쪽의 Equation 노드 순서대로 [수식 또는 None]
        self.math_used, self.math_drawn = [], 0
        self.snapped = 0                          # 끝을 바로잡은 표 선
        self.lost_marks = 0                       # 글자로도 도형으로도 나오지 않은 한글 전용 문자
        for node, eq in zip(find_nodes(self.tree, "Equation"), equations):
            node["eq"] = eq
            node["done"] = False
        self.math_copies = 0                      # 쪽이 넘어갈 때 한 번 더 그려져 뺀 수식
        for node in find_nodes(self.tree, "Equation"):
            group = self.group_of(node) if node.get("copy") else None
            if group:
                group.used = True
                self.math_copies += 1
        self.left_over = 0
        self.cells = []          # (box, 배치할 도형 목록)
        self._dots()
        self._groups()
        self.rows = defaultdict(list)
        for item in self.chars:
            self.rows[int(item.y // 8)].append(item)

    def _dots(self):
        """가운뎃점은 투명 글자 + 원으로 나온다. 글자를 보이게 하고 원은 뺀다."""
        circles = [s for s in self.shapes if s.el.tag in (SVG + "circle", SVG + "ellipse")]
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

    def _groups(self):
        """한글에서 한 묶음인 도형에 같은 group을 달아 SVG 하나로 나오게 한다."""
        alone = [node for node in top_groups(self.tree, ("Path", "Line")) if node.get("art") is not None]
        for group in [*top_groups(self.tree), *alone]:
            b, found = group["bbox"], []
            free = [s for s in self.shapes if not s.used and s.group is None
                    and s.box[0] >= b["x"] - 15 and s.box[1] >= b["y"] - 15
                    and s.box[2] <= b["x"] + b["w"] + 15 and s.box[3] <= b["y"] + b["h"] + 15]
            for leaf in leaves(group):
                c = leaf["bbox"]
                edges = (c["x"], c["y"], c["x"] + c["w"], c["y"] + c["h"])
                found += [s.order for s in free
                          if max(abs(p - q) for p, q in zip(s.box, edges)) < 3 + _f(s.el, "stroke-width") / 2]
            if found:                                 # 맨 끝 도형의 화살촉은 배치 트리에 없으니 이어서 찾는다
                later = sorted((s for s in free if s.order >= max(found)), key=lambda s: s.order)
                for s in later[1:]:
                    if not is_arrowhead(s.el, later[0].el):
                        break
                    found.append(s.order)
            for s in free:
                if found and min(found) <= s.order <= max(found):
                    s.group = group
                    s.used = group.get("art") is not None
            if group.get("art") is not None:
                box = (b["x"], b["y"], b["x"] + b["w"], b["y"] + b["h"])
                self.shapes.append(Item(group["art"], box, min(found, default=0)))
                self.shapes[-1].group = group

    # ── 수식 ──
    def group_of(self, node):
        return math_group(node["bbox"], self.shapes)

    def math(self, node, extra=""):
        """수식 노드 -> <span class=q>. 폭 w, 높이 0인 자리에 기준선을 맞춰 놓는다."""
        eq, group = node["eq"], self.group_of(node)
        if group:
            group.used = True
        node["done"] = True
        self.math_used.append(eq["index"])
        color = f";color:{eq['color']}" if eq["color"].lower() not in ("#000000", "") else ""
        # 다른 프로그램이 만든 문서에는 수식 폭이 실제보다 훨씬 크게 적히기도 한다. 그때는 글자를 늘리지 않는다
        loose = group and group.box and node["bbox"]["w"] > 1.15 * (group.box[2] - node["bbox"]["x"])
        return (f'<span class="q" data-w="{0 if loose else n(node["bbox"]["w"])}" style="width:{n(node["bbox"]["w"])}px{extra}">'
                f'<span class="e" style="font-size:{n(eq["size"] * 2)}px{color}"><i></i><span class="k">\x01{eq["index"]}\x02</span></span></span>')

    # ── 글 ──
    def take(self, run):
        """배치 트리의 글 조각에 해당하는 SVG 글자들을 찾는다."""
        b = run["bbox"]
        found = [c for k in range(int(b["y"] // 8) - 1, int((b["y"] + b["h"]) // 8) + 2) for c in self.rows.get(k, ())
                 if not c.used and b["y"] <= c.y <= b["y"] + b["h"] + 2
                 and b["x"] - 1 <= c.x <= b["x"] + b["w"] + 0.5]
        want = [c for c in (run.get("displayText") or run["text"]) if not c.isspace()]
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
            if run["type"] == "Equation" and run.get("eq"):
                b = run["bbox"]
                glyphs.append([run, b["x"], b["y"] + b["h"] * run["eq"]["base"], MATH])
                continue
            if run["type"] != "TextRun":
                continue
            items = self.take(run)
            text = run.get("displayText") or run["text"]     # 각주 번호는 displayText에만 있다
            flat = [(ch, it.x if i == 0 else None, it) for it in items for i, ch in enumerate(it.text) if not ch.isspace()]
            k = 0
            b, short = run["bbox"], sum(not ch.isspace() for ch in text) - len(flat)
            marks = [s for s in self.shapes if s.el.tag == SVG + "text" and b["x"] - 1 <= s.box[0] <= b["x"] + b["w"] + 1
                     and b["y"] <= s.box[3] <= b["y"] + b["h"] + 2] if short > 0 and any(map(private, text)) else []
            for ch in text:
                if ch.isspace():
                    glyphs.append([" ", None, None, None])
                elif short > 0 and private(ch):       # 원문자 등은 rhwp가 도형으로 그린다
                    short -= 1
                    if marks:
                        marks.pop()
                    else:
                        self.lost_marks += 1
                elif k < len(flat):
                    glyphs.append([flat[k][0], flat[k][1], flat[k][2].y, flat[k][2].style])
                    k += 1
            for ch, x, it in flat[k:]:
                glyphs.append([ch, x, it.y, it.style])
        while glyphs and glyphs[0][3] is None:
            glyphs.pop(0)
        if not any(g[3] for g in glyphs):
            return None
        for g in glyphs:                          # 한글은 이 글자도 가운뎃점으로 그린다
            if g[0] == "\u2024":
                g[0] = "·"
        words = [g for g in glyphs if g[3] and g[3] is not MATH]
        if not words:                             # 수식만 있는 줄
            glyphs = [g for g in glyphs if g[3]]
        last = words[0] if words else None
        for g in glyphs:
            if g[3] is None:
                g[2], g[3] = last[2], last[3]
            elif g[3] is not MATH:
                last = g
        baselines = [g[2] for g in words or glyphs]
        base = max(set(baselines), key=baselines.count)

        # 같은 모양끼리 묶는다
        groups = []
        for ch, x, y, style in glyphs:
            if style is MATH:
                groups.append(((None, None, y, MATH), [(ch, x, ch["bbox"]["w"])]))
                continue
            chain, size, bold, scale, *_ = style
            face, advance, fake = self.fonts.pick(chain, bold, scale, ch)
            key = (face, fake, y, style)
            if not groups or groups[-1][0] != key:
                groups.append((key, []))
            groups[-1][1].append((ch, x, advance * size))
        flat = [(ch, x, adv, gi) for gi, (_, items) in enumerate(groups) for ch, x, adv in items]
        end = node["bbox"]["x"] + node["bbox"]["w"]
        out, cursor, at = [], left, 0
        for gi, (key, items) in enumerate(groups):
            if key[3] is MATH:
                found, x, w = items[0]
                extra = f";margin-left:{n(x - cursor)}px" if abs(x - cursor) >= 0.15 else ""
                if abs(key[2] - base) > 0.05:
                    extra += f";vertical-align:{n(base - key[2])}px"
                out.append((None, self.math(found, extra)))
                cursor = x + w
                at += 1
                continue
            face, fake, y, (chain, size, bold, scale, fill, stroke, slant) = key
            start = items[0][1] if items[0][1] is not None else cursor
            deltas, gaps = [], []
            for i, (ch, x, adv) in enumerate(items):
                following = flat[at + i + 1] if at + i + 1 < len(flat) else None
                if ch != " " and x is not None and following and following[0] != " " \
                        and following[1] is not None and isinstance(following[0], str):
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
            css = [f"font:{'' if slant == 'normal' else slant + ' '}{'bold ' if fake else ''}{n(size)}px/0 {face}"]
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
        inner = "".join(text if css is None else f'<span style="{css}">{html.escape(text)}</span>' for css, text in out)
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

        self.snap_lines(node, cells, xs)
        rows, outer = [], [0, 0]                   # outer: 표 위·아래 바깥 테두리 굵기
        for r in range(len(ys) - 1):
            tds = []
            for x0, x1, y1, cell in sorted(placed[r], key=lambda t: t[0]):
                box = (xs[x0], ys[r], xs[x1], ys[y1])
                attrs = (f' colspan="{x1 - x0}"' if x1 - x0 > 1 else "") + (f' rowspan="{y1 - r}"' if y1 - r > 1 else "")
                style, left, top = self.decorate(box)
                for i, side in enumerate(("top", "bottom")):
                    edge = re.search(rf"border-{side}:([\d.]+)px", style) if (r == 0, y1 == len(ys) - 1)[i] else None
                    if edge:
                        outer[i] = max(outer[i], 1, int(float(edge[1])))
                inner = ""
                if cell is not None:
                    holder = []
                    self.cells.append((box, holder))
                    body = self.flow(cell.get("children", []), box[0], box[1], box[2] - box[0])
                    move = f"margin:{n(-top)}px 0 0 {n(-left)}px;" if left or top else ""
                    inner = Cell(f'<div class="c" style="{move}width:{n(box[2] - box[0])}px">', body, holder)
                tds.append((f'<td{attrs}{f" style={chr(34)}{style}{chr(34)}" if style else ""}>', inner))
            rows.append((ys[r + 1] - ys[r], tds))
        return TableOut(xs, rows, outer)

    def snap_lines(self, node, cells, xs):
        """rhwp는 합친 칸만 있는 줄의 열 폭을 똑같이 나눠, 그 칸의 가로선을 엉뚱한 곳에서 끊는다.
        등분한 자리에 정확히 걸린 선 끝만 실제 열 위치로 옮긴다."""
        starts = {}
        for c in cells:
            if c.get("col") is not None:
                starts.setdefault(c["col"], c["bbox"]["x"])
        starts[node.get("cols", 0)] = xs[-1]
        for c in cells:
            x, y, w, h = (c["bbox"][k] for k in "xywh")
            last = next((k for k, v in sorted(starts.items()) if k > c.get("col", 0) and abs(v - x - w) < 1.2), None)
            if last is None or last - c.get("col", 0) < 2:
                continue
            count = last - c["col"]
            for s in self.lines:
                a, b = _f(s.el, "x1"), _f(s.el, "x2")
                level = _f(s.el, "y1")
                if level != _f(s.el, "y2") or min(abs(level - y), abs(level - y - h)) > 1 or a < x - 1 or b > x + w + 1:
                    continue
                ends = [a, b]
                for i, end in enumerate(ends):
                    k = round((end - x) / (w / count))
                    if 0 < k < count and abs(end - x - k * w / count) < 0.6 and min(abs(end - v) for v in xs) > 1.5 \
                            and c["col"] + k in starts:
                        ends[i] = starts[c["col"] + k]
                if ends != [a, b] and ends[1] - ends[0] > 1:
                    s.el.set("x1", str(ends[0]))
                    s.el.set("x2", str(ends[1]))
                    s.box = _box(s.el)
                    self.snapped += 1

    def decorate(self, box):
        """칸을 둘러싼 SVG 선·배경을 CSS 테두리·배경으로 바꾼다."""
        x0, y0, x1, y1 = box
        css, widths = [], {}
        for side in ("top", "right", "bottom", "left"):
            across = side in ("top", "bottom")
            at = {"top": y0, "bottom": y1, "left": x0, "right": x1}[side]
            start, end = (x0, x1) if across else (y0, y1)
            slack = min(3, (end - start) / 3)
            hits = []                                 # (시작, 끝, 선 위치, 선)
            for s in self.lines:
                a, b, c, d = s.box
                if not across:
                    a, b, c, d = b, a, d, c
                if d - b < 6 and c - a > d - b and abs((b + d) / 2 - at) < 2.6 and min(c, end) - max(a, start) > slack:
                    hits.append((a, c, (b + d) / 2, s))
            if not hits:
                continue
            # 큰 칸은 변의 일부에만 선이 있거나 구간마다 선이 다를 수 있다. 변 전체가 같을 때만 이 칸의 테두리로 삼고,
            # 아니면 맞닿은 칸에 맡긴다. 아무 칸도 맡지 않은 구간은 leftover_lines()가 그대로 그린다
            cuts = sorted({start, end, *(min(max(v, start), end) for h in hits for v in h[:2])})
            looks = {self.border([h for h in hits if h[0] <= (lo + hi) / 2 <= h[1]])
                     for lo, hi in zip(cuts, cuts[1:]) if hi - lo > slack}
            widths[side] = max((look[0] for look in looks if look), default=0)
            if len(looks) != 1 or None in looks:
                continue
            shown, kind, color = looks.pop()
            css.append(f"border-{side}:{n(shown)}px {kind} {color}")
            for h in hits:
                h[3].used = True
                h[3].painted.append((start, end))
        for s in self.fills:
            a, b, c, d = s.box
            if a <= x0 + 1.5 and b <= y0 + 1.5 and c >= x1 - 1.5 and d >= y1 - 1.5 and \
                    (c - a) * (d - b) < (x1 - x0) * (y1 - y0) * 1.3 + 40:
                paint = self.paint(s.el.get("fill"), box)
                if paint:
                    css.append(f"background:{paint}")
                    s.used = True
        return ";".join(css), max(1, int(widths["left"])) / 2 if widths.get("left") else 0, \
            max(1, int(widths["top"])) / 2 if widths.get("top") else 0

    @staticmethod
    def border(hits):
        """겹쳐 있는 선들 -> (굵기, 종류, 색). 선이 없으면 None"""
        if not hits:
            return None
        el = max((h[3].el for h in hits), key=lambda e: _f(e, "stroke-width"))
        width = _f(el, "stroke-width", 1)
        spread = max(h[2] for h in hits) - min(h[2] for h in hits)
        kind, dash = "solid", el.get("stroke-dasharray")
        if spread > 1:
            kind, width = "double", max(3, spread + width)
        elif dash:
            first = float(re.split(r"[ ,]+", dash)[0])
            kind = "dotted" if first <= width * 1.6 else "dashed"
        # 브라우저는 표 테두리를 정수 픽셀로 그린다. 0.4mm(1.44px)를 1px로 내리면 0.12mm 선과 구별되지 않는다
        shown = 2 if 1.3 <= width < 2 else max(1, round(width)) if width >= 0.75 else width
        return shown, kind, el.get("stroke")

    def leftover_lines(self):
        """칸 테두리로 옮긴 표 선에서 어느 칸도 그리지 않은 구간"""
        out = []
        for s in self.lines:
            if not s.painted:
                continue
            across = s.box[2] - s.box[0] > s.box[3] - s.box[1]
            axis = "x" if across else "y"
            low, high = sorted((_f(s.el, axis + "1"), _f(s.el, axis + "2")))
            for a, b in sorted(s.painted) + [(high, high)]:
                if min(a, high) - low > 3:
                    el = ET.Element(s.el.tag, {**s.el.attrib, axis + "1": str(low), axis + "2": str(min(a, high))})
                    out.append(Item(el, _box(el), s.order))
                low = max(low, b)
        return out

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
                    # 테두리가 합쳐진 표는 바깥 테두리의 절반만큼 줄 높이 합보다 크다
                    above, below = (width / 2 for width in made.outer)
                    made.margin = (b["y"] - above - cursor, made.xs[0] - left)
                    out.append(made)
                    cursor = b["y"] + sum(h for h, _ in made.rows) + below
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
            pad = 6 if cluster[0].el.get("class") == "art" else 1   # 다시 그린 묶음은 화살촉이 조금 나올 수 있다
            x0, y0 = min(i.box[0] for i in cluster) - pad, min(i.box[1] for i in cluster) - pad
            x1, y1 = max(i.box[2] for i in cluster) + pad, max(i.box[3] for i in cluster) + pad
            body, needed = [], {}
            for i in cluster:
                self.svg_fonts(i.el)
                text = to_svg(i.el)
                for ref in re.findall(r"url\(#([^)]+)\)", text):
                    if ref in self.defs:
                        needed[ref] = self.defs[ref]
                body.append(text)
            defs = "".join(to_svg(simple_gradient(d)) for d in needed.values())
            text = (f"<defs>{defs}</defs>" if defs else "") + "".join(body)
            if "<text" not in text:                   # 도형마다 한 줄씩. 글자가 있으면 공백이 보일 수 있어 그대로 둔다
                text = "\n" + text.replace("><", ">\n<") + "\n"
            text = re.sub(r'(url\(#|\bid=")', rf"\g<1>p{self.number}", text)
            group = cluster[0].group
            link = f' data-gtree="{html.escape(group["file"])}"' if group and group.get("file") else ""
            out.append(f'<svg class="s"{link} style="left:{n(x0 - origin[0])}px;top:{n(y0 - origin[1])}px{level}" '
                       f'width="{n(x1 - x0)}" height="{n(y1 - y0)}" '
                       f'viewBox="{n(x0)} {n(y0)} {n(x1 - x0)} {n(y1 - y0)}">{text}</svg>')
            cluster.clear()

        for item in sorted(items, key=lambda i: i.order):
            tag = item.el.tag.replace(SVG, "")
            if tag == "image" or (tag == "svg" and len(item.el) == 1 and item.el[0].tag == SVG + "image"):
                flush()
                out.append(self.image(item, origin, level))
                continue
            if cluster and item.group is not cluster[0].group:
                flush()
            if cluster and item.group is None:
                a, b, c, d = item.box
                x0, y0 = min(i.box[0] for i in cluster) - 4, min(i.box[1] for i in cluster) - 4
                x1, y1 = max(i.box[2] for i in cluster) + 4, max(i.box[3] for i in cluster) + 4
                if a > x1 or c < x0 or b > y1 or d < y0:
                    flush()
            cluster.append(item)
        flush()
        return "\n".join(out)

    def svg_fonts(self, el):
        """도형 안에 그대로 남는 글자도 문서에 넣은 글꼴을 쓰게 한다."""
        for text in el.iter(SVG + "text"):
            if text.text and text.text.strip() and not text.get("done"):
                bold = text.get("font-weight") == "bold"
                faces = [self.fonts.pick(text.get("font-family", ""), bold, 1.0, ch)[0] for ch in text.text if not ch.isspace()]
                text.set("font-family", ",".join(dict.fromkeys(faces)))
                text.set("done", "1")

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
        self.lines = [s for s in self.shapes if s.el.tag == SVG + "line" and s.group is None]
        self.fills = [s for s in self.shapes if s.el.tag == SVG + "rect" and s.el.get("stroke", "none") == "none"
                      and s.group is None]
        width, height = self.tree["bbox"]["w"], self.tree["bbox"]["h"]
        parts = []
        for node in self.tree["children"]:
            if node["type"] in ("Body", "Header", "Footer", "FootnoteArea"):
                name = {"Body": "main", "Header": "header", "Footer": "footer", "FootnoteArea": "aside"}[node["type"]]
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

        placed = []                                   # 줄 밖에 떠 있는 수식
        for node in find_nodes(self.tree, "Equation"):
            if node.get("eq") and not node["done"]:
                b = node["bbox"]
                placed.append(f'<div class="x" style="left:{n(b["x"])}px;top:{n(b["y"] + b["h"] * node["eq"]["base"])}px;'
                              f'font-size:0;line-height:0">{self.math(node)}</div>')
        self.math_drawn = sum(1 for s in self.shapes if not s.used and s.el.tag == SVG + "g" and not s.el.get("class"))

        # 쪽 바탕과 같은 흰 사각형은 뺀다
        rest = [s for s in self.shapes if not s.used and not (
            s.el.tag == SVG + "rect" and s.el.get("fill") == "#ffffff" and s.el.get("stroke", "none") == "none"
            and (s.box[2] - s.box[0]) > width * 0.7 and (s.box[3] - s.box[1]) > height * 0.7)] + self.leftover_lines()
        page_level = []
        spans = defaultdict(list)
        for s in rest:
            if s.group is not None:
                spans[id(s.group)].append(s.box)
        for s in rest:
            box = s.box
            if s.group is not None:                   # 묶음은 통째로 한 칸에 넣거나 쪽에 놓는다
                x0, y0, x1, y1 = zip(*spans[id(s.group)])
                box = (min(x0), min(y0), max(x1), max(y1))
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            home = [c for c in self.cells if c[0][0] - 1 <= box[0] and c[0][2] + 1 >= box[2]
                    and c[0][1] - 1 <= box[1] and c[0][3] + 1 >= box[3] and c[0][0] <= cx <= c[0][2] and c[0][1] <= cy <= c[0][3]]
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
        out.extend(placed)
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
        return (f'<section class="page" id="page{self.number}" style="width:{n(width)}px;height:{n(height)}px">\n'
                + "\n".join(part for part in out if part) + "\n</section>")

    def join(self, body):
        return "".join(part if isinstance(part, str) else part.html(self) for part in body)


class Cell:
    def __init__(self, head, body, holder):
        self.head, self.body, self.holder = head, body, holder


class TableOut:
    def __init__(self, xs, rows, outer):
        self.xs, self.rows, self.margin, self.outer = xs, rows, (0, 0), outer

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
    text = ET.tostring(el, encoding="unicode").replace(' done="1"', "")
    text = re.sub(r'\s+xmlns(:\w+)?="[^"]*"', "", text)
    text = re.sub(r"\d+\.\d{3,}", lambda m: n(float(m[0])), text)
    return re.sub(r">\s+<", "><", text).strip()


def read_source(source, work):
    """-> (원본의 구역·바탕쪽 XML을 순서대로, 읽은 HWPX 경로). HWP는 HWPX로 바꿔 읽는다."""
    if source.suffix.lower() != ".hwpx":
        target = Path(work) / "source.hwpx"
        result = subprocess.run([find_rhwp(), "export-hwpx", str(source), str(target)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode or not target.exists():
            raise RuntimeError(f"rhwp export-hwpx 실패: {result.stderr.strip()[-300:]}")
        source = target
    with zipfile.ZipFile(source) as archive:
        names = [(m[1], int(m[2]), name) for name in archive.namelist()
                 if (m := re.search(r"Contents/(section|masterpage)(\d+)\.xml$", name))]
        sections = [(kind, ET.fromstring(archive.read(name))) for kind, _, name in sorted(names, key=lambda t: (t[0] != "section", t[1]))]
    return sections, source


def read_rotations(sections):
    """기울어진 그림의 [rhwp가 그린 폭·높이, 실제 폭·높이, 각도]를 읽는다."""
    result = []
    for _, root in sections:
        for pic in root.iter():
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


def find_nodes(node, kind):
    """배치 트리에서 kind 노드를 나온 순서대로"""
    if node["type"] == kind:
        yield node
    for child in node.get("children", []):
        yield from find_nodes(child, kind)


def top_groups(node, kinds=("Group",)):
    """다른 묶음에 들지 않은 Group 노드. kinds를 주면 묶이지 않은 그 종류의 노드(표·각주 선은 뺀다)"""
    if node["type"] in kinds:
        yield node
        return
    if node["type"] == "Group" or ("Line" in kinds and node["type"] == "FootnoteArea"):
        return
    for child in node.get("children", []):
        if "Line" in kinds and child["type"] == "Line" and node["type"] in ("Table", "Cell"):
            continue
        yield from top_groups(child, kinds)


def leaves(group):
    if group["type"] != "Group":                      # 묶이지 않은 도형 하나
        yield group
    for child in group.get("children", []):
        if child["type"] == "Group":
            yield from leaves(child)
        elif child["type"] in ("Rect", "Ellipse", "Path", "Line", "Image"):
            yield child


# ───────────────────────── 그리기 개체 ─────────────────────────
STROKES = ("line", "connectLine", "arc", "polygon", "curve")
UNSURE = {"ole": "OLE 개체", "chart": "차트", "textart": "글맵시", "video": "동영상"}


def object_box(obj):
    kind = obj["type"]
    if kind in ("rect", "image"):
        return obj["x"], obj["y"], obj["x"] + obj["w"], obj["y"] + obj["h"]
    if kind in ("circle", "ellipse"):
        rx, ry = (obj["r"], obj["r"]) if kind == "circle" else (obj["rx"], obj["ry"])
        return obj["cx"] - rx, obj["cy"] - ry, obj["cx"] + rx, obj["cy"] + ry
    points = ([(obj["x1"], obj["y1"]), (obj["x2"], obj["y2"])] if kind == "line"
              else obj.get("points") or obj.get("curve") or obj.get("controls"))
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def redraw(objects, group):
    """GTree 도형을 rhwp가 정한 묶음 자리에 맞춘 <g>로 만든다. 자리가 맞지 않으면 None.

    글자는 본문처럼 HTML로 놓으므로 뺀다. 두 쪽의 도형은 차례와 종류가 같아서 배율과 위치를 바로 구할 수 있다."""
    objects, nodes = [o for o in objects if o["type"] != "text"], list(leaves(group))
    kinds = {"rect": ("Rect",), "circle": ("Ellipse",), "ellipse": ("Ellipse",), "image": ("Image",)}
    if len(objects) != len(nodes) or any(n["type"] not in kinds.get(o["type"], ("Path", "Line")) for o, n in zip(objects, nodes)):
        return None
    xs, ys = [], []
    for obj, node in zip(objects, nodes):
        if obj["type"] == "arc":                      # rhwp의 호는 상자도 틀릴 수 있다
            continue
        (x0, y0, x1, y1), b = object_box(obj), node["bbox"]
        xs += [(x0, b["x"]), (x1, b["x"] + b["w"])]
        ys += [(y0, b["y"]), (y1, b["y"] + b["h"])]
    if not xs:
        return None
    mean = [statistics.fmean(v[i] for v in axis) for axis in (xs, ys) for i in (0, 1)]
    spread = sum((u - mean[0]) ** 2 for u, _ in xs) + sum((u - mean[2]) ** 2 for u, _ in ys)
    if not spread:
        return None
    scale = (sum((u - mean[0]) * (v - mean[1]) for u, v in xs) + sum((u - mean[2]) * (v - mean[3]) for u, v in ys)) / spread
    x, y = mean[1] - scale * mean[0], mean[3] - scale * mean[2]
    error = [abs(x + scale * u - v) for u, v in xs] + [abs(y + scale * u - v) for u, v in ys]
    if scale <= 0 or statistics.quantiles(error, n=20)[-1] > 1.5:
        return None
    body = "".join(render_object(obj) for obj in objects)
    # to_svg가 소수 둘째 자리로 줄이므로 배율은 100배로 적는다
    return ET.fromstring(f'<g xmlns="http://www.w3.org/2000/svg" class="art" transform="translate({x:.2f},{y:.2f}) scale(.01) '
                         f'scale({scale * 100:.2f})">{body}</g>')


def redraw_single(objects, corner, node):
    """묶이지 않은 도형 하나를 rhwp가 정한 자리에 맞춘 <g>로 만든다. corner는 GTree 좌표의 도형 상자 왼쪽 위"""
    scale, b = 1 / (75 * SVG_SCALE), node["bbox"]
    body = "".join(render_object(obj) for obj in objects if obj["type"] != "text")
    return ET.fromstring(f'<g xmlns="http://www.w3.org/2000/svg" class="art" transform="translate({b["x"] - scale * corner[0]:.2f},'
                         f'{b["y"] - scale * corner[1]:.2f}) scale(.01) scale({scale * 100:.2f})">{body}</g>')


def read_objects(source, hwpx, trees, media, work):
    """그리기 개체를 hml2html과 같은 방식(GTree)으로 읽는다. -> (저장한 개수, 경고)

    - media가 있으면 개체마다 편집용 .gtree와 표시용 .svg를 저장하고 묶음 노드에 파일 이름을 단다.
    - rhwp는 호의 모양과 연결선 화살표 방향을 틀리게 그린다. 그런 묶음은 GTree로 그린 것을 group["art"]에 둔다."""
    hml = Path(work) / "source.hml"
    convert_file(hwpx, hml)
    root = ET.parse(hml).getroot()
    warnings = []
    if source.suffix.lower() == ".hwp":
        problem = apply_connector_directions(source, root)
        warnings += [problem] if problem else []
    containers, singles = [], []

    def walk(el):
        for child in el:
            if child.tag == "CONTAINER":
                containers.append(child)
            else:
                if child.tag in hml2html.SHAPE_TAGS:
                    singles.append(child)
                walk(child)

    walk(root)
    count, seen, skipped = Counter(), set(), Counter()
    if media:
        media = Path(media)
        media.mkdir(parents=True, exist_ok=True)

    def save(data, kind):
        svg = render_gtree(data)
        if kind == "shape":                       # 글머리표처럼 똑같은 도형은 한 번만
            if svg in seen:
                return None
            seen.add(svg)
        count[kind] += 1
        name = f"{source.stem}_{kind}_{count[kind]:03d}"
        (media / f"{name}.gtree").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        (media / f"{name}.svg").write_text(svg, encoding="utf-8")
        return f"{media.name}/{name}.gtree"

    groups = [g for tree in trees for g in top_groups(tree)]
    free = set(range(len(groups)))
    for index, container in enumerate(containers):
        size = container.find("SHAPEOBJECT/SIZE")
        w, h = (float(size.get(key)) / 75 for key in ("Width", "Height"))
        # 한 쪽에 묶음이 여럿이면 rhwp의 차례가 뒤집히기도 하므로 크기와 도형 수로 찾는다
        parts = sum(el.tag in hml2html.SHAPE_TAGS or el.tag == "PICTURE" for el in container.iter())
        near = [i for i in free if abs(groups[i]["bbox"]["w"] - w) + abs(groups[i]["bbox"]["h"] - h) < 2]
        found = min(near, key=lambda i: (abs(len(list(leaves(groups[i]))) - parts), abs(i - index)), default=None)
        group = None
        if found is not None:
            free.discard(found)
            group = groups[found]
        wrong = any(el.tag in ("ARC", "CONNECTLINE") for el in container.iter())
        try:
            builder = GTreeBuilder(hml2html)
            builder._root = root
            builder.consume_container(container)
            if group and wrong:
                group["art"] = None if builder.warnings else redraw(copy.deepcopy(builder.objects), group)
            if media:
                name = save(builder.build(), "graph")
                if group:
                    group["file"] = name
                if builder.warnings:
                    skipped["편집용 그림 파일에 옮기지 못한 부분이 있어요"] += 1
        except (Exception, SystemExit) as exc:
            skipped[f"편집용 그림 파일을 만들지 못했어요({exc})"] += 1
        if wrong and not (group and group.get("art") is not None):
            skipped["호나 연결선이 든 그림의 모양·화살표 방향이 다를 수 있어요"] += 1
    lone = [node for tree in trees for node in top_groups(tree, ("Path", "Line"))]
    for shape in singles:
        if shape.tag in ("ARC", "CONNECTLINE"):
            try:
                builder = GTreeBuilder(hml2html)
                builder._root = root
                builder.consume_shape(shape)
                part = builder.get_sc(shape)
                box = builder.transformed_bbox(part, builder.apply_shape_position(shape, builder.get_render_matrix(part)))
                w, h = ((box[i + 2] - box[i]) / (75 * SVG_SCALE) for i in (0, 1))
                same = [node for node in lone if abs(node["bbox"]["w"] - w) + abs(node["bbox"]["h"] - h) < 2]
                if not same or builder.warnings:
                    raise ValueError
                lone = [node for node in lone if node is not same[0]]
                same[0]["art"] = redraw_single(builder.objects, box, same[0])
            except (Exception, SystemExit):
                skipped["묶이지 않은 호·연결선의 모양·화살표 방향이 다를 수 있어요"] += 1
        text = shape.find(".//DRAWTEXT/PARALIST")
        if not media or (shape.tag == "RECTANGLE" and text is not None and "".join(text.itertext()).strip()):
            continue                                  # 글상자는 본문에 글로 들어간다
        try:
            builder = GTreeBuilder(hml2html)
            builder._root = root
            builder.consume_shape(shape)
            if builder.objects:
                save(builder.build(1, 1), "shape")
        except (Exception, SystemExit) as exc:
            skipped[f"편집용 도형 파일을 만들지 못했어요({exc})"] += 1
    return dict(count), warnings + [f"{text}: {times}개" for text, times in skipped.items()]


def count_objects(sections, trees):
    """원본과 배치 트리의 묶음·도형 수를 견준다."""
    source, result, unsure = Counter(), Counter(), Counter()

    def walk(el, grouped):
        for child in el:
            tag = child.tag.split("}")[-1]
            if tag in UNSURE:
                unsure[UNSURE[tag]] += 1
            if tag == "container" and not grouped:
                source["group"] += 1
            if tag in STROKES or tag in ("rect", "ellipse"):
                kind = "rect" if tag == "rect" else "ellipse" if tag == "ellipse" else "stroke"
                source[("in " if grouped else "") + kind] += 1
            walk(child, grouped or tag == "container")

    for kind, root in sections:
        if kind == "section":
            walk(root, False)

    names = {"Rect": "rect", "Ellipse": "ellipse", "Path": "stroke", "Line": "stroke"}

    def look(node, parent):
        if node["type"] == "Group":
            result["group"] += 1
            for leaf in leaves(node):
                if leaf["type"] in names:
                    result["in " + names[leaf["type"]]] += 1
            return
        if node["type"] in names and not (node["type"] == "Line" and parent in ("Table", "Cell", "FootnoteArea")):
            result[names[node["type"]]] += 1
        for child in node.get("children", []):
            look(child, node["type"])

    for tree in trees:
        look(tree, "")
    shapes = [k for k in source if k != "group"]
    return {"source": sum(source[k] for k in shapes), "missing": sum(max(0, source[k] - result[k]) for k in shapes),
            "groups": source["group"], "groups_missing": max(0, source["group"] - result["group"]), "unsure": dict(unsure)}


# ───────────────────────── 수식 ─────────────────────────
WORDS = {"THEREFORE": "∴", "BECAUSE": "∵", "LSLANT": "/", "BULLET": "∙",
         "larrow": "←", "rarrow": "→", "uparrow": "↑", "downarrow": "↓", "lrarrow": "↔", "udarrow": "↕",
         "LARROW": "⇐", "RARROW": "⇒", "UPARROW": "⇑", "DOWNARROW": "⇓", "LRARROW": "⇔", "UDARROW": "⇕",
         "nwarrow": "↖", "nearrow": "↗", "searrow": "↘", "swarrow": "↙",
         "GAMMA": "Γ", "DELTA": "Δ", "THETA": "Θ", "LAMBDA": "Λ", "XI": "Ξ", "PI": "Π", "SIGMA": "Σ", "UPSILON": "Υ",
         "PHI": "Φ", "PSI": "Ψ", "OMEGA": "Ω"}

GLUED = re.compile(r"(?<![A-Za-z\\])(sinh|cosh|tanh|coth|(?:sin|cos(?!ec)|tan|cot)(?!h(?![A-Za-z]))|sec|csc|min)(?=[A-Za-z])")
UPRIGHT = re.compile(r"(?<![\\A-Za-z])(cot|sec|csc|cosec|coth|det|gcd|dim|ker|hom|arg|mod|Pr|lg)(?![A-Za-z])")


def to_latex(script):
    """hml2html의 변환기가 놓치는 낱말만 먼저 기호로 바꾼다."""
    script = re.sub(r"(?<![A-Za-z])(" + "|".join(WORDS) + r")(?![A-Za-z])", lambda m: f" {WORDS[m[1]]} ", script)
    # 한글은 붙여 쓴 sint도 함수 sin(정체)과 변수 t(이탤릭)로 읽는다. 따옴표 안은 글이므로 둔다
    script = "".join(part if part.startswith('"') else GLUED.sub(r"\1 ", part) for part in re.split(r'("[^"]*")', script))
    script = script.replace("+-", " ± ").replace("-+", " ∓ ").replace("!=", " ≠ ").replace("==", " ≡ ")
    latex = hwp_script_to_latex(re.sub(r"\brm\s+bold\b", "bold", script))
    latex = re.sub(r"(?<![\\A-Za-z])bold(?=[\s{\\])", r"\\boldsymbol ", latex)
    latex = UPRIGHT.sub(lambda m: rf"\operatorname{{{m[1]}}}" if m[1] in ("cosec", "mod") else rf"\{m[1]} ", latex)
    inner = r"\{((?:[^{}]|\{[^{}]*\})*)\}"
    latex = re.sub(r"(?<![\\A-Za-z])root\s*" + inner + r"\s*of\s*" + inner, r"\\sqrt[\1]{\2}", latex)
    # 한글은 프라임 뒤에 아래첨자를 잇는다. 그대로 두면 KaTeX가 둘을 위아래로 쌓는다
    return re.sub(r"(\\[A-Za-z]+|[A-Za-z])\s*((?:'\s*)+)_", lambda m: "{" + m[1] + m[2].replace(" ", "") + "}_", latex)


def read_equations(sections):
    """원본 수식을 문서 순서대로 읽고 KaTeX HTML을 붙인다. 그리지 못하면 html이 None."""
    result = []
    for _, root in sections:
        for el in root.iter():
            if not el.tag.endswith("}equation"):
                continue
            part = {child.tag.split("}")[1]: child for child in el}
            size = part.get("sz")
            script = (part["script"].text or "") if "script" in part else ""
            result.append({"index": len(result), "script": script,
                           "w": float(size.get("width", 0)) / 75 if size is not None else 0,
                           "h": float(size.get("height", 0)) / 75 if size is not None else 0,
                           "size": float(el.get("baseUnit", 1000)) / 75, "base": float(el.get("baseLine", 66)) / 100,
                           "color": el.get("textColor", "#000000"), "html": None})
    node = shutil.which("node") or shutil.which("node", path=r"C:\Program Files\nodejs")
    if not result or not node:
        return result
    latex = []
    for eq in result:
        try:
            latex.append(to_latex(eq["script"]))
        except Exception:
            latex.append("\\undefined")               # KaTeX가 거부하므로 원래 그림으로 남는다
    done = subprocess.run([node, str(KATEX / "render.js")], input=json.dumps(latex), capture_output=True,
                          text=True, encoding="utf-8")
    if done.returncode == 0:
        for eq, made in zip(result, json.loads(done.stdout)):
            eq["html"] = made if eq["script"].strip() else None
        for eq, code in zip(result, latex):
            # &와 < 뒤를 띄우면 HTML에서 &amp;로 바꾸지 않아도 되어 코드를 그대로 읽고 고칠 수 있다
            eq["latex"] = re.sub(r"([&<])(?! )", r"\1 ", " ".join(code.split()))
    return result


def math_group(b, shapes):
    """수식 자리 b에 rhwp가 그린 SVG 묶음"""
    for s in shapes:
        if s.used or s.el.tag != SVG + "g":
            continue
        move = GROUP_MOVE.match(s.el.get("transform", ""))
        if move and abs(float(move[1]) - b["x"]) < 0.2 and abs(float(move[2]) - b["y"]) < 0.2:
            return s
    return None


# rhwp가 그린 수식의 한컴 수식 글꼴 글자 -> 보통 글자
MATH_CHARS = {**{0xE000 + i: chr(65 + i) for i in range(26)}, **{0xE0E5 + i: chr(97 + i) for i in range(26)},
              **{0xE034 + i: "1234567890"[i] for i in range(10)}, 0xE048: "+", 0xE055: "<", 0xE056: ">"}


GREEK = dict(zip("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon "
                 "phi chi psi omega".split(), "αβγδεζηθικλμνξοπρστυφχψω"))
GREEK_SHAPES = str.maketrans("ϵϕϑϱϖς", "εφθρπσ")


def drawn_math(group):
    """-> (숫자와 + < > 차례, 영문자 수, 그리스 글자 수)"""
    text = "".join(t.text or "" for t in group.el.iter(SVG + "text")).translate(MATH_CHARS)
    greek = unicodedata.normalize("NFKC", text).lower().translate(GREEK_SHAPES)
    return ("".join(ch for ch in text if ch in "0123456789+<>"), Counter(ch for ch in text if ch.isascii() and ch.isalpha()),
            Counter(ch for ch in greek if ch in GREEK.values()))


def written_math(script):
    script = re.sub(r"<->|->|<-|<<|>>|<=|>=|=>|\+-|-\+", " ", script)
    greek = Counter()
    for word in re.findall(r"[a-z]+", script.lower()):
        name = word.removeprefix("var")
        if name in GREEK:
            greek[GREEK[name]] += 1
        else:                                     # alphax처럼 붙여 쓴 낱말은 그려졌을 수도 있다고만 본다
            greek.update({"?" + GREEK[g]: 1 for g in GREEK if len(g) > 3 and g in word})
    return ("".join(ch for ch in script if ch in "0123456789+<>"), Counter(ch for ch in script if ch.isascii() and ch.isalpha()),
            greek)


def math_differs(written, drawn):
    """원본 스크립트와 그려진 글자의 차이. 명령 낱말의 글자는 그려지지 않으므로 영문자는 모자란 것만 센다."""
    if drawn is None:
        return 99
    a, b = Counter(written[0]), Counter(drawn[0])
    greek = sum(abs(written[2][g] - drawn[2][g]) for g in {*written[2], *drawn[2]}
                if not g.startswith("?") and not written[2]["?" + g])
    return sum(((a - b) + (b - a) + (drawn[1] - written[1])).values()) + greek + (a == b and written[0] != drawn[0]) * 0.5


def mark_copies(pages, trees, svgs, count):
    """문단이 쪽을 넘어가면 rhwp는 앞쪽의 수식을 다음 쪽 첫머리에 줄도 없이 한 번 더 그린다. 그런 자리에 copy를 단다.
    원본보다 많이 그려진 수만큼만 있을 때 믿는다."""
    extra, before = [], set()
    for page, tree, svg in zip(pages, trees, svgs):
        loose = {id(child) for column in find_nodes(tree, "Column") for child in column.get("children", [])}
        left, seen = [s for s in svg[0] if s.el.tag == SVG + "g"], set()
        for node in page:
            node["copy"] = False
            group = math_group(node["bbox"], left)
            if group:
                left.remove(group)
                look = (round(node["bbox"]["w"], 1), "".join(t.text or "" for t in group.el.iter(SVG + "text")))
                seen.add(look)
                if id(node) in loose and look in before:
                    extra.append(node)
        before = seen
    if len(extra) <= sum(map(len, pages)) - count:
        for node in extra:
            node["copy"] = True


def match_equations(equations, trees, svgs):
    """배치 트리의 수식 자리마다 원본 수식을 짝짓는다. -> 쪽마다 [수식 또는 None]

    둘 다 문서 순서이므로 크기와 글자 차이가 가장 작도록 순서를 맞춘다. 좁은 곳에서는 rhwp가 높이만 줄이므로
    높이는 가볍게 본다. y<2x와 y>2x처럼 크기가 같은 수식이 있어 글자까지 맞아야 잇는다. 짝이 없는 자리는 None이고, 그때는 rhwp가 그린 수식을 그대로 쓴다."""
    pages = [list(find_nodes(tree, "Equation")) for tree in trees]
    mark_copies(pages, trees, svgs, len(equations))
    pages = [[node for node in page if not node["copy"]] for page in pages]
    spots = [node["bbox"] for page in pages for node in page]
    groups = []
    for page, svg in zip(pages, svgs):
        left = [s for s in svg[0] if s.el.tag == SVG + "g"]
        for node in page:                         # 한자리에 겹친 수식도 차례대로 하나씩 잇는다
            groups.append(math_group(node["bbox"], left))
            if groups[-1]:
                left.remove(groups[-1])
    drawn = [drawn_math(g) if g else None for g in groups]
    written = [written_math(e["script"]) for e in equations]
    band, gap, far = abs(len(equations) - len(spots)) + 60, 6.0, float("inf")

    def differ(i, j):
        e, b = equations[i], spots[j]
        return abs(e["w"] - b["w"]) + 0.3 * abs(e["h"] - b["h"]) + 3 * math_differs(written[i], drawn[j])

    # 띠 안에서만 계산하는 최소 편집 거리
    previous, steps = {j: j * gap for j in range(min(band, len(spots)) + 1)}, []
    for i in range(1, len(equations) + 1):
        row, step = {}, {}
        for j in range(max(0, i - band), min(len(spots), i + band) + 1):
            options = [(previous.get(j, far) + gap, 1), (row.get(j - 1, far) + gap, 2)]
            if j:
                options.append((previous.get(j - 1, far) + min(differ(i - 1, j - 1), 100), 0))
            row[j], step[j] = min(options)
        steps.append(step)
        previous = row
    chosen, i, j = [None] * len(spots), len(equations), len(spots)
    while i and j:
        move = steps[i - 1][j]
        if move == 0:
            i, j = i - 1, j - 1
            if abs(equations[i]["w"] - spots[j]["w"]) < 2 and math_differs(written[i], drawn[j]) < 1:
                chosen[j] = i
        elif move == 1:
            i -= 1
        else:
            j -= 1
    # 글과 떨어져 놓인 수식은 순서가 어긋난다. 크기와 글자가 맞는 스크립트가 한 가지일 때만 잇는다
    free, found = set(range(len(equations))) - set(chosen), True
    while found:                                  # 하나를 이으면 남은 자리의 후보가 줄어 더 이을 수 있다
        found = False
        for j in range(len(spots)):
            if chosen[j] is None:
                same = sorted(k for k in free if differ(k, j) < 0.3)
                if len({equations[k]["html"] for k in same}) == 1:
                    chosen[j] = same[0]
                    free.discard(same[0])
                    found = True
    # 앞뒤 수식이 맞고 그 사이에 자리와 스크립트가 하나씩만 남았으면 rhwp가 조금 다르게 그린 같은 수식이다
    for j in range(1, len(spots) - 1):
        if chosen[j] is None and None not in (chosen[j - 1], chosen[j + 1]) and chosen[j + 1] - chosen[j - 1] == 2:
            k = chosen[j - 1] + 1
            if k in free and abs(equations[k]["w"] - spots[j]["w"]) < 5 and math_differs(written[k], drawn[j]) <= 1:
                chosen[j] = k
                free.discard(k)
    made = {id(node): equations[k] for node, k in zip((node for page in pages for node in page), chosen)
            if k is not None and equations[k]["html"]}
    return [[made.get(id(node)) for node in find_nodes(tree, "Equation")] for tree in trees]


def katex_js():
    """아래첨자를 KaTeX 기본(0.15em)보다 한글 수식처럼 더 내린다. 덜 내리면 숫자 첨자가 옆 글자와 나란해 보인다."""
    text = (KATEX / "katex.min.js").read_text(encoding="utf-8")
    made, count = re.subn(r"sub1:\[[^\]]*\]", "sub1:[.24,.24,.24]", text)
    if count != 1:
        raise RuntimeError("KaTeX에서 아래첨자 위치 값을 찾지 못했습니다")
    return made


def katex_css():
    text = (KATEX / "katex.min.css").read_text(encoding="utf-8")

    def embed(match):
        data = base64.b64encode((KATEX / "fonts" / match[1]).read_bytes()).decode()
        return f'src:url(data:font/woff2;base64,{data}) format("woff2")'

    return re.sub(r'src:url\(fonts/([\w-]+\.woff2)\) format\("woff2"\)[^;}]*', embed, text)


# ───────────────────────── 빠진 것 찾기 ─────────────────────────
def squeeze(text):
    """견줄 글자만 남긴다. 사용자 정의 영역 글자는 rhwp가 다른 글자로 바꾸므로 뺀다."""
    return "".join("·" if ch == "\u2024" else ch for ch in text if not ch.isspace() and not private(ch)
                   and ch not in "\u200b\ufeff\u00ad")


def check_loss(sections, equations, text, made):
    """원본과 결과의 글자·수식·표·그림을 견준다."""
    source, paragraphs, count = Counter(), [], Counter()
    for kind, root in sections:
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if kind == "section" and tag in ("tbl", "pic"):
                count[tag] += 1
            if tag == "p" and kind == "section":
                own = squeeze("".join("".join(t.itertext()) for run in el for t in run if t.tag.endswith("}t")))
                if own:
                    paragraphs.append(own)
                    source.update(own)
    # <p>만 끊어 읽는다. 쪽이 나뉘면 사이에 다른 글이 끼므로 조각 단위로 찾는다
    shown = squeeze(text)
    missing = sum((source - Counter(shown)).values())
    lost = []
    if missing:
        for own in paragraphs:
            pieces = [own[i:i + 12] for i in range(0, len(own), 12)]
            if not any(piece in shown for piece in pieces):
                lost.append(own[:60])
    return {"text": {"source": sum(source.values()), "missing": missing, "examples": lost[:10],
                     "special_missing": made["lost_marks"]},
            "equations": {"source": len(equations), "missing": max(0, len(equations) - len(set(made["math"])) - made["math_drawn"]),
                          "as_drawing": made["math_drawn"], "copies_removed": made["math_copies"]},
            "tables": {"source": count["tbl"], "result": made["tables"], "missing": max(0, count["tbl"] - made["tables"])},
            "images": {"source": count["pic"], "result": made["images"], "missing": max(0, count["pic"] - made["images"])},
            "objects": made["objects"],
            "unread_elements": dict(made["dropped"])}


def loss_lines(report):
    """보고서에서 사람이 볼 문제만 한 줄씩"""
    names = {"text": "글자", "equations": "수식", "tables": "표", "images": "그림", "objects": "도형"}
    lines = [f"{names[key]} {report[key]['source']}개 중 {report[key]['missing']}개가 빠졌어요"
             for key in names if report[key]["missing"] > 0]
    if report["text"]["special_missing"]:
        lines.append(f"한글 전용 특수문자 {report['text']['special_missing']}개가 빠졌어요")
    if report["equations"]["as_drawing"]:
        lines.append(f"수식 {report['equations']['as_drawing']}개는 글자가 아닌 그림으로 넣었어요")
    if report["objects"]["groups_missing"]:
        lines.append(f"묶은 그림 {report['objects']['groups']}개 중 {report['objects']['groups_missing']}개가 빠졌어요")
    if report["objects"]["unsure"]:
        kinds = ", ".join(f"{name} {count}개" for name, count in report["objects"]["unsure"].items())
        lines.append(f"{kinds}가 있어요. 제대로 나왔는지 직접 확인해 주세요")
    if report["unread_elements"]:
        lines.append(f"읽지 못한 도형 {sum(report['unread_elements'].values())}개가 빠졌어요")
    return lines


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
.page{position:relative;margin:12px auto;background:#fff;overflow:hidden;content-visibility:auto}
main,header,footer,aside,.b,.s,.x{position:absolute}
main,header,footer,aside,.c{display:flow-root}
main,header,footer,aside{z-index:1}.b,.x{z-index:2}
p{position:relative;z-index:1;margin:0;font-size:0;line-height:0}
.l{display:inline-block;width:100%;white-space:pre;vertical-align:top;font-size:0}
table{position:relative;border-collapse:collapse;table-layout:fixed;border-spacing:0}
td{padding:0;vertical-align:top}
.c{position:relative;height:0}
.x{white-space:pre}
.q{display:inline-block;position:relative;height:0;vertical-align:baseline;white-space:nowrap}
.e{position:absolute;left:0;top:-200px;display:flex;align-items:baseline;transform-origin:0 200px;transform:scale(.5)}
.e i{display:block;width:0;height:200px;flex:none}.e .katex{font-size:1em}
.e .katex .arraycolsep{width:.12em!important}
.w .k{visibility:hidden}
@media print{body{background:none}.page{margin:0;break-after:page;content-visibility:visible}}"""


# 본문의 LaTeX(.k)를 그린 다음, 글꼴이 달라 생기는 폭 차이를 원본 수식의 폭에 맞춘다. 큰 괄호부터 줄이고 모자라면 전체를 줄인다.
# 브라우저의 최소 글꼴 크기 설정이 첨자를 키우지 못하게 수식은 두 배로 그려 반으로 줄인다(.e)
# 수식이 수천 개면 한꺼번에 그리는 데 몇 초가 걸린다. 보이는 쪽과 그 앞뒤부터 그리고 나머지는 브라우저가 쉴 때 한 쪽씩 그린다.
# 아직 그리지 않은 쪽(.w)의 LaTeX는 감춘다. 인쇄할 때는 남은 쪽을 모두 그린다
FIT = """<script>
(function(){var left=[].filter.call(document.querySelectorAll(".page"),function(p){return p.querySelector(".k")});
left.forEach(function(p){p.classList.add("w")});
function draw(p){var i=left.indexOf(p);if(i<0)return;left.splice(i,1);
[].forEach.call(p.querySelectorAll(".k"),function(x){
x.innerHTML=katex.renderToString("\\\\displaystyle "+x.textContent,{output:"html",strict:"ignore",throwOnError:false,
macros:{"\\\\arraystretch":"0.85"}})});
var q=[].slice.call(p.querySelectorAll(".q")).map(function(x){
var e=x.firstChild,w=e.offsetWidth,t=2*x.dataset.w,d=[],s=0;
if(w&&t&&t/w<.97)[].forEach.call(e.querySelectorAll(".mopen,.mclose"),function(m){
if(!m.querySelector(".delimsizing.mult,.size3,.size4")&&!m.matches(".size3,.size4"))return;
var p=m.querySelector(".vlist-t")||m,v=p.offsetWidth||2*p.getBoundingClientRect().width,g=parseFloat(getComputedStyle(p).marginRight)||0;d.push([p,v,g]);s+=v+g});
var k=s?Math.max(.45,Math.min(1,(t-w+s)/s)):1;return{e:e,d:d,k:k,r:w&&t?t/(w-s*(1-k)):1}});
q.forEach(function(o){if(o.k<1)o.d.forEach(function(a){var c=a[0].style;if(!a[0].matches(".vlist-t"))c.display="inline-block";
c.transformOrigin="0 0";c.transform="scaleX("+o.k+")";c.marginRight=a[2]*o.k-a[1]*(1-o.k)+"px"});
if(Math.abs(o.r-1)>.01)o.e.style.transform="scale("+Math.max(.5,Math.min(1.6,o.r))/2+",.5)"});
p.classList.remove("w")}
function idle(f){window.requestIdleCallback?requestIdleCallback(f):setTimeout(f,30)}
function rest(){if(left.length){draw(left[0]);idle(rest)}}
function start(){if(window.IntersectionObserver){var o=new IntersectionObserver(function(a){a.forEach(function(e){
if(e.isIntersecting){o.unobserve(e.target);draw(e.target)}})},{rootMargin:"1200px 0px"});left.forEach(function(p){o.observe(p)})}
idle(rest)}
window.addEventListener("beforeprint",function(){left.slice().forEach(draw)});
var f=[];if(document.fonts)document.fonts.forEach(function(x){if(/KaTeX/.test(x.family))f.push(x.load())});
Promise.all(f).then(start,start)})()
</script>
"""


def convert(source, output, media=None):
    """-> 보고서(쪽 수와 빠진 것)"""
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
        sections, hwpx = read_source(source, work)
        rotations, equations = read_rotations(sections), read_equations(sections)
        layouts = [json.loads(tree.read_text(encoding="utf-8")) for tree in trees]
        drawings = [read_svg(svg) for svg in svgs]
        try:
            saved, object_warnings = read_objects(source, hwpx, layouts, media, work)
        except Exception as exc:                          # 본문 변환은 계속한다
            saved, object_warnings = {}, [f"그리기 개체를 따로 읽지 못했어요: {exc}"]
        made = {"math": [], "math_drawn": 0, "math_copies": 0, "lost_marks": 0, "dropped": Counter(), "objects": count_objects(sections, layouts)}
        for number, (svg, tree, own) in enumerate(zip(drawings, layouts, match_equations(equations, layouts, drawings)), 1):
            page = Page(number, svg, tree, fonts, rotations, own)
            pages.append(page.render())
            left_over += page.left_over
            made["math"] += page.math_used
            made["math_drawn"] += page.math_drawn
            made["math_copies"] += page.math_copies
            made["lost_marks"] += page.lost_marks
            made["dropped"] += page.dropped
        body, classes = share_styles("\n".join(pages))
        made["tables"], made["images"] = body.count("<table"), body.count("<img")
        text = html.unescape(re.sub(r"<[^>]*>|\x01\d+\x02", "", body))
        report = {"engine": "hwp_doc", "pages": len(pages), "loose_chars": left_over,
                  **check_loss(sections, equations, text, made)}
        report["saved_objects"] = saved
        report["warnings"] = loss_lines(report) + object_warnings
        body = re.sub(r"\x01(\d+)\x02", lambda m: equations[int(m[1])]["latex"], body)
        body = body.replace("</p><p", "</p>\n<p")
        # 열어 봤을 때 본문이 먼저 보이도록 글꼴과 KaTeX는 맨 끝에 둔다
        math = (f"<style>\n{katex_css()}\n</style>\n<script>\n{katex_js()}\n</script>\n"
                + FIT) if made["math"] else ""
        size = re.search(r'style="width:([\d.]+)px;height:([\d.]+)px"', pages[0])
        output.write_text(f'<!DOCTYPE html>\n<html lang="ko"><head><meta charset="utf-8">'
                          f'<meta name="viewport" content="width=device-width,initial-scale=1">\n'
                          f"<title>{html.escape(source.stem)}</title>\n<style>\n{STYLE}\n"
                          f"@page{{size:{size[1]}px {size[2]}px;margin:0}}\n</style>\n"
                          f"<style>\n{classes}\n</style></head>\n<body>\n" + body
                          + f"\n\n<!-- 아래는 글꼴과 수식을 그리는 프로그램이라 고칠 것이 없습니다 -->\n<style>\n{fonts.css()}\n</style>\n{math}</body></html>\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source")
    parser.add_argument("-o", "--output")
    parser.add_argument("--report", help="빠진 것을 견준 결과를 JSON으로 남길 파일")
    parser.add_argument("--media", help="그리기 개체를 .gtree와 .svg로 따로 저장할 폴더")
    args = parser.parse_args()
    output = Path(args.output) if args.output else Path(args.source).with_suffix(".html")
    report = convert(args.source, output, args.media)
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{output} ({report['pages']}쪽, {output.stat().st_size / 1e6:.1f}MB, 줄에 넣지 못한 글자 {report['loose_chars']}개)")
    print("\n".join(f"주의: {line}" for line in report["warnings"]) or "원본과 견줘 빠진 것 없음")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
