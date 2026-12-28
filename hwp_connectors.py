#!/usr/bin/env python3
"""HWP 원본에서 연결선의 '방향 뒤집힘' 값을 읽어 HML 트리에 채운다.

세로·가로로 그은 연결선은 화살표가 어느 끝에 붙는지를 레코드 마지막의
isReverseHV 값으로 정한다. 한컴 HML 은 이 값을 저장하지 않고 rhwp 0.9.3 은
항상 0 으로 내보내므로 원본 바이너리에서 직접 읽어야 한다.
"""

from __future__ import annotations

import struct
import zlib

TAG_SHAPE_COMPONENT = 76
TAG_SHAPE_COMPONENT_LINE = 78
CONNECTOR_ID = b"loc$"


def iter_records(data: bytes):
    pos = 0
    while pos + 4 <= len(data):
        header = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        size = header >> 20
        if size == 0xFFF:
            size = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        yield header & 0x3FF, data[pos:pos + size]
        pos += size


def read_connectors(hwp_path) -> list[tuple[int, int, bool]]:
    """문서 순서대로 (그룹 안 X, Y, 뒤집힘)."""
    import olefile

    result = []
    with olefile.OleFileIO(str(hwp_path)) as ole:
        compressed = ole.openstream("FileHeader").read()[36] & 1
        section = 0
        while ole.exists(f"BodyText/Section{section}"):
            data = ole.openstream(f"BodyText/Section{section}").read()
            if compressed:
                data = zlib.decompress(data, -15)
            offset = None
            for tag, body in iter_records(data):
                if tag == TAG_SHAPE_COMPONENT:
                    offset = None
                    if body[:4] == CONNECTOR_ID:
                        # 묶이지 않은 개체는 ID 가 두 번 나온다.
                        start = 8 if body[4:8] == CONNECTOR_ID else 4
                        offset = struct.unpack_from("<ii", body, start)
                elif tag == TAG_SHAPE_COMPONENT_LINE and offset is not None:
                    result.append((*offset, struct.unpack_from("<I", body, len(body) - 4)[0] == 1))
                    offset = None
            section += 1
    return result


def apply_connector_directions(hwp_path, root) -> str | None:
    """root(HML)의 CONNECTLINE 에 IsReverseHV 를 채운다. 못 했으면 이유를 돌려준다."""
    lines = list(root.iter("CONNECTLINE"))
    if not lines:
        return None
    try:
        connectors = read_connectors(hwp_path)
    except Exception as exc:
        return f"연결선 방향을 읽지 못함: {exc}"
    if len(connectors) != len(lines):
        return f"연결선 수가 달라 방향을 보정하지 않음: {len(connectors)}/{len(lines)}"
    for line, (x, y, _) in zip(lines, connectors):
        component = line.find(".//SHAPECOMPONENT")
        position = (component.get("XPos", "0"), component.get("YPos", "0")) if component is not None else None
        if position != (str(x), str(y)):
            return "연결선 순서가 달라 방향을 보정하지 않음"
    for line, (_, _, reverse) in zip(lines, connectors):
        line.set("IsReverseHV", "true" if reverse else "false")
    return None
