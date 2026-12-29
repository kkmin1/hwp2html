#!/usr/bin/env python3
"""Render JSON-based .gtree drawing objects as a standalone SVG."""

import html
import json
import math
import sys
from pathlib import Path


def dash_attr(value, sw=1.0):
    kind = str(value).lower()
    unit = max(float(sw), 1.2)
    if kind == "dotted":
        return f' stroke-dasharray="{unit * 1.6:.2f} {unit * 2.4:.2f}"'
    if kind in {"dashed", "dash"}:
        return f' stroke-dasharray="{unit * 4:.2f} {unit * 2:.2f}"'
    return ""


def opacity(value):
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 1.0


def arc_path(obj):
    """각도만 있는(직접 편집했거나 예전에 만든) 호의 경로."""
    cx, cy = float(obj["cx"]), float(obj["cy"])
    rx, ry = abs(float(obj["rx"])), abs(float(obj["ry"]))
    start, end = float(obj["startAngle"]), float(obj["endAngle"])
    a1, a2 = math.radians(start), math.radians(end)
    x1, y1 = cx + rx * math.cos(a1), cy + ry * math.sin(a1)
    x2, y2 = cx + rx * math.cos(a2), cy + ry * math.sin(a2)
    delta = (end - start) % 360
    large = 1 if delta > 180 else 0
    return f"M {x1:.2f} {y1:.2f} A {rx:.2f} {ry:.2f} 0 {large} 1 {x2:.2f} {y2:.2f}"


def spline_segments(points):
    """점을 모두 지나는 한글식 곡선을 3차 베지에 조각으로 바꾼다."""
    segments = []
    last = len(points) - 1
    tangent = [
        (
            (points[i + 1][0] - points[i - 1][0]) / 6,
            (points[i + 1][1] - points[i - 1][1]) / 6,
        ) if 0 < i < last else None
        for i in range(last + 1)
    ]
    for i in range(last):
        p, q = points[i], points[i + 1]
        t1, t2 = tangent[i], tangent[i + 1]
        c1 = (p[0] + t1[0], p[1] + t1[1]) if t1 else None
        c2 = (q[0] - t2[0], q[1] - t2[1]) if t2 else None
        if c1 is None and c2 is None:
            c1, c2 = p, q
        elif c1 is None:
            c1 = ((p[0] + c2[0]) / 2, (p[1] + c2[1]) / 2)
        elif c2 is None:
            c2 = ((q[0] + c1[0]) / 2, (q[1] + c1[1]) / 2)
        segments.append((p, c1, c2, q))
    return segments


def curve_segments(obj):
    """곡선 객체를 베지에 조각으로. straight에 든 구간은 직선이고, 그 사이의 곡선끼리만 부드럽게 잇는다."""
    points = [tuple(p) for p in obj["points"]]
    straight = set(obj.get("straight", ()))
    segments, start = [], 0
    for i in range(len(points) - 1):
        if i in straight:
            if i > start:
                segments += spline_segments(points[start:i + 1])
            segments.append((points[i], points[i], points[i + 1], points[i + 1]))
            start = i + 1
    if start < len(points) - 1:
        segments += spline_segments(points[start:])
    return segments


def segments_path(segments):
    head = segments[0][0]
    return f"M {head[0]:.2f} {head[1]:.2f}" + "".join(
        f" C {a[0]:.2f} {a[1]:.2f} {b[0]:.2f} {b[1]:.2f} {q[0]:.2f} {q[1]:.2f}"
        for _, a, b, q in segments
    )


def arrow_head(tip, toward, size, stroke, is_open=False):
    """tip 에서 끝나는 화살촉. toward 는 선이 들어오는 쪽의 점이다."""
    dx, dy = tip[0] - toward[0], tip[1] - toward[1]
    distance = math.hypot(dx, dy)
    if not distance:
        return ""
    ux, uy = dx / distance, dy / distance
    bx, by, half = tip[0] - ux * size, tip[1] - uy * size, size / 2
    a = f"{bx - uy * half:.2f},{by + ux * half:.2f}"
    b = f"{bx + uy * half:.2f},{by - ux * half:.2f}"
    point = f"{tip[0]:.2f},{tip[1]:.2f}"
    if is_open:
        return f'<polyline points="{a} {point} {b}" fill="none" stroke="{stroke}" stroke-width="{size / 14:.2f}"/>'
    return f'<polygon points="{point} {a} {b}" fill="{stroke}"/>'


def pull_back(tip, toward, size):
    """굵은 선 끝이 화살촉 밖으로 튀어나오지 않게 끝점을 당긴다."""
    distance = math.hypot(tip[0] - toward[0], tip[1] - toward[1])
    if not distance:
        return tip
    ratio = min(size * 0.95, distance) / distance
    return tip[0] + (toward[0] - tip[0]) * ratio, tip[1] + (toward[1] - tip[1]) * ratio


def trim_curve(segments, size):
    """곡선 끝에서 화살촉 길이만큼 잘라 낸 조각 목록."""
    segments = list(segments)
    tip = segments[-1][3]
    while len(segments) > 1 and math.dist(segments[-1][0], tip) < size * 0.95:
        segments.pop()
    curve = segments[-1]
    if math.dist(curve[0], tip) <= size * 0.95:
        return segments

    def split(t):
        mix = lambda p, q: (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
        ab, bc, cd = (mix(curve[k], curve[k + 1]) for k in range(3))
        abc, bcd = mix(ab, bc), mix(bc, cd)
        return curve[0], ab, abc, mix(abc, bcd)

    low, high = 0.0, 1.0
    for _ in range(20):
        middle = (low + high) / 2
        if math.dist(split(middle)[3], tip) > size * 0.95:
            low = middle
        else:
            high = middle
    segments[-1] = split(low)
    return segments


def flip_curve(segments):
    return [tuple(reversed(segment)) for segment in reversed(segments)]


def text_content(obj):
    runs = obj.get("runs")
    if not runs:
        return html.escape(str(obj.get("text", "")))
    size = float(obj.get("fs", 12))
    parts, shift = [], 0.0
    for text, level, italic in runs:
        target = {"sub": size * 0.22, "sup": -size * 0.32}.get(level, 0.0)
        attrs = f' dy="{target - shift:.2f}"' if target != shift else ""
        shift = target
        if level:
            attrs += f' font-size="{size * 0.68:.1f}"'
        if italic:
            attrs += ' font-style="italic"'
        parts.append(f"<tspan{attrs}>{html.escape(text)}</tspan>")
    return "".join(parts)


def render_object(obj):
    kind = obj.get("type")
    alpha = opacity(obj.get("opacity", 1))
    faded = opacity(obj.get("strokeOpacity", 1))
    stroke = obj.get("stroke", "#000000")
    sw = float(obj.get("sw", 1))
    dash = dash_attr(obj.get("dash"), sw)
    if obj.get("cap") == "round":
        dash = f' stroke-linecap="round" stroke-dasharray="0 {sw * 2:.2f}"'
    line = f'stroke="{stroke}" stroke-width="{sw}"{dash}'
    fill = "none" if obj.get("fillNone", "fill" not in obj) else obj.get("fill", "none")
    area = f'fill="{fill}" fill-opacity="{float(obj.get("fillOpacity", 100)) / 100}" opacity="{alpha}" {line}'
    if faded < 1:
        area += f' stroke-opacity="{faded}"'
    arrow = str(obj.get("arrow", "none")).lower()
    at_start, at_end = arrow in {"start", "both"}, arrow in {"end", "both"}
    if stroke == "none":
        at_start = at_end = False
    # 두꺼운 선은 화살촉이 선에 묻히지 않도록 최소 크기를 둔다.
    head, tail = (max(size, sw * 2) for size in obj.get("arrowSize", (15, 15)))
    is_open = bool(obj.get("arrowOpen"))

    def finish(body, first, after, before, last):
        """선과 화살촉을 한 덩어리로 묶는다(반투명일 때 겹친 곳이 진해지지 않게)."""
        body += arrow_head(first, after, head, stroke, is_open) if at_start else ""
        body += arrow_head(last, before, tail, stroke, is_open) if at_end else ""
        total = round(alpha * faded, 3)
        return f'<g opacity="{total}">{body}</g>' if total < 1 else body

    if kind == "line" or (kind == "polyline" and (at_start or at_end)):
        points = ([(float(obj["x1"]), float(obj["y1"])), (float(obj["x2"]), float(obj["y2"]))]
                  if kind == "line" else [tuple(p) for p in obj["points"]])
        points = [p for i, p in enumerate(points) if not i or p != points[i - 1]]
        if len(points) < 2:
            return ""
        shown = list(points)
        if not is_open:
            if at_start:
                shown[0] = pull_back(points[0], points[1], head)
            if at_end:
                shown[-1] = pull_back(points[-1], points[-2], tail)
        if kind == "line":
            (x1, y1), (x2, y2) = shown
            body = f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" {line}/>'
        else:
            path = " ".join(f"{x:g},{y:g}" for x, y in shown)
            body = f'<polyline points="{path}" stroke-linejoin="round" fill="none" {line}/>'
        return finish(body, points[0], points[1], points[-2], points[-1])
    if kind in {"arc", "bezier"}:
        if kind == "arc" and "curve" not in obj:
            return finish(f'<path d="{arc_path(obj)}" fill="none" {line}/>', *[(0, 0)] * 4)
        exact = obj.get("curve") if kind == "arc" else obj.get("controls")
        segments = [tuple(map(tuple, exact))] if exact else curve_segments(obj)
        first, last = segments[0][0], segments[-1][3]
        arc_type = obj.get("arcType") if kind == "arc" else None
        if arc_type in {"Pie", "Chord"} or (kind == "arc" and fill != "none"):
            path = segments_path(segments)
            if arc_type == "Pie":
                path += f' L {obj["center"][0]} {obj["center"][1]}'
            if arc_type in {"Pie", "Chord"}:
                path += " Z"
            return f'<path d="{path}" {area}/>'
        if at_end:
            segments = trim_curve(segments, tail)
        if at_start:
            segments = flip_curve(trim_curve(flip_curve(segments), head))
        body = f'<path d="{segments_path(segments)}" fill="none" {line}/>'
        return finish(body, first, segments[0][0], segments[-1][3], last)
    if kind in {"polygon", "polyline"}:
        points = " ".join(f"{x:g},{y:g}" for x, y in obj["points"])
        if kind == "polyline":
            return finish(f'<polyline points="{points}" stroke-linejoin="round" fill="none" {line}/>', *[(0, 0)] * 4)
        return f'<polygon points="{points}" stroke-linejoin="round" {area}/>'
    if kind == "circle":
        return f'<circle cx="{obj["cx"]}" cy="{obj["cy"]}" r="{obj["r"]}" {area}/>'
    if kind == "ellipse":
        turn = (f' transform="rotate({obj["rotation"]} {obj["cx"]} {obj["cy"]})"'
                if obj.get("rotation") else "")
        return (f'<ellipse cx="{obj["cx"]}" cy="{obj["cy"]}" rx="{obj["rx"]}" ry="{obj["ry"]}"'
                f'{turn} {area}/>')
    if kind == "rect":
        return (f'<rect x="{obj["x"]}" y="{obj["y"]}" width="{obj["w"]}" height="{obj["h"]}" '
                f'rx="{obj.get("rx", 0)}" {area}/>')
    if kind == "image":
        return (f'<image x="{obj["x"]}" y="{obj["y"]}" width="{obj["w"]}" height="{obj["h"]}" '
                f'preserveAspectRatio="none" opacity="{alpha}" href="{html.escape(obj["href"])}"/>')
    if kind == "text":
        anchor = {"left": "start", "middle": "middle", "right": "end"}.get(obj.get("align"), "middle")
        weight = "700" if obj.get("bold") else "400"
        style = "italic" if obj.get("italic") else "normal"
        size = float(obj.get("fs", 12))
        # dominant-baseline 은 첨자에서 흔들리므로 기준선을 직접 내린다.
        return (
            f'<text x="{obj["x"]}" y="{float(obj["y"]) + size * 0.35:.1f}" text-anchor="{anchor}" '
            f'font-family="\'Times New Roman\',\'Batang\',\'Noto Serif KR\',serif" '
            f'font-size="{size:g}" font-weight="{weight}" font-style="{style}" '
            f'fill="{obj.get("tc", "#000000")}" opacity="{alpha}" xml:space="preserve">{text_content(obj)}</text>'
        )
    # 조용히 빠뜨리지 않는다. 호출한 쪽이 이미지 폴백을 쓰거나 실패를 표시한다.
    raise ValueError(f"unsupported gtree object: {kind}")


def render(data):
    width = float(data.get("cvW", 1000))
    height = float(data.get("cvH", 800))
    body = "".join(render_object(obj) for obj in data.get("objects", []))
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:g} {height:g}" '
        f'width="{width:g}" height="{height:g}" '
        f'style="display:block;max-width:100%;height:auto;margin:0 auto">{body}</svg>'
    )


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: gtree_to_svg.py input.gtree output.svg")
    source, target = map(Path, sys.argv[1:])
    data = json.loads(source.read_text(encoding="utf-8"))
    target.write_text(render(data), encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
