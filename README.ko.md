# TaemongWay

[English](README.md) | **한국어**

내 서버(또는 PC)에 설치된 AI 코딩 CLI — **Claude Code**(`claude`), **OpenAI Codex**(`codex`), **Google Antigravity**(`agy`, Gemini) — 를 하나의 텔레그램 봇에 연결해, 개인 DM과 포럼 토픽방·공유 그룹방을 독립적인 AI 협업 작업 공간으로 만들어 주는 **독립형 텔레그램 에이전트 게이트웨이**입니다.

설치 마법사 한 번으로 핵심 런타임과 **음성 받아쓰기(`faster-whisper`), 음성 답변(`edge-tts`), 웹 브라우저 자동화(`playwright`)**까지 자동으로 준비됩니다.

### 지원하는 AI 코딩 CLI

아래 3가지 중 **하나만 설치·로그인**돼 있어도 바로 동작합니다. **2개 이상**을 함께 연결하면 방별 모델 전환과 한도 초과 시 자동 전환(Failover)까지 사용할 수 있습니다.

| 엔진 키 | CLI 도구 | 실행되는 AI 모델 |
|---|---|---|
| `claude` | **Claude Code CLI** (`claude`) | Anthropic Claude (`sonnet`, `opus` 등) |
| `codex` | **OpenAI Codex CLI** (`codex`) | OpenAI GPT (`gpt-5` 등) |
| `agy` | **Google Antigravity CLI** (`agy`) | Google Gemini (`gemini-4-neon`, `gemini-4-hydrogen` 등) |

---

## 주요 기능

### 1. 멀티-AI 실행 · 자동 전환
- **방별 모델 전환 & 추론 강도 조절**: 방마다 `/model`·`/reasoning` 또는 `/claude`, `/gpt`, `/gemini`로 엔진·모델과 추론 강도를 독립적으로 설정합니다.
- **한도 초과 자동 전환 (Failover)**: 동기화된 5시간·주간 잔여 한도, 쿨다운, 응답 속도를 기준으로 여유 있는 계정·모델로 자동 전환하며, 지피티·제미나이 오류 이벤트까지 정확히 판별합니다.
- **빠른 일상 응답**: 짧은 인사나 단순 반응은 경량 모델로 즉시 응답해 토큰과 대기 시간을 줄입니다.

### 2. 실시간 대화 · 작업 제어
- **제자리 실시간 스트리밍 & 도구 전용 작업 카드**: 한 메시지 안에서 답변을 부드럽게 갱신(`core/work_card.py`)하고, 실제 도구를 쓸 때만 진행 카드를 띄웁니다(`card_tools_only`).
- **작업 중 즉시 개입**: 작업 도중 추가 수정 지시 반영, `/stop` 중단, "하고 있니?" 같은 상태 확인 즉시 응답, 한글 두벌식 명령어 오타 자동 보정을 지원합니다.
- **백그라운드 병렬 서브에이전트 (`/bg`)**: 1분 이상 걸리는 긴 작업이나 미디어 생성은 백그라운드에서 병렬 실행(최대 6개, GPT 우선·한도 소진 시 제미나이 전환, 첨부 전송 결과 검증)해 메인 대화창을 열어 둡니다.

### 3. 기억 · 맥락 · 방 간 공유
- **토픽별 독립 세션 & 자동 압축**: SQLite(WAL) 대화 기록과 자동 요약 압축을 지원하며, 압축 후에도 최근 대화 원문 보존과 압축 이전 대화 키워드 자동 회상을 제공합니다.
- **방 간 작업 인계 & 개인 노트 검색**: 소유자 그룹의 토픽방끼리 작업 맥락을 공유하고 FTS5 한국어 검색(`core/handoff_store.py`)·TF-IDF 기억 랭킹(`core/memory_rank.py`)·로컬 노트 빠른 조회(`core/vault_notes.py`)를 수행합니다.
- **공유방 최근 단체 대화 자동 인식**: 공유방에서 봇을 부르지 않고 나눈 소유자·참여자·동료 봇의 대화를 상태 잡음만 걸러내어 기록하고, 다음 소유자 턴(이어가기 포함)에 자동으로 주입합니다.

### 4. 공유방 협업 · 동료 봇 연동
- **모든 공유방 공통 기본 협업 권한**: `shared_room_default_work`로 허용된 모든 공유방의 참여자와 동료 봇에게 일관된 기본 작업 권한(방 폴더 작업·명령어 실행·답장 그림/문서 읽기·결과 첨부 전송)을 부여하며, `/grant`·`/grants`로 대상별 권한을 승격하거나 회수할 수 있습니다.
- **호출 전용 모드 (`/callonly`)**: 공유방에서는 직접 부르거나 태그·답장할 때만 응답하고, 나머지 대화는 방 맥락으로 조용히 기억합니다.
- **동료 봇 협업 & 방 정보 조회**: 명시적 `@` 태그 시 다른 봇의 완성된 메시지만 수신하고 무한 핑퐁을 방지(`peer_max_turns`)하며, 현재 채팅방·토픽 이름과 방 프로필 사진을 읽기 전용으로 조회(`core/room_info.py`)합니다.

### 5. 보안 · 권한 · 비밀번호 금고
- **소유자 방 통합 권한 & 비밀 파일 차단**: 소유자 방에서는 3개 엔진이 동일한 권한으로 동작하며, 비밀 파일(인증 열쇠·환경 파일·금고·브라우저 프로필·DB·시스템 계정 파일)과 치명적 파괴 명령만 차단합니다. 첨부는 비밀 파일 제외 전 경로·최대 50MB를 지원합니다.
- **공유방 4영역 파일 접근 정책 (`core/guard.py`)**:
  - **현재 방 작업 폴더**: 읽기·쓰기·수정·명령 실행·첨부 전송 자유
  - **지정 프로젝트 폴더 (`shared_readonly_roots`)**: 읽기·질문 답변 허용, 수정 차단
  - **다른 방 작업 폴더**: 소유자 전용 승인 버튼(1회 승인 또는 해당 방 쌍 단위 항상 허용)
  - **소유자 홈 폴더 · 개인 기억 · 외부 연동 · 봇 관리 명령 · 비밀 파일**: 항상 차단
- **이중 암호화 비밀번호 금고 & 격리 브라우저**: 키링 + 암호화 파일 이중 보관(`core/vault_store.py`)과 허용 주소 잠금 자동 로그인·파일 다운로드를 지원하는 브라우저 브로커(`core/broker.py`)를 제공합니다.

### 6. 파일 · 음성 · 외부 연동 · 운영 자동화
- **파일·음성·미디어·원격 PC 제어**: 문서·사진·코드 첨부 수신(답장 원문 포함), 비동기 내구 첨부 전송(`core/delivery.py`), 로컬 STT/TTS 음성 대화, 선택형 Gmail·Notion·원격 PC 어댑터, 그리고 필요할 때만 윈도우 데스크톱 세션에서 켜져 화면 캡처·UI 트리·마우스/키보드·파일 대화상자·`ego-browser`를 제어하고 유휴 시 자동 종료되는 온디맨드 브리지(`scripts/pc_desktop.py`, `scripts/pc_desktop_bridge.py`)를 지원합니다.
- **무중단 안전 재시작 · 크론 · 웹 대시보드**: 진행 중인 작업과 답장 큐가 끝날 때까지 기다린 뒤 재시작(`scripts/self_restart.sh`, `scripts/restart_guard.py`)하며, 내장 크론 스케줄러(`jobs.json` · 공유방 본인 작업 포함 일일 요약), 비AI 한도 동기화(`core/quota_sync.py`), 외부 패키지 없는 읽기 전용 웹 대시보드(`dashboard.py`)와 금고 관리 도구(`scripts/taemong_vault.py`)를 포함합니다.
- **네트워크 차단 격리 테스트**: `./tests/run.sh`가 `libseccomp`로 네트워크를 차단한 임시 복사본에서 전체 테스트 스위트를 검증합니다.

---

## 아키텍처

```text
텔레그램 수신 (메시지 / 수정 / 답장 첨부 / 음성 / 동료 봇)
   │
   ▼  intake.py (SQLite 영속 큐) · telethon_listener.py · room_info.py
방·권한 라우팅 & 작업 제어
   │  room_access.py (소유자 / 공유방 공통 협업 / 대상별 /grant) · control.py
   ▼
기억 & 컨텍스트 조립
   │  store.py (WAL·압축·비밀 가림) · handoff_store.py (FTS5) · memory_rank.py
   ▼
멀티-AI 실행 & 4영역 보안 가드
   │  relay.py · engines.py · agy_engine.py · subagents.py · guard.py
   ▼
실시간 스트리밍 & 내구 전송
   │  work_card.py (진행 카드·DraftStreamer) · delivery.py · relay_media.py
   ▼
외부 연동 & 운영 자동화
      broker.py · vault_store.py · adapters.py · quota_sync.py · scripts/self_restart.sh
```

---

## 설치 (TaemongWay 설치 마법사)

### 사전 준비
1. **텔레그램 계정 + [@BotFather](https://t.me/BotFather) 봇 토큰** (`/newbot`으로 생성 — 마법사 안에서 바로 열 수 있습니다)
2. **사용할 AI 계정 최소 1개** (ChatGPT/Codex, Claude, Google 중 선택)
3. *(선택 · 24시간 서버 모드)* 우분투 서버 IP와 **SSH 접속 키 파일(`.key`/`.pem`)**

### 윈도우 간편 설치 (추천 · Python 설치 불필요)
1. [GitHub Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest)에서 **`TaemongWay-Setup.exe`** 를 내려받아 더블클릭합니다.
   - 처음 실행 시 *"Windows의 PC 보호"* 창이 뜨면 **`추가 정보` → `실행`** 을 눌러 주세요.
2. **언어 선택**(한국어/English) 후 **내 PC(WSL)** 또는 **24시간 우분투 서버(SSH)** 모드를 고릅니다.
3. 안내에 따라 **AI 설치·로그인 → 봇 토큰 입력·본인 인증 → 저장 및 시작**까지 클릭으로 마칩니다.

### 한 줄 설치 (Ubuntu · WSL Ubuntu)

```bash
curl -fsSL https://raw.githubusercontent.com/Se0taeh0/TaemongWay/main/install.sh | bash
```

### 직접 설치

```bash
git clone https://github.com/Se0taeh0/TaemongWay.git
cd TaemongWay
python3 setup_wizard/wizard.py
```

| 하고 싶은 것 | 실행 방법 |
|---|---|
| 데스크톱 설정 창 열기 (Linux) | `python3 setup_wizard/wizard.py gui` (`python3-tk` 필요) |
| AI 추가·변경, 토큰 갱신, 상태 확인 | `python3 setup_wizard/wizard.py` 다시 실행 |
| 터미널에서 직접 실행 | `python3 setup_wizard/wizard.py start` |
| 그룹·포럼 토픽방 연결 | 그룹방에 봇을 **관리자**로 초대 후 `@봇이름 안녕` 한 번 호출 |

---

## 주요 설정 (`data/routes.json`)

설치 마법사가 `data/routes.json`을 자동 생성합니다.

| 항목 | 설명 |
|---|---|
| `owner_id` / `bot_username` | 본인 텔레그램 숫자 ID / `@`를 뺀 봇 사용자명 |
| `allowed_chats` | 허용할 그룹/슈퍼그룹 chat ID 배열 |
| `mention_only_chats` | 직접 호출·태그·답장할 때만 응답할 공유방 chat ID 배열 |
| `shared_room_default_work` | `true`면 모든 허용 공유방의 참여자·동료 봇에 기본 협업 작업 권한 부여 |
| `shared_readonly_roots` | 공유방 참여자·동료 봇에게 읽기 전용으로 열어 둘 프로젝트 경로 배열 |
| `peer_rooms` / `peer_max_turns` | 동료 봇 목록 및 방별 10분당 봇 간 대화 횟수 상한 (기본 `12`) |
| `default` / `choices` / `rooms` | 기본 엔진·모델, `/model` 선택지, 토픽별 개별 지정 |
| `share_all_topics` / `excluded_share_topics` | 소유자 그룹의 모든 토픽방 간 맥락 공유 및 제외 토픽 지정 |
| `card_tools_only` / `keep_done_card` | 실제 도구 사용 시에만 진행 카드 표시 및 완료 카드 유지 여부 |
| `auto_compact` / `compact_after_tokens` | 토큰 기준 자동 요약 압축 (기본 90k) |
| `agy_skip_permissions` | `true`면 소유자 방·공유방 작업 권한에서 Antigravity(Gemini) 도구·명령 실행 활성화 |
| `daily_shared_rooms` | `true`면 일일 요약 보고에 공유방에서 소유자가 직접 지시·수행한 작업도 포함 (타인 정보 제외) |
| `allow_external` | Gmail · Notion · 격리 브라우저 · SSH 어댑터 활성화 여부 |

---

## 텔레그램 명령어

| 명령어 | 기능 |
|---|---|
| `/model`, `/reasoning` | 현재 방의 AI 엔진·모델 및 추론 강도 변경 |
| `/claude`, `/gpt`, `/gemini` | 현재 방의 AI 즉시 전환 (예: `/claude opus`) |
| `/new` / `/reset` / `/compact` | 새 세션(최근 1시간 유지) / 완전 초기화 / 대화 요약 압축 |
| `/bg` / `/stop` | 백그라운드 하위 작업 현황·중단 / 현재 작업 즉시 중단 |
| `/grant`, `/grants` | 방·대상별 권한 부여·회수 및 목록 조회 (답장 가능) |
| `/share`, `/callonly` | 방 간 맥락 공유 토글 / 호출 전용 모드 토글 |
| `/usage`, `/memory`, `/teach`, `/search` | 사용량·잔여 한도 조회 / 기억·스킬 관리 / 과거 대화 검색 |
| `/gmail`, `/notion`, `/vault`, `/open`, `/click` | 선택형 외부 연동·금고·격리 브라우저 명령 (소유자 전용) |
| `/update`, `/restart` | 최신 코드 업데이트 및 진행 중 작업 완료 후 안전 재시작 |

---

## 격리 테스트 실행

```bash
./tests/run.sh
```

> `libseccomp.so.2`(Ubuntu/Debian 기본 포함)로 네트워크 소켓을 차단한 임시 복사본에서 전체 테스트를 실행합니다.

---

## 프로젝트 구조

```text
TaemongWay/
├── relay.py                     # 메인 게이트웨이 런타임 (폴링, 라우팅, 컨텍스트, 명령 처리)
├── dashboard.py                 # 외부 의존성 없는 읽기 전용 웹 대시보드 (기본 127.0.0.1:8787)
├── install.sh                   # Ubuntu / WSL 한 줄 설치 스크립트
├── jobs.json                    # 내장 크론 예약 작업 설정
├── requirements-optional.txt    # 음성(STT/TTS)·브라우저 선택 패키지 목록
├── core/
│   ├── engines.py               # Claude Code / Codex 실행기 및 오류·한도 판별
│   ├── agy_engine.py            # Antigravity(Gemini) 워밍풀·영속 세션 실행기
│   ├── live_codex.py            # Codex 대화형 실시간 지시(steer) 연결기
│   ├── subagents.py             # 비차단 백그라운드 병렬 서브에이전트 실행기
│   ├── room_access.py           # 소유자·공유방 공통 협업·대상별 권한(/grant)
│   ├── guard.py                 # 소유자/공유방 4영역 파일·명령 보안 가드
│   ├── relay_media.py           # 소유자/공유방 첨부 경로 검증 및 비밀 마스킹
│   ├── intake.py / control.py   # SQLite 영속 수신 큐, 병렬·취소·실시간 지시 제어
│   ├── delivery.py / work_card.py # 체크포인트 내구 전송 큐, 진행 카드·제자리 스트리밍
│   ├── store.py / handoff_store.py / memory_rank.py # WAL 이력, FTS5 방 간 검색, TF-IDF 기억 랭킹
│   ├── tg_client.py / tg_format.py / room_info.py   # 텔레그램 클라이언트, 포맷, 방·토픽 정보 조회
│   ├── telethon_listener.py     # 동료 봇 읽기 전용 수신기 및 방 정보 소켓 서버
│   ├── broker.py / vault_store.py / adapters.py     # 격리 브라우저 브로커, 이중 금고, 외부 어댑터
│   └── scheduler.py / quota_sync.py / quota_view.py # 크론 스케줄러, 비AI 한도 동기화 및 알림
├── scripts/                     # 안전 재시작(self_restart.sh, restart_guard.py), 금고 CLI(taemong_vault.py), 온디맨드 윈도우 PC 제어(pc_desktop*.py), 문구 갱신
├── setup_wizard/                # 대화형 CLI · Linux GUI · Windows(WSL/SSH) 원클릭 설치 마법사
├── tests/                       # 오프라인 seccomp 격리 테스트 스위트 (tests/run.sh)
└── .github/workflows/           # Windows 설치 파일 자동 빌드·릴리스 워크플로
```

---

## 라이선스

[MIT](LICENSE)
