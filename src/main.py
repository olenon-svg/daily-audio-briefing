"""Cloud daily audio briefing: 2-stage podcast writer + Gemini 3.8 Multi-Speaker TTS."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import time
import wave
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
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

# Fallback edge-tts voices if Gemini TTS fails across all candidate models
EDGE_VOICE_MAP: dict[str, tuple[str, str]] = {
    "지민": ("ko-KR-SunHiNeural", "+5%"),
    "현우": ("ko-KR-InJoonNeural", "+5%"),
}
EDGE_SILENCE_FRAME = b"\xff\xf3\x64\xc4" + (b"\x00" * 140)
EDGE_TURN_PAUSE_BYTES = EDGE_SILENCE_FRAME * 12  # ~288 ms


class DialogueTurn(BaseModel):
    speaker: Literal["지민", "현우"]
    style: str
    text: str


class ActScript(BaseModel):
    title: str
    mood_direction: str
    turns: list[DialogueTurn]


class PodcastScript(BaseModel):
    acts: list[ActScript]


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


def generate_text_with_retry(
    client: genai.Client,
    primary_model: str,
    contents: str,
    config: types.GenerateContentConfig,
    stage_label: str,
) -> tuple[str, str]:
    """Call Gemini text/JSON generation with retry backoff and fallback model on 503/429."""
    candidates = [primary_model]
    if primary_model != "gemini-2.5-flash-lite":
        candidates.append("gemini-2.5-flash-lite")

    last_error: Exception | None = None
    for model_name in candidates:
        for attempt in range(1, 4):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                if not resp.text:
                    raise RuntimeError(f"{stage_label} returned empty response.")
                return resp.text, model_name
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                err_str = str(exc)
                wait_sec = (
                    20 * attempt
                    if ("503" in err_str or "429" in err_str or "UNAVAILABLE" in err_str)
                    else 5
                )
                print(
                    f"[WARN] {stage_label} ({model_name}) attempt {attempt} failed: {exc}",
                    file=sys.stderr,
                )
                if attempt < 3:
                    time.sleep(wait_sec)

    raise RuntimeError(f"{stage_label} failed across all models: {last_error}")


def extract_briefing_plan(
    client: genai.Client,
    model_name: str,
    target_date: date,
    exams_text: str,
    calendar_lines: list[str],
    schedule_text: str,
    lecture_texts: str,
) -> str:
    """Stage 1: Extract high-yield story angles, clinical traps, cases, and mnemonics."""
    weekday_ko = WEEKDAYS_KO[target_date.weekday()]
    cal_block = "\n".join(calendar_lines) if calendar_lines else "- 별도 캘린더 일정 없음"

    prompt = f"""당신은 의대 본과 1학년 수석 멘토이자 인기 의학 팟캐스트 기획자입니다.
오늘 날짜: {target_date.isoformat()} ({weekday_ko})

[시험 D-day]
{exams_text}

[오늘 캘린더 일정]
{cal_block}

[오늘 신장요로의학 시간표]
{schedule_text}

[강의록 원문 발췌]
{lecture_texts if lecture_texts else "해당 날짜의 강의록 텍스트가 없습니다."}

위 원문 자료만을 근거로 오늘 아침 10분 오디오 브리핑의 핵심 재료(Show Notes)를 정리해 주세요:
1. 오늘의 빅픽처: 오늘 수업들이 왜 이 순서로 배치됐는지 한 줄 스토리라인 + PDF 누락 강의가 있다면 수업 중 필기 경보.
2. 시험 최빈출 감별 & 함정 Top 5: 교수님들이 시험에서 바꿔치기하기 딱 좋은 포인트(원문 수치·해부/발생/영상/핵의학/기구 기준 정확히 유지).
3. 짧은 임상/시험 시나리오 2개: "만약 이런 환자가 왔는데~" 형태로 감별 진단과 다음 조치를 짚는 스토리.
4. 웃기지만 사실에 100% 정확한 말장난 암기법 2~3개.
5. 오늘의 생활 리마인드(자정 전 취침·7시간 30분 수면 루틴) 및 최우선 행동 3가지.

절대 규칙: 강의록 원문에 없는 수치, 약물 용량, 학회 지침, 출처는 절대 만들어내지 마세요."""

    text, used_model = generate_text_with_retry(
        client=client,
        primary_model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.4),
        stage_label="Stage 1 planner",
    )
    print(f"Stage 1 plan extracted ({len(text)} chars, model={used_model})")
    return text


def generate_act_scripts(
    client: genai.Client,
    model_name: str,
    target_date: date,
    show_notes: str,
) -> list[ActScript]:
    """Stage 2: Turn show notes into a lively 3-Act NotebookLM-style podcast script."""
    weekday_ko = WEEKDAYS_KO[target_date.weekday()]

    prompt = f"""당신은 Google NotebookLM Audio Overview 수준의 생동감 넘치는 한국어 2인 팟캐스트 대본 작가입니다.
오늘 날짜: {target_date.isoformat()} ({weekday_ko})

아래 기획 노트를 바탕으로, 두 진행자 **지민**과 **현우**가 스튜디오에서 마주 앉아 진짜 사람처럼 자연스럽게 주고받는 **3개 Act** 대본을 JSON으로 작성하세요.
- **지민(여성 진행자)**: 따뜻하고 명료한 톤으로 오늘 일정, 핵심 질문, 청취자 시점 정리를 이끈다.
- **현우(남성 진행자)**: 목소리가 단단하고 발음이 또렷한 남자 아나운서/지식 방송 앵커 톤. 가라앉거나 지나치게 들뜨지 않고, 자신감 있고 적당한 탄력과 생동감으로 핵심 감별과 시험 함정을 명쾌하게 전달하는 스타일.

[기획 노트]
{show_notes}

작성 규칙 (매우 중요):
1. 정확히 **3개의 Act**로 나눕니다:
   - Act 1: 오프닝, 시험 D-day, 오늘 시간표 빅픽처 & 수면/생활 리마인드 (13~15턴, 약 1,200자)
   - Act 2: 핵심 감별, 임상 시나리오, 시험 함정 티키타카 (18~22턴, 약 2,200자)
   - Act 3: 말장난 암기법 총정리 & 오늘 최우선 행동 3가지, 클로징 (13~15턴, 약 1,100자)
2. 전체 분량 목표: 총 **44~52턴**, 한국어 공백 포함 **4,200~4,800자** (약 10분 분량). 너무 짧게 줄이지 말고 생생한 예시와 비유를 충분히 담으세요.
3. **기계적인 교과서 낭독체 및 과장된 호들갑 모두 금지!**
   - "~입니다. ~합니다."를 길게 나열하지 마세요.
   - 짧은 공감·질문·확인 턴(예: "잠깐만요, 그 부분 시험에서 자주 바꿔치기하는 포인트 맞죠?", "아, 그 기준을 먼저 잡으니까 훨씬 선명하네요.", "진지하게 말씀하시니까 더 웃기긴 한데, 절대 안 까먹겠네요.")과 2~3문장 핵심 설명 턴을 리듬감 있게 교차하세요.
   - 자연스러운 구어체("~거든요", "~잖아요", "솔직히 헷갈리기 쉽죠", "딱 이것만 구분하면 됩니다")를 쓰세요.
4. **턴별 `style` 필드 (영문 짧은 연기 디렉션)**:
   - 각 대사의 감정과 호흡에 맞는 짧은 영문 디렉션을 넣으세요.
   - 지민 예: `"warm, articulate Korean podcast host"`, `"curious, thoughtful question"`, `"appreciative, calm agreement"`
   - 현우 예: `"crisp, confident Korean male news announcer"`, `"clear, authoritative yet engaging broadcast host"`, `"articulate, upbeat analytical delivery"`, `"warm, reassuring anchor closing"`
5. **음성 합성 최적화**:
   - `text`에는 마크다운 기호(*, #, -, `), 괄호 각주, 이모지, 특수기호를 절대 넣지 마세요.
   - 영어 약어나 용어는 한국어 TTS 모델이 자연스럽게 발음할 수 있게 문맥 속에 녹여 쓰세요.
6. **사실 정확성**: 기획 노트의 원문 근거 외 수치·출처는 절대 창작하지 마세요."""

    text, used_model = generate_text_with_retry(
        client=client,
        primary_model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PodcastScript,
            temperature=0.8,
        ),
        stage_label="Stage 2 script writer",
    )

    parsed = PodcastScript.model_validate_json(text)
    if not parsed.acts:
        raise RuntimeError("Parsed podcast script has 0 acts.")

    total_turns = sum(len(a.turns) for a in parsed.acts)
    total_chars = sum(len(t.text) for a in parsed.acts for t in a.turns)
    print(
        f"Stage 2 script generated: {len(parsed.acts)} acts, "
        f"{total_turns} turns, {total_chars} chars (model={used_model})"
    )
    return parsed.acts


def extract_pcm_from_audio_obj(audio_obj: Any) -> tuple[bytes, int, int]:
    """Decode AudioContent (WAV or raw L16 PCM) into raw PCM bytes, sample_rate, channels."""
    data = getattr(audio_obj, "data", None)
    if data is None and isinstance(audio_obj, dict):
        data = audio_obj.get("data")
    if not data:
        raise RuntimeError("Audio object has empty data.")

    raw_bytes = base64.b64decode(data) if isinstance(data, str) else bytes(data)

    mime = str(
        getattr(audio_obj, "mime_type", None)
        or (audio_obj.get("mime_type") if isinstance(audio_obj, dict) else "")
        or ""
    ).lower()

    if "wav" in mime or raw_bytes[:4] == b"RIFF":
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            return wf.readframes(wf.getnframes()), wf.getframerate(), wf.getnchannels()

    sr = getattr(audio_obj, "sample_rate", None) or (
        audio_obj.get("sample_rate") if isinstance(audio_obj, dict) else None
    )
    ch = getattr(audio_obj, "channels", None) or (
        audio_obj.get("channels") if isinstance(audio_obj, dict) else None
    )
    return raw_bytes, int(sr or 24000), int(ch or 1)


def find_audio_in_interaction(interaction: Any) -> Any | None:
    """Locate audio output on an Interaction object across SDK layouts."""
    out_audio = getattr(interaction, "output_audio", None)
    if out_audio and getattr(out_audio, "data", None):
        return out_audio

    for step in getattr(interaction, "steps", None) or []:
        content = getattr(step, "content", None)
        if not content:
            continue
        items = content if isinstance(content, list) else [content]
        for item in items:
            if getattr(item, "type", None) == "audio" and getattr(item, "data", None):
                return item
    return None


def synthesize_gemini_tts(
    api_key: str,
    acts: list[ActScript],
    out_path: Path,
) -> bool:
    """Synthesize multi-speaker natural podcast audio via Gemini 3.8 Interactions API."""
    primary_tts = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts").strip()
    candidate_models = [primary_tts]
    if "gemini-3.8-flash-lite-tts" not in candidate_models:
        candidate_models.append("gemini-3.8-flash-lite-tts")

    female_voice = os.environ.get("GEMINI_FEMALE_VOICE", "Kore").strip()
    male_voice = os.environ.get("GEMINI_MALE_VOICE", "Alnilam").strip()
    client_tts = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    for tts_model in candidate_models:
        pcm_segments: list[bytes] = []
        sample_rate = 24000
        channels = 1
        model_failed = False

        for idx, act in enumerate(acts):
            content_items = [
                {
                    "type": "text",
                    "text": t.text.strip(),
                    "annotations": [
                        {
                            "type": "speech_metadata",
                            "speaker": t.speaker,
                            "style": (
                                t.style
                                or act.mood_direction
                                or (
                                    "crisp, confident, articulate Korean male announcer"
                                    if t.speaker == "현우"
                                    else "warm, articulate Korean podcast host"
                                )
                            ).strip(),
                        }
                    ],
                }
                for t in act.turns
                if t.text.strip()
            ]
            if not content_items:
                continue

            act_pcm: bytes | None = None
            last_error: Exception | None = None

            for attempt in range(1, 4):
                try:
                    interaction = client_tts.interactions.create(
                        model=tts_model,
                        input=[{"type": "user_input", "content": content_items}],
                        response_format={"type": "audio", "mime_type": "audio/wav"},
                        generation_config={
                            "speech_config": {
                                "speakers": [
                                    {"speaker": "지민", "voice": female_voice, "language": "ko-KR"},
                                    {"speaker": "현우", "voice": male_voice, "language": "ko-KR"},
                                ]
                            }
                        },
                    )

                    audio_obj = find_audio_in_interaction(interaction)
                    if not audio_obj:
                        raise RuntimeError(
                            f"No audio returned (status={getattr(interaction, 'status', None)}, "
                            f"errors={getattr(interaction, 'errors', None)})"
                        )

                    act_pcm, sr, ch = extract_pcm_from_audio_obj(audio_obj)
                    sample_rate = sr
                    channels = ch
                    act_secs = len(act_pcm) / (sample_rate * 2 * channels)
                    print(
                        f"Synthesized Act {idx + 1}/{len(acts)} ({act.title}, "
                        f"model={tts_model}): {act_secs:.1f}s"
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    err_str = str(exc)
                    wait_sec = (
                        25
                        if ("429" in err_str or "503" in err_str or "RESOURCE_EXHAUSTED" in err_str)
                        else 5
                    )
                    print(
                        f"[WARN] Gemini TTS ({tts_model}) Act {idx + 1} attempt {attempt} failed: {exc}",
                        file=sys.stderr,
                    )
                    if attempt < 3:
                        time.sleep(wait_sec)

            if act_pcm is None:
                print(
                    f"[WARN] Gemini TTS ({tts_model}) failed on Act {idx + 1}: {last_error}",
                    file=sys.stderr,
                )
                model_failed = True
                break

            pcm_segments.append(act_pcm)
            if idx < len(acts) - 1:
                time.sleep(5)

        if model_failed or not pcm_segments:
            continue

        pause_pcm = b"\x00" * int(sample_rate * 2 * channels * 0.6)
        merged_pcm = pause_pcm.join(pcm_segments)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        pcm_path = out_path.with_suffix(".pcm")
        pcm_path.write_bytes(merged_pcm)

        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "s16le",
                    "-ar",
                    str(sample_rate),
                    "-ac",
                    str(channels),
                    "-i",
                    str(pcm_path),
                    "-codec:a",
                    "libmp3lame",
                    "-b:a",
                    "128k",
                    str(out_path),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        finally:
            if pcm_path.exists():
                pcm_path.unlink()

        total_secs = int(round(len(merged_pcm) / (sample_rate * 2 * channels)))
        mins, secs = divmod(total_secs, 60)
        print(
            f"TTS Engine: {tts_model} | Output: {out_path.name} | "
            f"{out_path.stat().st_size / 1024:.1f} KB | Duration: {mins:02d}:{secs:02d}"
        )
        return True

    return False


def strip_id3_and_align_frames(data: bytes) -> bytes:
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


async def _edge_synthesize_turn(
    index: int,
    turn: DialogueTurn,
    semaphore: asyncio.Semaphore,
    max_retries: int = 3,
) -> tuple[int, bytes]:
    voice, rate = EDGE_VOICE_MAP.get(turn.speaker, EDGE_VOICE_MAP["지민"])
    last_error: Exception | None = None

    async with semaphore:
        for attempt in range(1, max_retries + 1):
            try:
                communicate = edge_tts.Communicate(turn.text, voice, rate=rate)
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

    raise RuntimeError(f"edge-tts failed turn {index}: {last_error}")


async def synthesize_edge_tts_fallback(acts: list[ActScript], out_path: Path) -> None:
    """Fallback to edge-tts only if Gemini Native TTS fails across all models."""
    print("[WARN] Fallback to edge-tts", file=sys.stderr)
    flat_turns = [t for act in acts for t in act.turns if t.text.strip()]
    semaphore = asyncio.Semaphore(3)
    tasks = [_edge_synthesize_turn(i, turn, semaphore) for i, turn in enumerate(flat_turns)]
    results = await asyncio.gather(*tasks)
    results.sort(key=lambda x: x[0])

    segments = [audio for _, audio in results if audio]
    merged = EDGE_TURN_PAUSE_BYTES.join(segments)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(merged)

    est_seconds = int(round((len(merged) * 8) / 48000))
    mins, secs = divmod(est_seconds, 60)
    print(
        f"TTS Engine: edge-tts (fallback) | Output: {out_path.name} | "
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
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is missing.")

    client = genai.Client(api_key=api_key)
    text_model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

    target_date = get_target_date()
    ics_url = os.environ.get("GCAL_ICS_URL", "").strip()
    webhook_url = os.environ.get("DRIVE_WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("DRIVE_WEBHOOK_SECRET", "").strip()

    print(f"=== Daily Audio Briefing Pipeline ({target_date.isoformat()}) ===")
    calendar_lines = fetch_calendar_events(target_date, ics_url)
    print(f"Calendar events found: {len(calendar_lines)}")

    exams_text, schedule_text, lecture_texts = load_lecture_context(target_date)
    show_notes = extract_briefing_plan(
        client=client,
        model_name=text_model,
        target_date=target_date,
        exams_text=exams_text,
        calendar_lines=calendar_lines,
        schedule_text=schedule_text,
        lecture_texts=lecture_texts,
    )
    acts = generate_act_scripts(
        client=client,
        model_name=text_model,
        target_date=target_date,
        show_notes=show_notes,
    )

    out_path = OUTPUT_DIR / f"{target_date.isoformat()}_아침브리핑.mp3"
    ok = synthesize_gemini_tts(api_key, acts, out_path)
    if not ok:
        asyncio.run(synthesize_edge_tts_fallback(acts, out_path))

    upload_to_drive_webhook(out_path, webhook_url, webhook_secret)
    return 0


if __name__ == "__main__":
    sys.exit(main())
