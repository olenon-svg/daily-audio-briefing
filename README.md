# 매일 아침 7시 오디오 브리핑 (클라우드 자동화)

PC가 꺼져 있어도 **GitHub Actions**가 매일 오전 **6시 50분(KST)** 에 깨어나 아래 작업을 자동 수행합니다.

1. Google Calendar 비공개 iCal 주소에서 오늘 일정(반복 일정 포함) 조회
2. `lectures/schedule_meta.json`과 `lectures/texts/`에서 오늘 수업 핵심 강의록 및 시험 D-day 로드
3. Gemini API(`gemini-2.5-flash`)로 **약 10분 분량 2인 대화형 대본** 작성
4. `edge-tts`(`ko-KR-SunHiNeural` + `ko-KR-InJoonNeural`)로 MP3 생성
5. Google Apps Script 웹훅으로 Google Drive **`Daily Audio Briefing`** 폴더에 업로드

---

## 딱 5분 최초 1회 세팅 체크리스트

### 1. GitHub Private 저장소 생성 및 푸시
GitHub에서 새 **Private** 저장소(예: `daily-audio-briefing`)를 만든 뒤, 이 폴더에서 아래 명령을 실행하세요:
```powershell
git remote add origin https://github.com/<본인아이디>/daily-audio-briefing.git
git push -u origin main
```

### 2. Google AI Studio 무료 Gemini API 키 발급
- https://aistudio.google.com/apikey 접속 → **Create API key** → 키 복사

### 3. Google Apps Script 웹훅 1회 배포 (Google Drive 자동 업로드용)
1. https://script.google.com 접속 → **새 프로젝트** 생성
2. 이 프로젝트의 `apps_script/Code.gs` 내용을 그대로 붙여넣고 저장
3. 좌측 **프로젝트 설정(⚙️) → 스크립트 속성 → 스크립트 속성 추가**:
   - 속성: `WEBHOOK_SECRET`
   - 값: 본인만 아는 임의의 비밀번호 문자열(예: 랜덤 영문+숫자 24자)
4. 우측 상단 **배포 → 새 배포 → 유형: 웹 앱**:
   - 다음 사용자 권한으로 실행: **나**
   - 액세스 권한이 있는 사용자: **모든 사용자** (시크릿 토큰으로 보호됨)
   - **배포** 클릭 후 권한 승인 → 생성된 **웹 앱 URL** 복사

### 4. Google Calendar 비공개 iCal 주소 복사
- Google Calendar 웹 → 좌측 내 캘린더 설정 → **캘린더 통합 → iCal 형식의 비공개 주소** 복사

### 5. GitHub Secrets 등록 및 테스트 실행
GitHub 저장소 → **Settings → Secrets and variables → Actions → New repository secret** 에 아래 4개를 등록하세요:
- `GEMINI_API_KEY`: 2단계에서 발급한 키
- `DRIVE_WEBHOOK_URL`: 3단계 웹 앱 URL
- `DRIVE_WEBHOOK_SECRET`: 3단계에서 정한 `WEBHOOK_SECRET` 값
- `GCAL_ICS_URL`: 4단계 iCal 비공개 주소

등록 후 **Actions → Daily Morning Audio Briefing → Run workflow** 를 한 번 눌러 바로 테스트할 수 있습니다.

---

## 강의록이 새로 추가·수정되었을 때 (예: 2차 신장학)
로컬에서 아래 두 줄만 실행하면 새 강의록 텍스트와 시간표가 클라우드에 반영됩니다:
```powershell
uv run python sync_lectures.py
git add lectures/ ; git commit -m "Sync lectures" ; git push
```
