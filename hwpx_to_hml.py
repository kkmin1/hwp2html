#!/usr/bin/env python3
"""HWPX(ZIP+XML) → HML 트리 어댑터.

hml2html.py 가 읽는 HML 요소·속성만 만들어 기존 본문·수식·표·그림 변환
코드를 그대로 재사용하게 한다. 완전한 HML 파일을 만드는 도구가 아니다.
HWP 는 rhwp 의 ``export-hwpx`` 로 먼저 HWPX 로 바꾼 뒤 이 모듈에 넣는다.
"""

from __future__ import annotations

import base64
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

SHAPES = {
    "rect": "RECTANGLE", "line": "LINE", "connectLine": "CONNECTLINE",
    "ellipse": "ELLIPSE", "arc": "ARC", "polygon": "POLYGON", "curve": "CURVE",
}
# 선 종류 이름은 HWPX 와 HML 이 서로 반대다: 같은 선이 HWPX 에서는 DASH,
# 한컴 HML 에서는 Dot 으로 저장된다(한컴 HML 과 대조해 확인).
LINE_STYLES = {"DASH": "Dot", "DOT": "Dash"}
MAX_UNPACKED_BYTES = 500 * 1024 * 1024
CONNECTOR_TYPES = [
    f"{shape}_{arrow}" for shape in ("STRAIGHT", "STROKE", "ARC") for arrow in ("NOARROW", "ONEWAY", "BOTH")
]
NONE_COLOR = "4294967295"


def local(elem) -> str:
    return elem.tag.rsplit("}", 1)[-1]


def kid(elem, name):
    if elem is None:
        return None
    return next((c for c in elem if local(c) == name), None)


def kids(elem, name):
    return [c for c in elem if local(c) == name]


def camel(value: str | None, default: str = "") -> str:
    return "".join(w.capitalize() for w in (value or default).split("_"))


def color(value: str | None) -> str:
    """#RRGGBB / #AARRGGBB / none → HWP COLORREF(0xAABBGGRR) 정수 문자열."""
    if not value:
        return "0"
    if value.lower() == "none":
        return NONE_COLOR
    digits = value.lstrip("#").rjust(6, "0")
    try:
        number = int(digits, 16)
    except ValueError:
        return "0"
    r, g, b = number >> 16 & 0xFF, number >> 8 & 0xFF, number & 0xFF
    return str((number >> 24 & 0xFF) << 24 | b << 16 | g << 8 | r)


def signed(value: str | None) -> str:
    """부호 없는 32비트로 저장된 음수 오프셋을 되돌린다."""
    try:
        number = int(value or 0)
    except ValueError:
        return "0"
    return str(number - (1 << 32) if number >= 1 << 31 else number)


def boolean(value: str | None) -> str:
    return "true" if (value or "").lower() in {"1", "true"} else "false"


class HwpxToHml:
    def __init__(self, path):
        self.archive = zipfile.ZipFile(path)
        if sum(info.file_size for info in self.archive.infolist()) > MAX_UNPACKED_BYTES:
            raise ValueError("HWPX 압축을 푼 크기가 너무 큽니다.")
        self.names = set(self.archive.namelist())
        self.warnings: dict[str, int] = {}
        self.items: dict[str, str] = {}
        self.bin_ids: dict[str, str] = {}
        self.root = ET.Element("HWPML")

    def warn(self, message: str):
        self.warnings[message] = self.warnings.get(message, 0) + 1

    def xml(self, name: str):
        return ET.fromstring(self.archive.read(name))

    def convert(self) -> ET.ElementTree:
        try:
            head = ET.SubElement(self.root, "HEAD")
            sections = self.manifest(head)
            header = next((n for n in self.names if n.lower().endswith("contents/header.xml")), None)
            mapping = ET.SubElement(head, "MAPPINGTABLE")
            if header:
                self.styles(self.xml(header), mapping)
            body = ET.SubElement(self.root, "BODY")
            for index, name in enumerate(sections):
                section = ET.SubElement(body, "SECTION", Id=str(index))
                for p in kids(self.xml(name), "p"):
                    self.paragraph(p, section)
            self.images(mapping)
            return ET.ElementTree(self.root)
        finally:
            self.archive.close()

    # ── 문서 목록·스타일 ──────────────────────────

    def manifest(self, head) -> list[str]:
        spine: list[str] = []
        hpf = next((n for n in self.names if n.lower().endswith("content.hpf")), None)
        if hpf:
            package = self.xml(hpf)
            for e in package.iter():
                tag = local(e)
                if tag == "item" and e.get("id"):
                    href = e.get("href", "")
                    self.items[e.get("id")] = (
                        href if href in self.names else f"Contents/{href}")
                elif tag == "itemref":
                    spine.append(e.get("idref", ""))
                elif tag == "title" and (e.text or "").strip():
                    ET.SubElement(ET.SubElement(head, "DOCSUMMARY"), "TITLE").text = e.text
        pattern = re.compile(r"section(\d+)\.xml$", re.I)
        ordered = [self.items[i] for i in spine
                   if pattern.search(self.items.get(i, "")) and self.items[i] in self.names]
        rest = sorted((n for n in self.names if pattern.search(n) and n not in ordered),
                      key=lambda n: int(pattern.search(n).group(1)))
        sections = ordered + rest
        if not sections:
            raise ValueError("HWPX 본문(section*.xml)이 없습니다. 암호화된 문서일 수 있습니다.")
        return sections

    def styles(self, header, out):
        faces = ET.SubElement(out, "FACENAMELIST")
        for e in header.iter():
            tag = local(e)
            if tag == "fontface":
                face = ET.SubElement(faces, "FONTFACE", Lang=camel(e.get("lang")))
                for font in kids(e, "font"):
                    ET.SubElement(face, "FONT", Id=font.get("id", ""), Name=font.get("face", ""))
            elif tag == "borderFill":
                self.border_fill(e, out)
            elif tag == "charPr":
                shape = ET.SubElement(out, "CHARSHAPE", Id=e.get("id", ""),
                                      Height=e.get("height", "1000"),
                                      TextColor=color(e.get("textColor")))
                for child in e:
                    name = local(child)
                    if name == "fontRef":
                        ET.SubElement(shape, "FONTID",
                                      {k.capitalize(): v for k, v in child.attrib.items()})
                    elif name in {"bold", "italic", "supscript", "subscript"}:
                        ET.SubElement(shape, {"supscript": "SUPERSCRIPT"}.get(name, name.upper()))
            elif tag == "paraPr":
                align = kid(e, "align")
                ET.SubElement(out, "PARASHAPE", Id=e.get("id", ""),
                              Align=camel(align.get("horizontal") if align is not None else None,
                                          "JUSTIFY"))
            elif tag == "style":
                ET.SubElement(out, "STYLE", Id=e.get("id", ""), Name=e.get("name", ""),
                              ParaShape=e.get("paraPrIDRef", "0"), CharShape=e.get("charPrIDRef", "0"))

    def border_fill(self, e, out):
        fill = ET.SubElement(out, "BORDERFILL", Id=e.get("id", ""))
        for side in ("left", "right", "top", "bottom"):
            border = kid(e, side + "Border")
            if border is not None:
                kind = border.get("type", "NONE")
                ET.SubElement(fill, side.upper() + "BORDER",
                              Type=LINE_STYLES.get(kind, camel(kind)),
                              Width=border.get("width", "0").replace(" ", ""),
                              Color=color(border.get("color")))
        self.fill_brush(e, fill)

    def fill_brush(self, e, out):
        brush = kid(e, "fillBrush")
        if brush is None:
            return
        target = ET.SubElement(out, "FILLBRUSH")
        for child in brush:
            if local(child) == "winBrush":
                ET.SubElement(target, "WINDOWBRUSH", FaceColor=color(child.get("faceColor")),
                              Alpha=str(round(float(child.get("alpha", "0") or 0))))
            elif local(child) == "gradation":
                gradation = ET.SubElement(target, "GRADATION", Type=camel(child.get("type")),
                                          Angle=child.get("angle", "0"))
                for c in kids(child, "color"):
                    ET.SubElement(gradation, "COLOR", Value=color(c.get("value")))
            else:
                self.warn(f"채우기 {local(child)}")

    # ── 본문 ──────────────────────────────────────

    def paragraph(self, p, out):
        target = ET.SubElement(out, "P", ParaShape=p.get("paraPrIDRef", "0"),
                               Style=p.get("styleIDRef", "0"))
        for run in kids(p, "run"):
            text = ET.SubElement(target, "TEXT", CharShape=run.get("charPrIDRef", "0"))
            for child in run:
                self.inline(child, text)

    def inline(self, e, out):
        tag = local(e)
        if tag == "t":
            self.chars(e, out)
        elif tag == "equation":
            self.equation(e, out)
        elif tag == "tbl":
            self.table(e, out)
        elif tag == "pic":
            self.picture(e, out)
        elif tag in SHAPES or tag == "container":
            self.shape(e, out, top=True)
        elif tag == "ctrl":
            for child in e:
                if local(child) in {"footNote", "endNote"}:
                    self.paralist(kid(child, "subList"),
                                  ET.SubElement(out, local(child).upper()))
        elif tag == "switch":
            for child in kid(e, "default") if kid(e, "default") is not None else ():
                self.inline(child, out)
        elif tag == "compose":
            ET.SubElement(out, "CHAR").text = e.get("composeText", "")
        elif tag == "dutmal":
            main = kid(e, "mainText")
            ET.SubElement(out, "CHAR").text = main.text if main is not None else ""
        elif tag != "secPr":
            self.warn(f"개체 {tag}")

    def chars(self, e, out):
        target = ET.SubElement(out, "CHAR")
        target.text = e.text
        names = {"tab": "TAB", "lineBreak": "LINEBREAK", "nbSpace": "NBSPACE",
                 "fwSpace": "FWSPACE", "hyphen": "HYPHEN"}
        for child in e:
            # 형광펜 표시 등은 본문이 아니므로 뒤따르는 글자만 살린다.
            ET.SubElement(target, names.get(local(child), "MARK")).tail = child.tail

    def paralist(self, sub, out):
        target = ET.SubElement(out, "PARALIST")
        if sub is not None:
            target.set("VertAlign", camel(sub.get("vertAlign"), "TOP"))
            for p in kids(sub, "p"):
                self.paragraph(p, target)
        return target

    def shape_object(self, e, out):
        target = ET.SubElement(out, "SHAPEOBJECT", InstId=e.get("id", ""))
        size, pos = kid(e, "sz"), kid(e, "pos")
        if size is not None:
            ET.SubElement(target, "SIZE", Width=size.get("width", "0"), Height=size.get("height", "0"))
        if pos is not None:
            ET.SubElement(target, "POSITION", TreatAsChar=boolean(pos.get("treatAsChar")),
                          HorzOffset=signed(pos.get("horzOffset")),
                          VertOffset=signed(pos.get("vertOffset")))

    def equation(self, e, out):
        target = ET.SubElement(out, "EQUATION")
        self.shape_object(e, target)
        script = kid(e, "script")
        ET.SubElement(target, "SCRIPT").text = "".join(script.itertext()) if script is not None else ""

    def table(self, e, out):
        target = ET.SubElement(out, "TABLE", ColCount=e.get("colCnt", "0"),
                               RowCount=e.get("rowCnt", "0"), BorderFill=e.get("borderFillIDRef", ""))
        self.shape_object(e, target)
        margin = kid(e, "inMargin")
        if margin is not None:
            ET.SubElement(target, "INSIDEMARGIN", {k.capitalize(): v for k, v in margin.attrib.items()})
        for tr in kids(e, "tr"):
            row = ET.SubElement(target, "ROW")
            for tc in kids(tr, "tc"):
                addr, span, size = kid(tc, "cellAddr"), kid(tc, "cellSpan"), kid(tc, "cellSz")
                get = lambda node, key, default: node.get(key, default) if node is not None else default
                cell = ET.SubElement(
                    row, "CELL", BorderFill=tc.get("borderFillIDRef", ""),
                    ColAddr=get(addr, "colAddr", "0"), RowAddr=get(addr, "rowAddr", "0"),
                    ColSpan=get(span, "colSpan", "1"), RowSpan=get(span, "rowSpan", "1"),
                    Width=get(size, "width", "0"), Height=get(size, "height", "0"))
                self.paralist(kid(tc, "subList"), cell)

    # ── 그림·도형 ─────────────────────────────────

    def component(self, e, out):
        attrs = {"GroupLevel": e.get("groupLevel", "0")}
        for source, prefix in (("orgSz", "Ori"), ("curSz", "Cur")):
            size = kid(e, source)
            if size is not None:
                attrs[prefix + "Width"] = size.get("width", "0")
                attrs[prefix + "Height"] = size.get("height", "0")
        offset = kid(e, "offset")
        if offset is not None:
            attrs["XPos"], attrs["YPos"] = signed(offset.get("x")), signed(offset.get("y"))
        target = ET.SubElement(out, "SHAPECOMPONENT", attrs)
        info = kid(e, "renderingInfo")
        if info is not None:
            rendering = ET.SubElement(target, "RENDERINGINFO")
            tags = {"transMatrix": "TRANSMATRIX", "scaMatrix": "SCAMATRIX", "rotMatrix": "ROTMATRIX"}
            for matrix in info:
                if local(matrix) in tags:
                    ET.SubElement(rendering, tags[local(matrix)],
                                  {k.upper(): v for k, v in matrix.attrib.items()})

    def picture(self, e, out, top=True):
        target = ET.SubElement(out, "PICTURE")
        if top:
            self.shape_object(e, target)
        self.component(e, target)
        img = kid(e, "img")
        if img is not None:
            ref = img.get("binaryItemIDRef", "")
            bin_id = self.bin_ids.setdefault(ref, str(len(self.bin_ids) + 1))
            ET.SubElement(target, "IMAGE", BinItem=bin_id)

    def shape(self, e, out, top=False):
        tag = local(e)
        if tag == "container":
            target = ET.SubElement(out, "CONTAINER")
            if top:
                self.shape_object(e, target)
            self.component(e, target)
            for child in e:
                name = local(child)
                if name in SHAPES or name == "container":
                    self.shape(child, target)
                elif name == "pic":
                    self.picture(child, target, top=False)
                elif name in {"ole", "textart", "video", "chart"}:
                    ET.SubElement(target, name.upper())
                    self.warn(f"묶음 안 개체 {name}")
            return

        target = ET.SubElement(out, SHAPES[tag])
        if top:
            self.shape_object(e, target)
        drawing = ET.SubElement(target, "DRAWINGOBJECT")
        self.component(e, drawing)
        line = kid(e, "lineShape")
        if line is not None:
            style = line.get("style", "SOLID")
            ET.SubElement(drawing, "LINESHAPE", Color=color(line.get("color")),
                          Width=line.get("width", "0"), Style=LINE_STYLES.get(style, camel(style)),
                          HeadStyle=camel(line.get("headStyle"), "NORMAL"),
                          TailStyle=camel(line.get("tailStyle"), "NORMAL"),
                          HeadSize=camel(line.get("headSz"), "SMALL_SMALL"),
                          TailSize=camel(line.get("tailSz"), "SMALL_SMALL"),
                          Alpha=str(round(float(line.get("alpha", "0") or 0))))
        self.fill_brush(e, drawing)
        text = kid(e, "drawText")
        if text is not None:
            self.paralist(kid(text, "subList"), ET.SubElement(drawing, "DRAWTEXT"))

        def point(name, prefix):
            node = kid(e, name)
            if node is not None:
                target.set(prefix + "X", node.get("x", "0"))
                target.set(prefix + "Y", node.get("y", "0"))

        if tag in {"line", "connectLine"}:
            point("startPt", "Start")
            point("endPt", "End")
            target.set("IsReverseHV", boolean(e.get("isReverseHV")))
            if e.get("type") in CONNECTOR_TYPES:
                target.set("Type", str(CONNECTOR_TYPES.index(e.get("type"))))
            for p in kids(kid(e, "controlPoints"), "point") if kid(e, "controlPoints") is not None else ():
                ET.SubElement(target, "CONTROLPOINT", X=p.get("x", "0"), Y=p.get("y", "0"))
        elif tag in {"ellipse", "arc"}:
            point("center", "Center")
            point("ax1", "Axis1")
            point("ax2", "Axis2")
            if tag == "arc":
                target.set("Type", camel(e.get("type"), "NORMAL"))
            else:
                target.set("HasArcProperty", boolean(e.get("hasArcPr")))
        elif tag == "polygon":
            for p in kids(e, "pt"):
                ET.SubElement(target, "POINT", X=p.get("x", "0"), Y=p.get("y", "0"))
        elif tag == "curve":
            for s in kids(e, "seg"):
                ET.SubElement(target, "SEGMENT", Type=camel(s.get("type"), "CURVE"),
                              **{k.upper(): s.get(k, "0") for k in ("x1", "y1", "x2", "y2")})
        elif tag == "rect":
            target.set("Ratio", e.get("ratio", "0"))

    def images(self, mapping):
        if not self.bin_ids:
            return
        items = ET.SubElement(mapping, "BINDATALIST")
        storage = ET.SubElement(ET.SubElement(self.root, "TAIL"), "BINDATASTORAGE")
        for ref, bin_id in self.bin_ids.items():
            name = self.items.get(ref)
            if name not in self.names:
                name = next((n for n in self.names if Path(n).stem == ref and "bindata" in n.lower()), None)
            if not name:
                self.warn("이미지 데이터 없음")
                continue
            ET.SubElement(items, "BINITEM", BinData=bin_id, Format=Path(name).suffix.lstrip(".").lower() or "png")
            ET.SubElement(storage, "BINDATA", Id=bin_id).text = base64.b64encode(self.archive.read(name)).decode()


def convert_file(source, target) -> dict[str, int]:
    adapter = HwpxToHml(source)
    adapter.convert().write(target, encoding="utf-8", xml_declaration=True)
    return adapter.warnings


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: hwpx_to_hml.py input.hwpx output.hml")
    print(convert_file(sys.argv[1], sys.argv[2]) or "ok")
