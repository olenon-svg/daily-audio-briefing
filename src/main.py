"""Cloud daily audio briefing generator: Calendar + Lectures -> Gemini -> edge-tts MP3 -> Drive."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import edge_tts
import icalendar
import recurring_ical_events
import requests
from google import genai
from google.genai import types
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parent.parent
META_PATH = REPO_ROOT / "lectures" / "schedule_meta.json"
OUTPUT_DIR = REPO_ROOT / "output"
KST = ZoneInfo("Asia/Seoul")
WEEKDAYS_KO = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]

VOICE_MAP: dict[str, tuple[str, str]] = {
    "A": ("ko-KR-SunHiNeural", "+5%"),
    "B": ("ko-KR-InJoonNeural", "+5%"),
}

# MPEG-2 Layer 3 (24 kHz, 48 kbps, mono, 144 bytes/frame, 24 ms/frame) silence frame
SILENCE_FRAME = b"\xff\xf3\x64\xc4" + (b"\x00" * 140)
TURN_PAUSE_BYTES = SILENCE_FRAME * 12  # ~288 ms


class DialogueTurn(BaseModel):
    speaker: Literal["A", "B"]
    text: str


def get_target_date() -> date:
    raw = os.environ.get("TARGET_DATE", "").strip()
    if raw:
        return date.fromisoformat(raw)
    return datetime.now(KST).date()


def fetch_calendar_events(target_date: date, ics_url: str) -> list[str]:
    """Fetch today's Google Calendar events (including recurring) from private iCal URL."""
    if not ics_url:
        return []

    try:
        resp = requests.get(ics_url, timeout=20)
        resp.raise_for_status()
        cal = icalendar.Calendar.from_ical(resp.content)
        events = recurring_ical_events.of(cal).at(target_date)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] Failed to fetch calendar iCal: {exc}", file=sys.stderr)
        return []

    lines: list[str] = []
    for ev in events:
        summary = str(ev.get("SUMMARY", "제목 없음")).strip()
        dtstart = ev.get("DTSTART")
        dtend = ev.get("DTEND")

        time_label = "종일"
        if dtstart is not None:
            val = dtstart.dt
            if isinstance(val, datetime):
                start_kst = val.astimezone(KST) if val.tzinfo else val.replace(tzinfo=KST)
                time_label = start_kst.strftime("%H:%M")
                if dtend is not None and isinstance(dtend.dt, datetime):
                    end_kst = (
                        dtend.dt.astimezone(KST)
                        if dtend.dt.tzinfo
                        else dtend.dt.replace(tzinfo=KST)
                    )
                    time_label = f"{time_label}~{end_kst.strftime('%H:%M')}"

        desc = str(ev.get("DESCRIPTION", "")).strip().replace("\n", " ")
        if len(desc) > 140:
            desc = desc[:140] + "..."
        line = f"- [{time_label}] {summary}"
        if desc:
            line += f" (메모: {desc})"
        lines.append(line)

    return sorted(lines)


def load_lecture_context(target_date: date) -> tuple[str, str, str]:
    """Load D-days, today's lecture schedule, and lecture text extracts."""
    if not META_PATH.exists():
        return "시험 일정 정보 없음", "오늘 강의 일정 정보 없음", ""

    meta = json.loads(META_PATH.read_text(encoding="utf-8"))
    target_iso = target_date.isoformat()

    # Upcoming exams
    exam_lines: list[str] = []
    for exam in meta.get("exams", []):
        ex_date = date.fromisoformat(exam["date"])
        diff = (ex_date - target_date).days
        if diff > 0:
            dday = f"D-{diff}"
        elif diff == 0:
            dday = "D-DAY"
        else:
            dday = f"D+{abs(diff)}"
        exam_lines.append(f"- {exam['name']}: {exam['date']} ({dday})")

    lectures: list[dict] = meta.get("lectures", [])
    today_lectures = [lec for lec in lectures if lec.get("date") == target_iso]

    if today_lectures:
        mode = "오늘 정규 수업"
        focus_lectures = today_lectures
    else:
        mode = "수업 없는 날 (직전 복습 + 다음 수업 예습)"
        past = [lec for lec in lectures if lec.get("date", "") < target_iso]
        future = [lec for lec in lectures if lec.get("date", "") > target_iso]
        focus_lectures = past[-4:] + future[:3]

    schedule_lines: list[str] = [f"[{mode}]"]
    text_chunks: list[str] = []
    with_text = [lec for lec in focus_lectures if lec.get("has_text") and lec.get("text_file")]
    per_lecture_budget = max(2500, 45000 // max(1, len(with_text)))

    for lec in focus_lectures:
        num = lec.get("num", "")
        prof = lec.get("professor", "")
        title = lec.get("title", "")
        period = lec.get("period", "")
        lec_date = lec.get("date", "")
        has_text = bool(lec.get("has_text"))
        note = lec.get("note", "")

        status = "강의록 보유" if has_text else f"강의록 미보유({note or '수업 집중 필기 필요'})"
        schedule_lines.append(f"- {lec_date} {period} | {num} {title} ({prof} 교수) [{status}]")

        if has_text and lec.get("text_file"):
            txt_path = REPO_ROOT / lec["text_file"]
            if txt_path.exists():
                content = txt_path.read_text(encoding="utf-8", errors="replace").strip()
                if len(content) > per_lecture_budget:
                    content = content[:per_lecture_budget] + "\n...(이하 생략)"
                text_chunks.append(
                    f"=== [{num}] {title} ({prof} 교수, {lec_date} {period}) ===\n{content}"
                )

    return "\n".join(exam_lines), "\n".join(schedule_lines), "\n\n".join(text_chunks)


def generate_dialogue_script(
    target_date: date,
    exams_text: str,
    calendar_lines: list[str],
    schedule_text: str,
    lecture_texts: str,
) -> list[dict[str, str]]:
    """Generate a 10-minute 2-speaker Korean audio briefing script using Gemini API."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is missing.")

    client = genai.Client(api_key=api_key)
    model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

    weekday_ko = WEEKDAYS_KO[target_date.weekday()]
    cal_block = "\n".join(calendar_lines) if calendar_lines else "- 등록된 캘린더 일정 없음 (또는 iCal URL 미설정)"

    prompt = f"""당신은 한국 의대 본과 1학년 학생을 위한 매일 아침 7시 오디오 브리핑(NotebookLM Audio Overview 스타일) 제작진입니다.

오늘 날짜: {target_date.isoformat()} ({weekday_ko})

[시험 D-day]
{exams_text}

[오늘 Google Calendar 일정]
{cal_block}

[오늘 신장요로의학 수업 시간표]
{schedule_text}

[강의록 원문 발췌]
{lecture_texts if lecture_texts else "해당 날짜의 강의록 텍스트가 없습니다."}

위 실제 자료만을 바탕으로 약 10분 분량(한국어 공백 포함 4,400~4,800자, 32~38턴)의 2인 대화형 팟캐스트 대본을 JSON 배열로 작성하세요.

작성 규칙:
1. 화자 A(메인 진행자): 차분하고 명료하게 오늘 일정, 시험 D-day, 강의 핵심 뼈대를 이끈다.
2. 화자 B(파트너): 핵심 질문, 임상 감별 포인트, 시험 함정, 그리고 어이없고 웃기지만 사실관계는 100% 정확한 말장난 암기 팁을 짚어준다.
3. 전체 구성:
   - ① 오프닝 & 오늘 일정·시험 D-day·생활 패턴 리마인드(자정 전 취침, 7시간 30분 수면 루틴 등) (약 2분)
   - ② 오늘 수업 핵심 포인트, 감별 진단, 시험 함정, 말장난 암기법 (약 6~7분) — 강의록 PDF가 누락된 수업이 있으면 수업 중 집중 필기를 꼭 당부할 것
   - ③ 오늘의 최우선 행동 3가지 & 클로징 (약 1분)
4. 절대 금지: 강의록에 없는 의학 수치, 약물 용량, 학회 지침, 출처를 지어내지 마세요.
5. TTS 음성 합성에 바로 쓰이므로 마크다운 기호(*, #, -, `), 괄호 각주, 이모지를 넣지 말고 자연스러운 한국어 구어체 문장으로 작성하세요. 영어 의학 약어나 용어는 자연스럽게 발음되도록 문맥에 녹여 쓰세요.
"""

    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=list[DialogueTurn],
            temperature=0.6,
        ),
    )

    if not response.text:
        raise RuntimeError("Gemini returned an empty response.")

    parsed = json.loads(response.text)
    turns = [
        {"speaker": str(item["speaker"]).strip().upper(), "text": str(item["text"]).strip()}
        for item in parsed
        if str(item.get("text", "")).strip()
    ]
    if not turns:
        raise RuntimeError("Parsed dialogue script is empty.")

    total_chars = sum(len(t["text"]) for t in turns)
    print(f"Generated script: {len(turns)} turns, {total_chars} chars (model={model_name})")
    return turns


def strip_id3_and_align_frames(data: bytes) -> bytes:
    """Strip ID3v2/ID3v1 tags and align to the first MPEG audio sync frame."""
    start = 0
    if len(data) >= 10 and data[:3] == b"ID3":
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        start = min(len(data), 10 + size)

    while start + 1 < len(data):
        if data[start] == 0xFF and (data[start + 1] & 0xE0) == 0xE0:
            break
        start += 1

    end = len(data)
    if end - start >= 128 and data[end - 128 : end - 125] == b"TAG":
        end -= 128

    return data[start:end]


async def synthesize_turn(
    index: int,
    turn: dict[str, str],
    semaphore: asyncio.Semaphore,
    max_retries: int = 3,
) -> tuple[int, bytes]:
    voice, rate = VOICE_MAP.get(turn["speaker"], VOICE_MAP["A"])
    last_error: Exception | None = None

    async with semaphore:
        for attempt in range(1, max_retries + 1):
            try:
                communicate = edge_tts.Communicate(turn["text"], voice, rate=rate)
                chunks: list[bytes] = []
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        chunks.append(chunk["data"])
                raw_mp3 = b"".join(chunks)
                if not raw_mp3:
                    raise RuntimeError(f"Empty audio stream for turn {index}")
                return index, strip_id3_and_align_frames(raw_mp3)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < max_retries:
                    await asyncio.sleep(1.5 * attempt)

    raise RuntimeError(f"Failed turn {index} after {max_retries} attempts: {last_error}")


async def synthesize_mp3(turns: list[dict[str, str]], out_path: Path) -> None:
    semaphore = asyncio.Semaphore(3)
    tasks = [synthesize_turn(i, turn, semaphore) for i, turn in enumerate(turns)]
    results = await asyncio.gather(*tasks)
    results.sort(key=lambda x: x[0])

    segments = [audio for _, audio in results if audio]
    if not segments:
        raise RuntimeError("No audio segments generated.")

    merged = TURN_PAUSE_BYTES.join(segments)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(merged)

    est_seconds = int(round((len(merged) * 8) / 48000))
    mins, secs = divmod(est_seconds, 60)
    print(
        f"Synthesized MP3: {out_path.name} | "
        f"{len(merged) / 1024:.1f} KB | Est. duration: {mins:02d}:{secs:02d}"
    )


def upload_to_drive_webhook(mp3_path: Path, webhook_url: str, secret: str) -> str | None:
    """Upload the MP3 to Google Drive via Google Apps Script web app."""
    if not webhook_url:
        print("[INFO] DRIVE_WEBHOOK_URL not set; skipping Google Drive upload.")
        return None

    payload = {
        "secret": secret,
        "filename": mp3_path.name,
        "mimeType": "audio/mpeg",
        "dataBase64": base64.b64encode(mp3_path.read_bytes()).decode("ascii"),
    }

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                webhook_url,
                json=payload,
                timeout=120,
                allow_redirects=True,
            )
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Apps Script error: {data}")
            url = data.get("url", "")
            print(f"Uploaded to Google Drive: {url}")
            return url
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            print(f"[WARN] Drive upload attempt {attempt} failed: {exc}", file=sys.stderr)

    raise RuntimeError(f"Google Drive upload failed after 3 attempts: {last_error}")


def main() -> int:
    target_date = get_target_date()
    ics_url = os.environ.get("GCAL_ICS_URL", "").strip()
    webhook_url = os.environ.get("DRIVE_WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("DRIVE_WEBHOOK_SECRET", "").strip()

    print(f"=== Daily Audio Briefing Pipeline ({target_date.isoformat()}) ===")
    calendar_lines = fetch_calendar_events(target_date, ics_url)
    print(f"Calendar events found: {len(calendar_lines)}")

    exams_text, schedule_text, lecture_texts = load_lecture_context(target_date)
    turns = generate_dialogue_script(
        target_date=target_date,
        exams_text=exams_text,
        calendar_lines=calendar_lines,
        schedule_text=schedule_text,
        lecture_texts=lecture_texts,
    )

    out_path = OUTPUT_DIR / f"{target_date.isoformat()}_아침브리핑.mp3"
    asyncio.run(synthesize_mp3(turns, out_path))

    upload_to_drive_webhook(out_path, webhook_url, webhook_secret)
    return 0


if __name__ == "__main__":
    sys.exit(main())
