#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Convert HWP/HML drawing objects into .gtree JSON for web-image-editor-object."""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


XSL_NS = {"xsl": "http://www.w3.org/1999/XSL/Transform"}
SVG_SCALE = 0.035
UNICODE_SUBSCRIPT_MAP = str.maketrans({
    "0": "₀",
    "1": "₁",
    "2": "₂",
    "3": "₃",
    "4": "₄",
    "5": "₅",
    "6": "₆",
    "7": "₇",
    "8": "₈",
    "9": "₉",
    "+": "₊",
    "-": "₋",
    "=": "₌",
    "(": "₍",
    ")": "₎",
    "t": "ₜ", "i": "ᵢ", "j": "ⱼ", "n": "ₙ", "k": "ₖ", "m": "ₘ", "p": "ₚ", "s": "ₛ",
})


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def load_hml2html_module(script_path: Path):
    spec = importlib.util.spec_from_file_location("hml2html_mod", script_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def strip_namespaces(elem: ET.Element) -> ET.Element:
    for node in elem.iter():
        if "}" in node.tag:
            node.tag = node.tag.split("}", 1)[1]
        node.attrib = {
            (k.split("}", 1)[1] if "}" in k else k): v
            for k, v in node.attrib.items()
        }
    return elem


def extract_shape_from_xsl(xsl_root: ET.Element, tag_name: str, position: str):
    template = xsl_root.find(f".//xsl:template[@match='{tag_name}']", XSL_NS)
    if template is None:
        return None

    for if_node in template.findall("xsl:if", XSL_NS):
        if if_node.get("test", "") != f"@position='{position}'":
            continue
        for nested in if_node.findall("xsl:if", XSL_NS):
            for child in list(nested):
                if isinstance(child.tag, str) and local_name(child.tag) == tag_name:
                    return strip_namespaces(copy.deepcopy(child))
    return None


def build_expanded_container(xml_path: Path, xsl_path: Path) -> ET.Element:
    src_root = strip_namespaces(ET.parse(xml_path).getroot())
    xsl_root = ET.parse(xsl_path).getroot()

    src_container = src_root.find(".//CONTAINER")
    if src_container is None:
        raise SystemExit("CONTAINER not found in XML")

    container = ET.Element("CONTAINER", dict(src_container.attrib))
    for child in list(src_container):
        tag_name = local_name(child.tag)
        if tag_name == "SHAPEOBJECT":
            container.append(copy.deepcopy(child))
            continue

        expanded = extract_shape_from_xsl(xsl_root, tag_name, child.get("position", ""))
        if expanded is not None:
            container.append(expanded)

    return container


def parse_hml_containers(root: ET.Element) -> list[ET.Element]:
    root = strip_namespaces(root)
    containers: list[ET.Element] = []
    for container in root.findall(".//CONTAINER"):
        # Embedded HML already contains full shape definitions under the container.
        if any(child.find("DRAWINGOBJECT") is not None for child in list(container)):
            containers.append(container)
    return containers


def parse_hml_direct_shapes(root: ET.Element) -> list[ET.Element]:
    root = strip_namespaces(root)
    shapes: list[ET.Element] = []
    for node in root.findall(".//BODY/SECTION/P/TEXT/*"):
        tag = local_name(node.tag)
        if tag in {"PICTURE"} and node.find("SHAPECOMPONENT") is not None:
            shapes.append(node)
        elif tag in {"ARC", "CURVE", "POLYGON", "LINE", "CONNECTLINE", "ELLIPSE", "RECTANGLE"} and node.find("DRAWINGOBJECT") is not None:
            shapes.append(node)
    return shapes


def color_from_hwp_int(color_int: str | None) -> str:
    try:
        value = int(color_int or "0")
    except ValueError:
        return "#000000"
    value &= 0xFFFFFF
    r = value & 0xFF
    g = (value >> 8) & 0xFF
    b = (value >> 16) & 0xFF
    return f"#{r:02x}{g:02x}{b:02x}"


# 한글 PDF 에서 잰 화살촉 길이(=너비): 작게 5.76pt, 보통 11.52pt
ARROW_UNITS = {"Small": 576, "Medium": 1152, "Large": 1728}
ARROW_STYLES = {"Arrow", "Spear", "ConcaveArrow"}


def is_no_color(color_int: str | None) -> bool:
    """COLORREF 최상위 바이트가 FF 이면 '색 없음'이다."""
    try:
        return int(color_int or "0") >> 24 & 0xFF == 0xFF
    except ValueError:
        return False


def px(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value or default) * SVG_SCALE
    except ValueError:
        return default


def is_rotated(mat) -> bool:
    return abs(mat[1]) > 0.01 or abs(mat[3]) > 0.01


LATEX_SYMBOLS = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε",
    "zeta": "ζ", "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ",
    "tau": "τ", "upsilon": "υ", "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω", "triangle": "△", "partial": "∂", "nabla": "∇",
    "infty": "∞", "times": "×", "div": "÷", "cdot": "·", "pm": "±", "mp": "∓", "le": "≤",
    "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠", "approx": "≈", "equiv": "≡",
    "prime": "′", "to": "→", "rightarrow": "→", "leftarrow": "←",
    "Rightarrow": "⇒", "int": "∫", "sum": "∑", "prod": "∏", "sqrt": "√", "circ": "°",
    "cdots": "⋯", "ldots": "…", "therefore": "∴", "because": "∵", "in": "∈",
}
LATEX_ACCENTS = {
    "hat": "\u0302", "widehat": "\u0302", "tilde": "\u0303", "widetilde": "\u0303",
    "bar": "\u0304", "overline": "\u0304", "dot": "\u0307", "ddot": "\u0308", "vec": "\u20d7",
}
LATEX_IGNORED = {"left", "right", "displaystyle", "rm", "it", "bf", "limits"}
LATEX_WRAPPERS = {"mathrm", "text", "mathbf", "mathit", "operatorname", "boldsymbol", "textbf"}


def latex_runs(latex: str, level: str = "") -> list[list]:
    """그래프 라벨용 간단한 LaTeX → [글자, '' | 'sub' | 'sup', 기울임] 목록."""
    latex = re.sub(
        r"\\begin\{(\w*)matrix\}(.*?)\\end\{\1matrix\}",
        lambda m: "(" + re.sub(r"\s*\\\\\s*", r",\\ ", m.group(2).strip()).replace("&", r"\ ") + ")",
        latex, flags=re.S)
    tokens = re.findall(r"\\[A-Za-z]+|\\.|[{}_^]|\s+|[^\\{}_^\s]", latex)
    pos = 0

    def group() -> str:
        nonlocal pos
        while pos < len(tokens) and tokens[pos].isspace():
            pos += 1
        if pos >= len(tokens):
            return ""
        if tokens[pos] != "{":
            pos += 1
            return tokens[pos - 1]
        depth, start = 1, pos + 1
        pos += 1
        while pos < len(tokens) and depth:
            depth += (tokens[pos] == "{") - (tokens[pos] == "}")
            pos += 1
        return " ".join(tokens[start:pos - 1 if depth == 0 else pos])

    runs: list[list] = []

    def add(text: str, italic: bool = False):
        if runs and runs[-1][1] == level and runs[-1][2] == italic:
            runs[-1][0] += text
        else:
            runs.append([text, level, italic])

    while pos < len(tokens):
        token = tokens[pos]
        pos += 1
        if token in "_^":
            runs.extend(latex_runs(group(), level or ("sub" if token == "_" else "sup")))
        elif token in "{}" or token.isspace():
            continue
        elif token.startswith("\\"):
            name = token[1:]
            if name == "frac":
                top, bottom = latex_runs(group(), level), latex_runs(group(), level)
                wrap = lambda part: ([["(", level, False], *part, [")", level, False]]
                                     if len(runs_to_text(part)) > 1 else part)
                part = [*wrap(top), ["/", level, False], *wrap(bottom)]
                # 앞뒤에 곱해지는 것이 있으면 묶어서 1/2y 같은 오해를 막는다.
                rest = re.match(r"(?:\s|\{|\\left)*(?!\\right)(\\?\w|\()", "".join(tokens[pos:]))
                before = runs[-1][0][-1:] if runs else ""
                if before.isalnum() or before == ")" or rest:
                    part = [["(", level, False], *part, [")", level, False]]
                runs.extend(part)
            elif name in LATEX_ACCENTS:
                for text, sub, italic in latex_runs(group(), level):
                    runs.append([text[:1] + LATEX_ACCENTS[name] + text[1:], sub, italic])
            elif name in LATEX_WRAPPERS:
                runs.extend([text, sub, False] for text, sub, _ in latex_runs(group(), level))
            elif name in LATEX_SYMBOLS:
                add(LATEX_SYMBOLS[name], name.islower() and LATEX_SYMBOLS[name].isalpha())
            elif name in LATEX_IGNORED:
                continue
            elif name in {",", ";", ":", " ", "quad", "qquad", "!"}:
                add("" if name == "!" else " ")
            else:
                add(name)
        else:
            add("−" if token == "-" else token, token.isalpha() and token.isascii())
    return [run for run in runs if run[0]]


def runs_to_text(runs) -> str:
    """첨자를 가능한 한 유니코드로 바꾼 평문."""
    parts = []
    for text, level, _ in runs:
        if level == "sub":
            mapped = text.replace("−", "-").translate(UNICODE_SUBSCRIPT_MAP)
            parts.append(mapped if mapped != text or not text.strip() else f"_{text}")
        elif level == "sup":
            parts.append(f"^{text}")
        else:
            parts.append(text)
    return "".join(parts).strip()


class GTreeBuilder:
    def __init__(self, hml2html_mod):
        self.hml2html = hml2html_mod
        self.objects: list[dict] = []
        self.next_id = 1
        self.min_x = math.inf
        self.min_y = math.inf
        self.max_x = -math.inf
        self.max_y = -math.inf
        self.warnings: list[str] = []

    def uid(self) -> int:
        current = self.next_id
        self.next_id += 1
        return current

    def update_bounds(self, x1: float, y1: float, x2: float, y2: float):
        self.min_x = min(self.min_x, x1)
        self.min_y = min(self.min_y, y1)
        self.max_x = max(self.max_x, x2)
        self.max_y = max(self.max_y, y2)

    def get_sc(self, elem: ET.Element):
        if local_name(elem.tag) == "PICTURE":
            return elem.find("SHAPECOMPONENT")
        drawing = elem.find("DRAWINGOBJECT")
        if drawing is None:
            return None
        return drawing.find("SHAPECOMPONENT")

    def image_data_uri(self, elem: ET.Element) -> str | None:
        image = elem.find("IMAGE")
        if image is None:
            return None
        bin_item_id = image.get("BinItem")
        if not bin_item_id:
            return None
        root = getattr(self, "_root", None)
        if root is None:
            return None
        fmt = "png"
        bin_item = root.find(f".//BINITEM[@BinData='{bin_item_id}']")
        if bin_item is not None:
            fmt = (bin_item.get("Format") or "png").lower()
        bindata = root.find(f".//BINDATA[@Id='{bin_item_id}']")
        if bindata is None or not (bindata.text and bindata.text.strip()):
            return None
        mime = {
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "gif": "image/gif",
            "bmp": "image/bmp",
            "webp": "image/webp",
            "svg": "image/svg+xml",
        }.get(fmt, "application/octet-stream")
        payload = "".join(bindata.text.split())
        return f"data:{mime};base64,{payload}"

    def apply_shape_position(self, elem: ET.Element, mat):
        shape_obj = elem.find("SHAPEOBJECT")
        pos = shape_obj.find("POSITION") if shape_obj is not None else None
        if pos is None:
            return mat
        dx = float(pos.get("HorzOffset", "0"))
        dy = float(pos.get("VertOffset", "0"))
        if dx == 0 and dy == 0:
            return mat
        trans = (1.0, 0.0, dx, 0.0, 1.0, dy)
        if mat is None:
            return trans
        return self.mat_mul(trans, mat)

    def mat_mul(self, a, b):
        return (
            a[0] * b[0] + a[1] * b[3],
            a[0] * b[1] + a[1] * b[4],
            a[0] * b[2] + a[1] * b[5] + a[2],
            a[3] * b[0] + a[4] * b[3],
            a[3] * b[1] + a[4] * b[4],
            a[3] * b[2] + a[4] * b[5] + a[5],
        )

    def get_render_matrix(self, sc: ET.Element):
        ri = sc.find("RENDERINGINFO")
        if ri is None:
            return None
        identity = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
        trans = identity
        pairs = []
        pending_scale = None
        for child in list(ri):
            if child.tag not in ("TRANSMATRIX", "SCAMATRIX", "ROTMATRIX"):
                continue
            cur = (
                float(child.get("E1", "1")),
                float(child.get("E2", "0")),
                float(child.get("E3", "0")),
                float(child.get("E4", "0")),
                float(child.get("E5", "1")),
                float(child.get("E6", "0")),
            )
            if child.tag == "TRANSMATRIX":
                trans = cur
            elif child.tag == "SCAMATRIX":
                pending_scale = cur
            else:
                pairs.append((pending_scale or identity, cur))
                pending_scale = None
        if pending_scale is not None:
            pairs.append((pending_scale, identity))

        # HWP5/HWPML rendering composition is trans × rot × sca for
        # every stored (scale, rotation) pair.  XML element order alone must
        # not be used as the multiplication order.
        mat = trans
        for scale, rotation in pairs:
            mat = self.mat_mul(mat, rotation)
            mat = self.mat_mul(mat, scale)
        return mat

    def apply_mat(self, mat, x: float, y: float):
        if mat is None:
            return px(str(x)), px(str(y))
        tx = mat[0] * x + mat[1] * y + mat[2]
        ty = mat[3] * x + mat[4] * y + mat[5]
        return px(str(tx)), px(str(ty))

    def transformed_bbox(self, sc: ET.Element, mat):
        ow = float(sc.get("OriWidth", sc.get("CurWidth", "100")))
        oh = float(sc.get("OriHeight", sc.get("CurHeight", "100")))
        corners = [
            self.apply_mat(mat, 0.0, 0.0),
            self.apply_mat(mat, ow, 0.0),
            self.apply_mat(mat, 0.0, oh),
            self.apply_mat(mat, ow, oh),
        ]
        xs = [p[0] for p in corners]
        ys = [p[1] for p in corners]
        return min(xs), min(ys), max(xs), max(ys)

    def line_style(self, elem: ET.Element) -> tuple[str, float, str, str]:
        drawing = elem.find("DRAWINGOBJECT")
        shape = drawing.find("LINESHAPE") if drawing is not None else None
        if shape is None:
            return "#000000", 1.5, "none", "none"

        stroke = color_from_hwp_int(shape.get("Color"))
        style = shape.get("Style", "Solid")
        if shape.get("Alpha") == "255" or style == "None":
            stroke = "none"
        # 굵기 0(또는 생략)은 한글의 가장 가는 선 0.1mm 이다.
        width = max(1.0, px(shape.get("Width"), 0.0))

        if style in {"Dot", "Circle"}:
            dash = "dotted"
        elif "Dash" in style:
            dash = "dashed"
        else:
            dash = "none"

        # Head 는 시작점, Tail 은 끝점의 화살촉이다.
        head = shape.get("HeadStyle", "Normal") in ARROW_STYLES
        tail = shape.get("TailStyle", "Normal") in ARROW_STYLES
        arrow = "both" if head and tail else "end" if tail else "start" if head else "none"
        return stroke, width, dash, arrow

    def line_extras(self, elem: ET.Element) -> dict:
        """선의 투명도와 화살촉 크기 [시작, 끝]. 화살촉은 선 굵기와 무관하다."""
        shape = elem.find(".//LINESHAPE")
        if shape is None:
            return {}
        extras = {}
        alpha = int(shape.get("Alpha", "0") or 0)
        if 0 < alpha < 255:
            extras["strokeOpacity"] = round(1 - alpha / 255, 3)
        extras["arrowSize"] = [
            next((round(units * SVG_SCALE, 1) for name, units in ARROW_UNITS.items()
                  if shape.get(key, "SmallSmall").startswith(name)), 20.2)
            for key in ("HeadSize", "TailSize")
        ]
        if "Spear" in (shape.get("HeadStyle"), shape.get("TailStyle")):
            extras["arrowOpen"] = True
        if shape.get("Style") == "Circle":
            extras["cap"] = "round"
        return extras

    def fill_style(self, elem: ET.Element) -> tuple[str, bool, int]:
        drawing = elem.find("DRAWINGOBJECT")
        brush = drawing.find("WINDOWBRUSH") if drawing is not None else None
        if brush is None and drawing is not None:
            brush = drawing.find("./FILLBRUSH/WINDOWBRUSH")
        if brush is None:
            return "#ffffff", True, 100

        if is_no_color(brush.get("FaceColor")):
            return "#ffffff", True, 100
        alpha = int(brush.get("Alpha", "0") or "0")
        if alpha >= 255:
            return color_from_hwp_int(brush.get("FaceColor")), True, 100
        fill_opacity = max(0, min(100, round((255 - alpha) * 100 / 255)))
        return color_from_hwp_int(brush.get("FaceColor")), False, fill_opacity

    def control_point_to_local(self, sc: ET.Element, cp: ET.Element):
        ow = float(sc.get("OriWidth", sc.get("CurWidth", "100")))
        oh = float(sc.get("OriHeight", sc.get("CurHeight", "100")))
        raw_x = float(cp.get("X", "0"))
        raw_y = float(cp.get("Y", "0"))
        if 0.0 <= raw_x <= 100.0 and 0.0 <= raw_y <= 100.0:
            return ow * raw_x / 100.0, oh * raw_y / 100.0
        return raw_x, raw_y

    def text_style(self, elem: ET.Element, box_h: float) -> tuple[float, str, bool]:
        char_shape_id = None
        for text_node in elem.iter("TEXT"):
            char_shape_id = text_node.get("CharShape")
            if char_shape_id:
                break
        fs = round(1000 * SVG_SCALE)
        tc = "#1a1a18"
        bold = False
        if char_shape_id:
            root = getattr(self, "_root", None)
            if root is not None:
                cs = root.find(f".//CHARSHAPE[@Id='{char_shape_id}']")
                if cs is not None:
                    fs = max(8, round(float(cs.get("Height", "1000")) * SVG_SCALE))
                    tc = color_from_hwp_int(cs.get("TextColor", "0"))
                    bold = cs.find("BOLD") is not None
        return fs, tc, bold

    def normalize_label_text(self, text: str) -> str:
        text = text.replace("`", " ")
        text = " ".join(text.split())
        text = text.replace(" _", "_").replace("_ ", "_")
        text = text.replace("{ ", "{").replace(" }", "}")
        text = text.replace(" ,", ",")
        text = text.replace("( ", "(").replace(" )", ")")
        text = text.strip()
        text = text.replace("x0", "x_{0}").replace("x1", "x_{1}")
        text = text.replace("y0", "y_{0}").replace("y1", "y_{1}")
        text = re.sub(r"_\{([^{}]+)\}", lambda m: m.group(1).translate(UNICODE_SUBSCRIPT_MAP), text)
        return text

    def label_objects(self, elem: ET.Element, xpos: float, ypos: float, cw: float, ch: float):
        """글상자의 문단마다 text 객체를 만든다.

        text 는 편집기용 평문, runs 는 첨자·기울임을 살린 SVG 출력용이다.
        """
        root = getattr(self, "_root", None)
        lines = []
        for para in elem.iter("P"):
            runs = []
            for text_node in para.findall("TEXT"):
                shape = root.find(f".//CHARSHAPE[@Id='{text_node.get('CharShape', '')}']") if root is not None else None
                level = ("" if shape is None else "sub" if shape.find("SUBSCRIPT") is not None
                         else "sup" if shape.find("SUPERSCRIPT") is not None else "")
                for node in text_node:
                    if node.tag == "CHAR":
                        value = "".join(node.itertext())
                        if value:
                            runs.append([value, level, False])
                    elif node.tag == "SCRIPT" or node.tag == "EQUATION":
                        script = node if node.tag == "SCRIPT" else node.find("SCRIPT")
                        if script is not None and script.text:
                            runs.extend(latex_runs(self.hml2html.hwp_script_to_latex(script.text)))
            if any(run[0].strip() for run in runs):
                lines.append((para, runs))
        if not lines:
            return
        fs, tc, bold = self.text_style(elem, ch)
        line_height = fs * 1.6
        top = ypos + ch / 2 - line_height * (len(lines) - 1) / 2
        margin = 283 * SVG_SCALE
        for index, (para, runs) in enumerate(lines):
            align = "left"
            if root is not None:
                shape = root.find(f".//PARASHAPE[@Id='{para.get('ParaShape', '')}']")
                align = {"Center": "middle", "Right": "right"}.get(
                    shape.get("Align", "") if shape is not None else "", "left")
            width = sum(
                sum(1.0 if ord(c) > 0x2E80 else 0.52 for c in text) * (0.7 if level else 1.0)
                for text, level, _ in runs
            ) * fs
            # 글이 상자보다 넓으면 한글도 줄을 바꾸거나 넘치므로 왼쪽을 기준으로 둔다.
            x = {"left": xpos + margin, "middle": xpos + cw / 2, "right": xpos + cw - margin}[align]
            left = {"left": x, "middle": x - width / 2, "right": x - width}[align]
            y = top + line_height * index
            self.objects.append({
                "id": self.uid(),
                "type": "text",
                "x": round(x),
                "y": round(y),
                "text": runs_to_text(runs),
                "runs": runs,
                "fs": fs,
                "tc": tc,
                "bold": bold,
                "italic": False,
                "align": align,
                "opacity": 1,
            })
            self.update_bounds(left, y - fs * 0.6, left + width, y + fs * 0.6)

    def add_rect(self, elem: ET.Element, bbox: tuple[float, float, float, float], sc=None, mat=None):
        xpos, ypos, x2, y2 = bbox
        cw, ch = x2 - xpos, y2 - ypos
        stroke, sw, _, _ = self.line_style(elem)
        fill, fill_none, fill_opacity = self.fill_style(elem)
        if mat is not None and sc is not None and is_rotated(mat):
            width, height = float(sc.get("OriWidth", "0")), float(sc.get("OriHeight", "0"))
            corners = [self.apply_mat(mat, x, y)
                       for x, y in ((0, 0), (width, 0), (width, height), (0, height))]
            self.objects.append({
                "id": self.uid(), "type": "polygon",
                "points": [[round(x), round(y)] for x, y in corners],
                "stroke": stroke, "sw": round(sw, 2), "dash": self.line_style(elem)[2],
                "fill": fill, "fillNone": fill_none, "fillOpacity": fill_opacity, "opacity": 1,
            })
            self.update_bounds(xpos, ypos, x2, y2)
            self.label_objects(elem, xpos, ypos, cw, ch)
            return
        obj = {
            "id": self.uid(),
            "type": "rect",
            "x": round(xpos),
            "y": round(ypos),
            "w": max(1, round(cw)),
            "h": max(1, round(ch)),
            "rx": round(min(cw, ch) * min(float(elem.get("Ratio", "0") or 0), 50) / 100, 1),
            "dash": self.line_style(elem)[2],
            "stroke": stroke,
            "sw": round(sw, 2),
            "fill": fill,
            "fillNone": fill_none,
            "fillOpacity": fill_opacity,
            "opacity": 1,
        }
        self.objects.append(obj)
        self.update_bounds(xpos, ypos, x2, y2)
        self.label_objects(elem, xpos, ypos, cw, ch)

    def add_ellipse(self, elem: ET.Element, sc: ET.Element, mat):
        stroke, sw, dash, _ = self.line_style(elem)
        fill, fill_none, fill_opacity = self.fill_style(elem)
        half_w = float(sc.get("OriWidth", "0")) / 2.0
        half_h = float(sc.get("OriHeight", "0")) / 2.0
        center = (float(elem.get("CenterX", half_w)), float(elem.get("CenterY", half_h)))
        # Axis1/Axis2 는 반지름이 아니라 두 축이 타원과 만나는 점의 좌표다.
        axes = [(float(elem.get(f"Axis{i}X", "0")), float(elem.get(f"Axis{i}Y", "0"))) for i in (1, 2)]
        if any(math.dist(center, axis) < 1 for axis in axes) or axes[0] == axes[1]:
            axes = [(center[0] + half_w, center[1]), (center[0], center[1] + half_h)]
        if elem.get("HasArcProperty") == "true":
            self.warnings.append("ELLIPSE arc property ignored")
        cx, cy = self.apply_mat(mat, *center)
        (ux, uy), (vx, vy) = [
            (x - cx, y - cy) for x, y in (self.apply_mat(mat, *axis) for axis in axes)
        ]
        rx, ry = max(2.0, math.hypot(ux, uy)), max(2.0, math.hypot(vx, vy))
        angle = math.degrees(math.atan2(uy, ux)) % 180
        if min(abs(angle - a) for a in (0, 180)) < 0.5:
            angle = 0.0
        elif abs(angle - 90) < 0.5:
            rx, ry, angle = ry, rx, 0.0

        circle = abs(rx - ry) <= 1
        obj = {"id": self.uid(), "type": "circle" if circle else "ellipse",
               "cx": round(cx), "cy": round(cy)}
        if circle:
            obj["r"] = round(rx)
        else:
            obj.update(rx=round(rx), ry=round(ry))
            if angle:
                obj["rotation"] = round(angle, 2)
        obj.update({
            "stroke": stroke, "sw": round(sw, 2), "dash": dash, "fill": fill,
            "fillNone": fill_none, "fillOpacity": fill_opacity, "opacity": 1,
        })
        self.objects.append(obj)
        t = math.radians(0 if circle else angle)
        ex = math.hypot(rx * math.cos(t), ry * math.sin(t))
        ey = math.hypot(rx * math.sin(t), ry * math.cos(t))
        self.update_bounds(cx - ex, cy - ey, cx + ex, cy + ey)

    def add_line_object(self, x1: float, y1: float, x2: float, y2: float, stroke: str, sw: float, dash: str, arrow: str, extras=None):
        if math.hypot(x2 - x1, y2 - y1) < 1:
            return
        obj = {
            "id": self.uid(),
            "type": "line",
            "x1": round(x1),
            "y1": round(y1),
            "x2": round(x2),
            "y2": round(y2),
            "stroke": stroke,
            "sw": round(sw, 2),
            "dash": dash,
            "arrow": arrow,
            "opacity": 1,
            **(extras or {}),
        }
        self.objects.append(obj)
        self.update_bounds(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    def add_line(self, elem: ET.Element, mat):
        stroke, sw, dash, arrow = self.line_style(elem)
        x1, y1 = self.apply_mat(mat, float(elem.get("StartX", "0")), float(elem.get("StartY", "0")))
        x2, y2 = self.apply_mat(mat, float(elem.get("EndX", "0")), float(elem.get("EndY", "0")))
        if elem.get("IsReverseHV", "false") == "true":
            x1, y1, x2, y2 = x2, y2, x1, y1
        self.add_line_object(x1, y1, x2, y2, stroke, sw, dash, arrow, self.line_extras(elem))

    def add_connectline(self, elem: ET.Element, sc: ET.Element, mat):
        stroke, sw, dash, arrow = self.line_style(elem)
        points = [self.apply_mat(mat, *self.control_point_to_local(sc, point))
                  for point in elem.findall("CONTROLPOINT")]
        if len(points) < 2:
            self.warnings.append("CONNECTLINE skipped: control points not found")
            return
        if elem.get("IsReverseHV", "false") == "true":
            # 늘 끝점→시작점 방향이 된다. 조절점이 이미 뒤집혀 있으면 그대로 둔다.
            start = self.apply_mat(mat, float(elem.get("StartX", "0")), float(elem.get("StartY", "0")))
            end = self.apply_mat(mat, float(elem.get("EndX", "0")), float(elem.get("EndY", "0")))
            if ((points[-1][0] - points[0][0]) * (end[0] - start[0])
                    + (points[-1][1] - points[0][1]) * (end[1] - start[1])) > 0:
                points.reverse()
        if len(points) == 2:
            self.add_line_object(*points[0], *points[1], stroke, sw, dash, arrow, self.line_extras(elem))
            return
        # 꺾인 연결선(3~5)과 곡선 연결선(6~8)
        curved = elem.get("Type", "0") in {"6", "7", "8"} and len(points) == 4
        obj = {
            "id": self.uid(), "type": "bezier" if curved else "polyline",
            "points": [[round(x), round(y)] for x, y in points],
            "stroke": stroke, "sw": round(sw, 2), "dash": dash, "arrow": arrow, "opacity": 1,
            **self.line_extras(elem),
        }
        if curved:
            obj["points"] = [obj["points"][0], obj["points"][-1]]
            obj["controls"] = [[round(x), round(y)] for x, y in points]
        self.objects.append(obj)
        xs, ys = zip(*points)
        self.update_bounds(min(xs), min(ys), max(xs), max(ys))

    def add_polygon(self, elem: ET.Element, mat):
        stroke, sw, dash, arrow = self.line_style(elem)
        fill, fill_none, fill_opacity = self.fill_style(elem)
        points = [self.apply_mat(mat, float(p.get("X", "0")), float(p.get("Y", "0"))) for p in elem.findall("POINT")]
        if len(points) < 2:
            return
        closed = len(points) >= 3 and not fill_none
        obj = {
            "id": self.uid(),
            "type": "polygon" if closed else "polyline",
            "points": [[round(x), round(y)] for x, y in points],
            "stroke": stroke,
            "sw": round(sw, 2),
            "dash": dash,
            "opacity": 1,
        }
        obj.update(self.line_extras(elem))
        if not closed:
            obj["arrow"] = arrow
        if closed:
            obj["fill"] = fill
            obj["fillNone"] = fill_none
            obj["fillOpacity"] = fill_opacity
        self.objects.append(obj)
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        self.update_bounds(min(xs), min(ys), max(xs), max(ys))

    def add_curve(self, elem: ET.Element, mat):
        stroke, sw, dash, arrow = self.line_style(elem)
        segments = elem.findall("SEGMENT")
        if not segments:
            return
        points, kinds = [], ["Curve"]
        first = segments[0]
        points.append(self.apply_mat(mat, float(first.get("X1", "0")), float(first.get("Y1", "0"))))
        for seg in segments:
            points.append(self.apply_mat(mat, float(seg.get("X2", "0")), float(seg.get("Y2", "0"))))
            kinds.append("Line" if seg.get("Type") == "Line" else "Curve")
        deduped, lines = [], []
        for pt, kind in zip(points, kinds):
            if not deduped or abs(deduped[-1][0] - pt[0]) > 0.1 or abs(deduped[-1][1] - pt[1]) > 0.1:
                if deduped and kind == "Line":
                    lines.append(len(deduped) - 1)      # 이 번째 구간은 직선이다
                deduped.append(pt)
        if len(deduped) < 2:
            return
        obj = {
            "id": self.uid(),
            "type": "bezier",
            "points": [[round(x), round(y)] for x, y in deduped],
            "stroke": stroke,
            "sw": round(sw, 2),
            "dash": dash,
            "arrow": arrow,
            "opacity": 1,
            **({"straight": lines} if lines else {}),
            **self.line_extras(elem),
        }
        self.objects.append(obj)
        xs = [p[0] for p in deduped]
        ys = [p[1] for p in deduped]
        self.update_bounds(min(xs), min(ys), max(xs), max(ys))

    def add_arc(self, elem: ET.Element, mat):
        stroke, sw, dash, arrow = self.line_style(elem)
        center_x = float(elem.get("CenterX", "0"))
        center_y = float(elem.get("CenterY", "0"))
        # HML ARC axis values are absolute points in the shape's local
        # coordinate system, not vectors relative to CenterX/CenterY.
        start_local = (
            float(elem.get("Axis1X", "0")),
            float(elem.get("Axis1Y", "0")),
        )
        end_local = (
            float(elem.get("Axis2X", "0")),
            float(elem.get("Axis2Y", "0")),
        )
        cx, cy = self.apply_mat(mat, center_x, center_y)
        sx, sy = self.apply_mat(mat, *start_local)
        ex, ey = self.apply_mat(mat, *end_local)
        rx = max(1.0, abs(sx - cx), abs(ex - cx))
        ry = max(1.0, abs(sy - cy), abs(ey - cy))
        start_angle = math.degrees(math.atan2((sy - cy) / ry, (sx - cx) / rx))
        end_angle = math.degrees(math.atan2((ey - cy) / ry, (ex - cx) / rx))
        # 한글의 호는 언제나 짧은 쪽이다. 각도는 시계방향 기준으로 정리한다.
        if (end_angle - start_angle) % 360 > 180:
            start_angle, end_angle = end_angle, start_angle
        # 회전·기울임이 있어도 정확하도록 베지에 제어점을 함께 저장한다.
        k = 4 / 3 * (math.sqrt(2) - 1)
        curve = [
            (sx, sy),
            (sx + k * (ex - cx), sy + k * (ey - cy)),
            (ex + k * (sx - cx), ey + k * (sy - cy)),
            (ex, ey),
        ]
        fill, fill_none, fill_opacity = self.fill_style(elem)
        obj = {
            "id": self.uid(),
            "type": "arc",
            "cx": round(cx),
            "cy": round(cy),
            "rx": round(rx),
            "ry": round(ry),
            "startAngle": round(start_angle, 2),
            "endAngle": round(end_angle, 2),
            "curve": [[round(x, 2), round(y, 2)] for x, y in curve],
            "center": [round(cx, 2), round(cy, 2)],
            "arcType": elem.get("Type", "Normal"),
            "arrow": arrow,
            "fill": fill,
            "fillNone": fill_none,
            "fillOpacity": fill_opacity,
            "stroke": stroke,
            "sw": round(sw, 2),
            "dash": dash,
            "opacity": 1,
            **self.line_extras(elem),
        }
        self.objects.append(obj)
        points = [
            tuple(
                (1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * d
                for a, b, c, d in zip(*curve)
            )
            for t in (n / 16 for n in range(17))
        ]
        if obj["arcType"] in {"Pie", "Chord"}:
            points.append((cx, cy))
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        self.update_bounds(min(xs), min(ys), max(xs), max(ys))

    def add_picture(self, elem: ET.Element, bbox: tuple[float, float, float, float]):
        href = self.image_data_uri(elem)
        if not href:
            self.warnings.append("PICTURE skipped: embedded image data not found")
            return
        xpos, ypos, x2, y2 = bbox
        obj = {
            "id": self.uid(),
            "type": "image",
            "x": round(xpos),
            "y": round(ypos),
            "w": max(1, round(x2 - xpos)),
            "h": max(1, round(y2 - ypos)),
            "href": href,
            "opacity": 1,
        }
        self.objects.append(obj)
        self.update_bounds(xpos, ypos, x2, y2)

    def consume_container(self, container: ET.Element):
        for child in list(container):
            self.consume_shape(child)

    def consume_shape(self, child: ET.Element):
        tag = local_name(child.tag)
        if tag in {"SHAPEOBJECT", "SHAPECOMPONENT"}:
            return
        if tag == "CONTAINER":
            # 안쪽 도형의 행렬에는 바깥 묶음의 변환까지 모두 들어 있다.
            self.consume_container(child)
            return

        sc = self.get_sc(child)
        if sc is None:
            self.warnings.append(f"Unsupported shape type skipped: {tag}")
            return

        mat = self.apply_shape_position(child, self.get_render_matrix(sc))
        bbox = self.transformed_bbox(sc, mat)

        if tag == "RECTANGLE":
            self.add_rect(child, bbox, sc, mat)
        elif tag == "ELLIPSE":
            self.add_ellipse(child, sc, mat)
        elif tag == "LINE":
            self.add_line(child, mat)
        elif tag == "CONNECTLINE":
            self.add_connectline(child, sc, mat)
        elif tag == "POLYGON":
            self.add_polygon(child, mat)
        elif tag == "CURVE":
            self.add_curve(child, mat)
        elif tag == "ARC":
            self.add_arc(child, mat)
        elif tag == "PICTURE":
            self.add_picture(child, bbox)
        else:
            self.warnings.append(f"Unsupported shape type skipped: {tag}")

    def build(self, min_width: int = 400, min_height: int = 300) -> dict:
        if not self.objects:
            raise SystemExit("No supported drawing objects found.")

        pad = 20
        shift_x = pad - self.min_x
        shift_y = pad - self.min_y

        for obj in self.objects:
            if obj["type"] in {"rect", "image", "text"}:
                obj["x"] = round(obj["x"] + shift_x)
                obj["y"] = round(obj["y"] + shift_y)
            elif obj["type"] in {"circle", "ellipse", "arc"}:
                obj["cx"] = round(obj["cx"] + shift_x)
                obj["cy"] = round(obj["cy"] + shift_y)
                if obj["type"] == "arc":
                    obj["curve"] = [[round(x + shift_x, 2), round(y + shift_y, 2)] for x, y in obj["curve"]]
                    obj["center"] = [round(obj["center"][0] + shift_x, 2), round(obj["center"][1] + shift_y, 2)]
            elif obj["type"] in {"polygon", "polyline", "bezier"}:
                for key in {"points", "controls"} & obj.keys():
                    obj[key] = [[round(x + shift_x), round(y + shift_y)] for x, y in obj[key]]
            else:
                obj["x1"] = round(obj["x1"] + shift_x)
                obj["y1"] = round(obj["y1"] + shift_y)
                obj["x2"] = round(obj["x2"] + shift_x)
                obj["y2"] = round(obj["y2"] + shift_y)

        cv_w = max(min_width, round(self.max_x - self.min_x + pad * 2))
        cv_h = max(min_height, round(self.max_y - self.min_y + pad * 2))
        return {
            "version": 1,
            "appName": "KS 이미지 에디터",
            "cvW": cv_w,
            "cvH": cv_h,
            "objects": self.objects,
            "meta": {
                "source": "hml_to_gtree.py",
                "warnings": self.warnings,
            },
        }


def collect_drawables(input_path: Path) -> tuple[list[ET.Element], list[ET.Element]]:
    suffix = input_path.suffix.lower()
    if suffix == ".xml":
        xsl_path = input_path.with_suffix(".xsl")
        if xsl_path.exists():
            return [build_expanded_container(input_path, xsl_path)], []
    root = ET.parse(input_path).getroot()
    return parse_hml_containers(root), parse_hml_direct_shapes(root)


def main():
    if len(sys.argv) < 3:
        raise SystemExit("usage: python hml_to_gtree.py input.hml output.gtree")

    input_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    script_path = input_path.with_name("hml2html.py")
    if not script_path.exists():
        script_path = Path(__file__).with_name("hml2html.py")

    containers, direct_shapes = collect_drawables(input_path)
    if not containers and not direct_shapes:
        raise SystemExit("No supported drawing objects found in HML/XML.")

    hml2html_mod = load_hml2html_module(script_path)
    builder = GTreeBuilder(hml2html_mod)
    builder._root = strip_namespaces(ET.parse(input_path).getroot())
    for container in containers:
        builder.consume_container(container)
    for shape in direct_shapes:
        builder.consume_shape(shape)

    output_path.write_text(
        json.dumps(builder.build(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(output_path)
    for warning in builder.warnings:
        print(f"warning: {warning}")


if __name__ == "__main__":
    main()
