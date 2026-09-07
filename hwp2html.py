#!/usr/bin/env python3
"""End-to-end HWP -> HML -> editable GTree/SVG -> HTML converter."""

import argparse
import json
import re
import tempfile
from pathlib import Path

from hwpapi import App

from hml2html import HmlConverter


def export_hwp_sources(source: Path, output_dir: Path, reference_dir: Path):
    hml_path = output_dir / f"{source.stem}.hml"
    reference_dir.mkdir(parents=True, exist_ok=True)
    reference_html = reference_dir / "reference.html"

    with App() as app:
        document = app.docs.open(source)
        document.save_as(str(hml_path), format="HWPML2X")
        document.save_as(str(reference_html), format="HTML")
        document.close(save=False)

    fallback_images = []
    picture_images = []
    if reference_html.exists():
        # reference.html 안의 file:/// 절대경로는 한글 코드페이지에 따라
        # 깨질 수 있다. 한컴이 함께 만든 PIC* 파일명은 문서 순서대로
        # 증가하므로 폴더를 직접 정렬해 읽는 편이 더 안전하다.
        for candidate in sorted(reference_dir.glob("PIC*")):
            if candidate.suffix.lower() == ".gif":
                fallback_images.append(str(candidate))
            elif candidate.suffix.lower() in {".bmp", ".png", ".jpg", ".jpeg", ".webp"}:
                picture_images.append(str(candidate))
    return hml_path, reference_html, fallback_images, picture_images


def convert(source: Path, output_dir: Path):
    output_dir.mkdir(parents=True, exist_ok=True)
    media_dir = output_dir / "media"
    media_dir.mkdir(exist_ok=True)

    # 한컴 HTML 내보내기는 브라우저 표시가 검증된 그림/수식 이미지를
    # 얻기 위한 중간 단계일 뿐이다. 출력 폴더에 native_reference를 남기지
    # 않고 임시 폴더에서 읽은 뒤 필요한 파일만 media/로 저장한다.
    with tempfile.TemporaryDirectory(prefix="hwp2html_native_") as temp_dir:
        hml_path, _, fallback_images, picture_images = export_hwp_sources(
            source, output_dir, Path(temp_dir)
        )
        html_path = output_dir / f"{source.stem}.html"
        converter = HmlConverter(
            str(hml_path),
            media_dir=str(media_dir),
            fallback_images=fallback_images,
            picture_images=picture_images,
        )
        html_path.write_text(converter.convert(), encoding="utf-8")

    gtree_files = sorted(media_dir.glob("*.gtree"))
    svg_files = sorted(media_dir.glob("*.svg"))
    fallback_files = sorted(media_dir.glob("*_fallback.*"))
    report = {
        "source": str(source),
        "html": str(html_path),
        "hml": str(hml_path),
        "containers": converter.container_counter,
        "editable_gtree": len(gtree_files),
        "editable_svg": len(svg_files),
        "gif_fallbacks": len(fallback_files),
        "equations": len(converter.eq_script_map),
        "footnotes": converter.footnote_counter,
        "embedded_images": len(converter.bin_images),
    }
    (output_dir / "conversion-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("-o", "--output", type=Path)
    args = parser.parse_args()
    source = args.source.resolve()
    if not source.exists():
        raise SystemExit(f"input not found: {source}")
    output = (args.output or source.with_name(source.stem + "_html")).resolve()
    print(json.dumps(convert(source, output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
