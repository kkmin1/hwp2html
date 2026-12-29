"""한글 문서를 쪽 모양이 원본과 같은 HTML 한 파일로 만든다.

한글이 저장한 PDF의 글자 윤곽·선·그림을 좌표 그대로 SVG로 옮긴다.
글꼴이 없는 기기에서도 모양이 같고, 투명한 글자층으로 검색·복사도 된다.

    python hwp_pages.py 문서.hwp|문서.pdf [-o 결과.html]
"""
import argparse
import base64
import html
import io
import re
import sys
import tempfile
from pathlib import Path

import pymupdf

NUM = rb"-?\d*\.?\d+"
# 한글은 반투명 도형을 "자르기 경로 + 8x8 점무늬 타일"로 저장하는데 경로 좌표가 8배 크다.
TILE = rb"q\s+(?:%b\s+){3}rg\s+(?:%b\s+){6}cm\s+/\w+\s+Do\s+Q\s*" % (NUM, NUM)
HALFTONE = re.compile(rb"((?:%b\s+%b\s+(?:%b\s+%b\s+%b\s+%b\s+c|[ml])\s+|h\s+)+)W(\*?)\s+n\s+((?:%b)+)"
                      % (NUM, NUM, NUM, NUM, NUM, NUM, TILE))


def _mask_density(doc, page):
    """점무늬 이미지마다 칠해지는 점의 비율. {이름: 비율}"""
    result = {}
    for image in page.get_images(full=True):
        xref, width, height, name = image[0], image[2], image[3], image[7]
        if (width, height) == (8, 8) and doc.xref_get_key(xref, "ImageMask")[1] == "true":
            bits = "".join(f"{b:08b}" for b in doc.xref_stream(xref)[:8])
            painted = "1" if "1 0" in doc.xref_get_key(xref, "Decode")[1] else "0"
            result[name.encode()] = bits.count(painted) / 64
    return result


def repair_halftones(doc):
    """화면 밖으로 밀려난 반투명 도형을 제자리의 진짜 반투명 도형으로 바꾼다."""
    repaired = 0
    for page in doc:
        content = page.read_contents()
        if b" Do" not in content:
            continue
        density = _mask_density(doc, page)
        if not density:
            continue
        height = page.mediabox.height
        states = {}

        def fix(match):
            nonlocal repaired
            path, rule, tiles = match.groups()
            names = re.findall(rb"/(\w+)\s+Do", tiles)
            if any(name not in density for name in names):
                return match[0]
            values = [float(v) for v in re.findall(NUM, path)]
            corners = [tuple(map(float, c)) for c in
                       re.findall(rb"(%b)\s+(%b)\s+cm" % (NUM, NUM), tiles)]
            left, right = min(c[0] for c in corners), max(c[0] for c in corners)
            if abs(min(values[::2]) / 8 - left) > 4 or abs(max(values[::2]) / 8 - right) > 4:
                return match[0]
            color = re.search(rb"(?:%b\s+){3}rg" % NUM, tiles)[0]
            alpha = round(sum(density[n] for n in names) / len(names), 3)
            state = states.setdefault(alpha, f"HwpA{len(states)}")
            repaired += 1  # 호는 원본이 두 번 겹쳐 칠해 더 진하다. 그대로 둔다.
            return b"q /%b gs %b 0.125 0 0 0.125 0 %f cm %bf%b Q\n" % (
                state.encode(), color, height * 7 / 8, path, rule)

        fixed, _ = HALFTONE.subn(fix, content)
        if not states:
            continue
        xref = page.get_contents()[0]
        doc.update_stream(xref, fixed)
        page.set_contents(xref)
        for alpha, state in states.items():
            gs = doc.get_new_xref()
            doc.update_object(gs, f"<</Type/ExtGState/ca {alpha}/CA {alpha}>>")
            kind, value = doc.xref_get_key(page.xref, "Resources")
            owner, prefix = (int(value.split()[0]), "") if kind == "xref" else (page.xref, "Resources/")
            doc.xref_set_key(owner, f"{prefix}ExtGState/{state}", f"{gs} 0 R")
    return repaired


BOLD = re.compile(rb"(q\s+(%b)(?:\s+%b){5}\s+cm\s(?:(?!\bcm\b|\bq\b|\bQ\b).)*?\b2\s+Tr\s+)(%b)(\s+w\b)" % (NUM, NUM, NUM), re.S)


def scale_bold_outlines(doc):
    """굵은 글자 윤곽선 두께에 축척을 미리 곱한다. MuPDF의 SVG 출력이 이 축척을 빠뜨린다."""
    for page in doc:
        content = page.read_contents()
        fixed, count = BOLD.subn(
            lambda m: m[1] + b"%f" % (float(m[3]) * abs(float(m[2]))) + m[4], content)
        if count != len(re.findall(rb"\b2\s+Tr\b", content)):
            raise RuntimeError(f"{page.number + 1}쪽의 굵은 글자 두께를 읽지 못했습니다")
        if count:
            xref = page.get_contents()[0]
            doc.update_stream(xref, fixed)
            page.set_contents(xref)


def _short(value):
    return f"{value:.3f}".rstrip("0").rstrip(".").replace("-0.", "-.") or "0"


USE = re.compile(r'<use data-text="[^"]*" xlink:href="#([^"]+)"([^>]*?) transform="matrix\(([^)]+)\)"([^>]*)/>\n?')
FONT_SIZE = 6000  # 글꼴 하나에 담는 글자 모양 수 (사용자 정의 영역 6400자)


def build_font(paths, name):
    """SVG 글자 윤곽(1em = 1, 위쪽이 +)들을 WOFF2 글꼴로 만든다."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.t2CharStringPen import T2CharStringPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.svgLib.path import parse_path

    upm = 4096
    names = [".notdef"] + [f"g{i}" for i in range(len(paths))]
    charstrings = {}
    for glyph, path in zip(names, [""] + paths):
        pen = T2CharStringPen(upm, None)
        parse_path(path, TransformPen(pen, (upm, 0, 0, upm, 0, 0)))
        charstrings[glyph] = pen.getCharString()
    builder = FontBuilder(upm, isTTF=False)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({0xE000 + i: f"g{i}" for i in range(len(paths))})
    builder.setupCFF(name, {"FullName": name}, charstrings, {})
    builder.setupHorizontalMetrics({glyph: (upm, 0) for glyph in names})
    builder.setupHorizontalHeader(ascent=upm, descent=-upm // 4)
    builder.setupNameTable({"familyName": name, "styleName": "Regular"})
    builder.setupOS2(sTypoAscender=upm, sTypoDescender=-upm // 4, usWinAscent=upm, usWinDescent=upm // 4)
    builder.setupPost()
    builder.font.flavor = "woff2"
    data = io.BytesIO()
    builder.save(data)
    return base64.b64encode(data.getvalue()).decode()


def _page_svg(page, number, glyphs):
    svg = page.get_svg_image(text_as_path=True)
    local = {}

    def glyph(match):
        local[match[1]] = glyphs.setdefault(match[2], len(glyphs))
        return ""

    svg = re.sub(r'<path id="([^"]+)" d="([^"]*)"/>\n?', glyph, svg)
    svg = re.sub(r"base64,([^\"]*)", lambda m: "base64," + re.sub(r"\s+", "", m[1]), svg)
    svg = re.sub(r'id="((?:clip|mask|image|pattern|sh)\w*)"', rf'id="p{number}\1"', svg)
    svg = re.sub(r'(url\(#|href="#)((?:clip|mask|image|pattern|sh)\w*)', rf"\1p{number}\2", svg)

    # 크기·색이 같은 글자를 한 <text>로 묶고 글자마다 원본 좌표를 준다.
    out, last, state, run = [], 0, None, []

    def flush():
        if not run:
            return
        (a, b, c, d, extra, font), size = state, abs(state[3]) or abs(state[1])
        scale = [a / size, b / size, -c / size, -d / size]
        attrs = "" if all(abs(v - w) < 1e-6 for v, w in zip(scale, (1, 0, 0, 1))) else \
            ' transform="matrix(%s 0 0)"' % " ".join(f"{v:.6g}" for v in scale)
        extra = re.sub(r'stroke-width="([^"]+)"', lambda m: f'stroke-width="{_short(float(m[1]) * size)}"', extra)
        if font:
            attrs += f' font-family="h{font}"'
        ys = [y for _, _, y in run]
        ys = ys[:1] if len(set(ys)) == 1 else ys
        out.append(f'<text{attrs}{extra} font-size="{size:g}" x="{" ".join(x for _, x, _ in run)}" '
                   f'y="{" ".join(ys)}">{"".join(char for char, _, _ in run)}</text>')
        run.clear()

    for m in USE.finditer(svg):
        a, b, c, d, e, f = (float(v) for v in m[3].split(","))
        font, code = divmod(local[m[1]], FONT_SIZE)
        key = (a, b, c, d, m[2] + m[4], font)
        if m.start() != last or key != state:
            flush()
            out.append(svg[last:m.start()])
            state = key
        last = m.end()
        size, det = abs(d) or abs(b), a * d - b * c
        if det:
            # 줄인 변환 [a, b, -c, -d]/size 안에서의 위치
            run.append((chr(0xE000 + code), _short((d * e - c * f) / det * size),
                        _short(-(a * f - b * e) / det * size)))
    flush()
    out.append(svg[last:])
    svg = "".join(out).replace("xlink:href", "href")
    if "data-text=" in svg:
        raise RuntimeError(f"{number}쪽에서 처리하지 못한 글자가 있습니다")

    layer = []
    for block in page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]:
        for line in block.get("lines", []):
            if line["dir"] != (1.0, 0.0):
                continue
            for span in line["spans"]:
                text = re.sub(r"[\ue000-\uf8ff\ufffd\x00-\x1f\U000f0000-\U0010ffff]", "", span["text"])
                if not text.strip() or text != span["text"]:
                    continue
                x, y = span["origin"]
                layer.append(f'<text x="{_short(x)}" y="{_short(y)}" font-size="{_short(span["size"])}" '
                             f'textLength="{_short(span["bbox"][2] - x)}">{html.escape(text)}</text>')
    head = re.match(r"\s*(?:<\?xml.*?\?>\s*)?(?:<!DOCTYPE.*?>\s*)?<svg[^>]*>", svg, re.S)
    body = svg[head.end():].replace("</svg>", "")
    width, height = page.rect.width, page.rect.height
    return (f'<svg class="page" id="page{number}" width="{width:g}pt" height="{height:g}pt" '
            f'viewBox="0 0 {width:g} {height:g}">'
            f'<g class="v" aria-hidden="true">{re.sub(r">\s+<", "><", body).strip()}</g><g class="t">{"".join(layer)}</g></svg>')


def pdf_to_html(pdf, output, title):
    doc = pymupdf.open(pdf)
    repaired = repair_halftones(doc)
    scale_bold_outlines(doc)
    glyphs = {}
    pages = [_page_svg(page, i, glyphs) for i, page in enumerate(doc, 1)]
    width, height = doc[0].rect.width, doc[0].rect.height
    paths = list(glyphs)
    fonts = "\n".join(
        f'@font-face{{font-family:h{i};src:url(data:font/woff2;base64,{build_font(paths[k:k + FONT_SIZE], f"h{i}")})}}'
        for i, k in enumerate(range(0, len(paths), FONT_SIZE)))
    Path(output).write_text(
        f'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>
{fonts}
body{{margin:0;background:#d8d8d8}}
.page{{display:block;margin:12px auto;background:#fff;max-width:100%;height:auto;aspect-ratio:{width:g}/{height:g};content-visibility:auto;contain-intrinsic-size:{width:g}pt {height:g}pt}}
.v{{font-family:h0;user-select:none;pointer-events:none;text-rendering:geometricPrecision}}
.t text{{fill:transparent;white-space:pre;font-family:serif}}
@page{{size:{width:g}pt {height:g}pt;margin:0}}
@media print{{body{{background:none}}.page{{margin:0;content-visibility:visible;break-after:page}}.page:last-child{{break-after:auto}}}}
</style></head><body>
{chr(10).join(pages)}
</body></html>
''', encoding="utf-8")
    return len(pages), len(glyphs), repaired


def hwp_to_pdf(source, pdf):
    from hwpapi import App

    with App() as app:
        document = app.docs.open(source)
        document.save_as(str(pdf), format="PDF")
        document.close(save=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source")
    parser.add_argument("-o", "--output")
    args = parser.parse_args()
    source = Path(args.source).resolve()
    output = Path(args.output) if args.output else source.with_suffix(".pages.html")
    with tempfile.TemporaryDirectory() as work:
        pdf = source
        if source.suffix.lower() != ".pdf":
            pdf = Path(work) / "document.pdf"
            hwp_to_pdf(source, pdf)
        pages, glyphs, repaired = pdf_to_html(pdf, output, source.stem)
    print(f"{output} ({pages}쪽, 글자 모양 {glyphs}개, 반투명 도형 복원 {repaired}개, "
          f"{output.stat().st_size / 1e6:.1f}MB)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
