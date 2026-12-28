#!/usr/bin/env python3
"""HWP/HWPX -> HML -> editable GTree/SVG -> HTML converter.

두 가지 경로가 있다.
  hancom : 한컴오피스 자동화로 HML 을 뽑는다(.hwp 만).
  rhwp   : rhwp 로 HWPX 를 만들고 hwpx_to_hml 로 읽는다. 한컴오피스가 필요 없다.
  auto   : rhwp 로 해 보고 실패하면 한컴으로 다시 변환한다(기본값).
.hwpx 입력은 언제나 어댑터로 바로 읽는다.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

from hml2html import HmlConverter
from hwp_connectors import apply_connector_directions
from hwpx_to_hml import convert_file

ENGINES = ("auto", "rhwp", "hancom")


def export_hwp_sources(source: Path, output_dir: Path, reference_dir: Path):
    """한컴으로 HML 과 네이티브 HTML 을 만든다. 이미지는 HTML 에 나온 순서."""
    from hwpapi import App

    hml_path = output_dir / f"{source.stem}.hml"
    reference_dir.mkdir(parents=True, exist_ok=True)
    reference_html = reference_dir / "reference.html"

    with App() as app:
        document = app.docs.open(source)
        document.save_as(str(hml_path), format="HWPML2X")
        document.save_as(str(reference_html), format="HTML")
        document.close(save=False)

    native_images = []
    if reference_html.exists():
        # PIC 번호는 중간에 처음부터 다시 매겨지기도 해서 파일명 순서는 문서
        # 순서가 아니다. 경로는 코드페이지에 따라 깨질 수 있어 파일명만 쓴다.
        text = reference_html.read_bytes().decode("cp949", errors="ignore")
        for src in re.findall(r"<img[^>]*?\bsrc=[\"']?([^\"'>]+)", text, re.I):
            name = re.split(r"[\\/]", urllib.parse.unquote(src))[-1]
            native_images.append(str(reference_dir / name))
    return hml_path, native_images


def find_rhwp() -> str:
    candidates = [os.environ.get("RHWP_EXE"), Path(__file__).with_name("rhwp") / "rhwp.exe"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    found = shutil.which("rhwp")
    if not found:
        raise RuntimeError("rhwp 를 찾지 못했습니다. RHWP_EXE 환경변수나 rhwp/rhwp.exe 를 준비하세요.")
    return found


def export_hwpx(source: Path, target: Path) -> None:
    result = subprocess.run(
        [find_rhwp(), "export-hwpx", str(source), str(target), "--verify"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    if result.returncode or not target.exists():
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise RuntimeError(f"rhwp 변환 실패(코드 {result.returncode}): {detail}")


def convert(source: Path, output_dir: Path, engine: str = "auto"):
    if engine != "auto" or source.suffix.lower() == ".hwpx":
        return convert_with(source, output_dir, engine)
    output_dir.mkdir(parents=True, exist_ok=True)
    existing = set((output_dir / "media").glob("*"))
    try:
        return convert_with(source, output_dir, "rhwp")
    except Exception as exc:
        # 실패한 변환이 새로 만든 그림이 결과에 섞이지 않게 치운다.
        for path in set((output_dir / "media").glob("*")) - existing:
            path.unlink(missing_ok=True)
        reason = f"rhwp 경로 실패로 한컴을 사용함: {type(exc).__name__}: {exc}"[:600]
        print(reason, file=sys.stderr)
        try:
            return convert_with(source, output_dir, "hancom", notes=[reason])
        except Exception as hancom_exc:
            raise RuntimeError(f"{reason} / 한컴 변환도 실패: {hancom_exc}") from hancom_exc


def convert_with(source: Path, output_dir: Path, engine: str, notes=()):
    output_dir.mkdir(parents=True, exist_ok=True)
    media_dir = output_dir / "media"
    media_dir.mkdir(exist_ok=True)
    is_hwpx = source.suffix.lower() == ".hwpx"
    if is_hwpx:
        engine = "hwpx"
    warnings = list(notes)

    # 한컴 HTML 내보내기는 브라우저 표시가 검증된 그림 이미지를 얻기 위한
    # 중간 단계일 뿐이다. 임시 폴더에서 읽고 필요한 파일만 media/로 저장한다.
    with tempfile.TemporaryDirectory(prefix="hwp2html_") as temp_dir:
        native_images = []
        if engine == "hancom":
            hml_path, native_images = export_hwp_sources(source, output_dir, Path(temp_dir))
        else:
            hwpx_path = source
            if not is_hwpx:
                hwpx_path = Path(temp_dir) / "source.hwpx"
                export_hwpx(source, hwpx_path)
            hml_path = output_dir / f"{source.stem}.hml"
            warnings += [f"{name} ({count})" for name, count in convert_file(hwpx_path, hml_path).items()]
        html_path = output_dir / f"{source.stem}.html"
        converter = HmlConverter(str(hml_path), media_dir=str(media_dir), native_images=native_images)
        if not is_hwpx:
            problem = apply_connector_directions(source, converter.root)
            if problem:
                warnings.append(problem)
        html_path.write_text(converter.convert(), encoding="utf-8")
    warnings += converter.warnings

    gtree_files = sorted(media_dir.glob("*.gtree"))
    svg_files = sorted(media_dir.glob("*.svg"))
    fallback_files = sorted(media_dir.glob("*_fallback.*"))
    report = {
        "source": str(source),
        "engine": engine,
        "html": str(html_path),
        "hml": str(hml_path),
        "containers": converter.container_counter,
        "standalone_shapes": converter.shape_counter,
        "editable_gtree": len(gtree_files),
        "editable_svg": len(svg_files),
        "gif_fallbacks": len(fallback_files),
        "equations": len(converter.eq_script_map),
        "footnotes": converter.footnote_counter,
        "embedded_images": len(converter.bin_images),
        "warnings": warnings,
    }
    (output_dir / "conversion-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path, help=".hwp 또는 .hwpx")
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--engine", choices=ENGINES, default=os.environ.get("HWP2HTML_ENGINE", "auto"))
    args = parser.parse_args()
    if args.engine not in ENGINES:
        parser.error(f"HWP2HTML_ENGINE 값이 잘못됨: {args.engine}")
    source = args.source.resolve()
    if not source.exists():
        raise SystemExit(f"input not found: {source}")
    output = (args.output or source.with_name(source.stem + "_html")).resolve()
    print(json.dumps(convert(source, output, args.engine), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
