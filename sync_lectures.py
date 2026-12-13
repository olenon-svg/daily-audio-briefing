"""Sync local nephrology lecture schedule and text extracts into the cloud repo."""

from __future__ import annotations

import json
import re
import shutil
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path

SOURCE_DIR = Path(r"C:\Users\joygh\Desktop\신장요로")
TEXT_SOURCE_DIR = SOURCE_DIR / "_필기기준텍스트"
REPO_ROOT = Path(__file__).resolve().parent
OUT_TEXT_DIR = REPO_ROOT / "lectures" / "texts"
OUT_META_PATH = REPO_ROOT / "lectures" / "schedule_meta.json"

DATE_OVERRIDES: dict[str, str] = {
    "060": "2026-12-30",
    "066": "2026-12-31",
    "079": "2027-01-06",
    "080": "2027-01-06",
}

MISSING_PDF_LECTURES: list[dict[str, str | bool]] = [
    {
        "num": "003",
        "professor": "김경",
        "title": "성분화이상",
        "date": "2026-12-14",
        "period": "3교시",
        "has_text": False,
        "note": "강의록 PDF 누락 (구족보 003_이상철_성분화이상 참고)",
    },
    {
        "num": "027",
        "professor": "김경",
        "title": "소아 요관질환",
        "date": "2026-12-21",
        "period": "2교시",
        "has_text": False,
        "note": "강의록 PDF 누락",
    },
    {
        "num": "028",
        "professor": "김경",
        "title": "소아 하부요로질환",
        "date": "2026-12-21",
        "period": "3교시",
        "has_text": False,
        "note": "강의록 PDF 누락",
    },
    {
        "num": "030",
        "professor": "김경",
        "title": "[소그룹토의] 요실금",
        "date": "2026-12-21",
        "period": "8교시",
        "has_text": False,
        "note": "강의록 PDF 누락",
    },
    {
        "num": "031",
        "professor": "김경",
        "title": "[소그룹토의] 배뇨곤란",
        "date": "2026-12-21",
        "period": "9교시",
        "has_text": False,
        "note": "강의록 PDF 누락",
    },
]

EXAMS: list[dict[str, str]] = [
    {"name": "기초의학 종합시험", "date": "2026-12-18"},
    {"name": "1차 평가 (요로의학, 001~034)", "date": "2026-12-23"},
    {"name": "2차 평가 (신장학, 035~080)", "date": "2027-01-08"},
]

PDF_PATTERN = re.compile(
    r"^(?P<num>\d{3})_(?P<prof>[^_]+)_(?P<rest>.+?)_(?P<date>\d{4}[-_]\d{2}[-_]\d{2})_(?P<period>.+?)\.pdf$"
)


def clean_title(prof: str, raw_rest: str) -> str:
    """Collapse repeated professor prefixes and normalize whitespace."""
    title = raw_rest.strip()
    while title.startswith(f"{prof}_"):
        title = title[len(prof) + 1 :].strip()
    return title.replace("_", " ").strip()


def format_period(raw_period: str) -> str:
    """Normalize period tokens such as '1_1' or '1_3 (1)' into Korean label."""
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", raw_period).strip()
    parts = re.split(r"[-_]", cleaned)
    if len(parts) == 2 and parts[0] == parts[1]:
        return f"{parts[0]}교시"
    if len(parts) == 2:
        return f"{parts[0]}~{parts[1]}교시"
    return f"{cleaned}교시"


def main() -> None:
    if not SOURCE_DIR.exists():
        raise FileNotFoundError(f"Source directory not found: {SOURCE_DIR}")

    OUT_TEXT_DIR.mkdir(parents=True, exist_ok=True)
    lectures_by_num: dict[str, dict[str, str | bool]] = {}

    # Copy all normalized lecture text extracts
    available_texts: set[str] = set()
    if TEXT_SOURCE_DIR.exists():
        for txt_path in sorted(TEXT_SOURCE_DIR.glob("*.txt")):
            norm_name = unicodedata.normalize("NFC", txt_path.name)
            num = Path(norm_name).stem
            target_path = OUT_TEXT_DIR / f"{num}.txt"
            shutil.copy2(txt_path, target_path)
            available_texts.add(num)

    # Parse PDF filenames for schedule dates and periods
    for pdf_path in sorted(SOURCE_DIR.glob("*.pdf")):
        norm_name = unicodedata.normalize("NFC", pdf_path.name)
        match = PDF_PATTERN.match(norm_name)
        if not match:
            continue

        num = match.group("num")
        prof = match.group("prof").strip()
        title = clean_title(prof, match.group("rest"))
        raw_date = match.group("date").replace("_", "-")
        date_str = DATE_OVERRIDES.get(num, raw_date)
        period = format_period(match.group("period"))

        lectures_by_num[num] = {
            "num": num,
            "professor": prof,
            "title": title,
            "date": date_str,
            "period": period,
            "has_text": num in available_texts,
            "text_file": f"lectures/texts/{num}.txt" if num in available_texts else "",
        }

    for entry in MISSING_PDF_LECTURES:
        num = str(entry["num"])
        if num not in lectures_by_num:
            lectures_by_num[num] = entry

    lectures = sorted(
        lectures_by_num.values(),
        key=lambda item: (str(item["date"]), str(item["num"])),
    )

    kst = timezone(timedelta(hours=9))
    meta = {
        "subject": "신장요로의학",
        "synced_at": datetime.now(kst).isoformat(),
        "exams": EXAMS,
        "lectures": lectures,
    }
    OUT_META_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_META_PATH.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(
        f"Synced {len(lectures)} lecture entries "
        f"({len(available_texts)} text files) -> {OUT_META_PATH}"
    )


if __name__ == "__main__":
    main()
