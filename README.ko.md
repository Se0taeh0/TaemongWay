# TaemongWay

[English](README.md) | 한국어

내 서버(또는 PC)에 설치된 AI 코딩 CLI — **Claude Code**(`claude`), **OpenAI Codex**(`codex`), **Google Antigravity**(`agy`, Gemini) — 를 하나의 텔레그램 봇에 연결해, 텔레그램 DM과 포럼 토픽방을 독립적인 AI 작업 공간으로 만들어 주는 **독립형 텔레그램 에이전트 중계 시스템**입니다.

설치 마법사 실행 시 핵심 런타임과 함께 **음성 받아쓰기(`faster-whisper`), 음성 답변(`edge-tts`), 웹 브라우저 자동화(`playwright`)**까지 한 번에 자동 설치됩니다.

### 지원하는 AI 코딩 CLI

아래 3가지 중 **하나만 설치·로그인**되어 있어도 바로 사용할 수 있습니다. **2개 이상**을 함께 로그인해 두면 방별 전환과 한도 초과 시 자동 전환(Failover)까지 동작합니다.

| 엔진 키 | CLI 도구 | 실행되는 AI 모델 |
|---|---|---|
| `claude` | **Claude Code CLI** (`claude`) | Anthropic Claude (`sonnet`, `opus` 등) |
| `codex` | **OpenAI Codex CLI** (`codex`) | OpenAI GPT (`gpt-5` 등) |
| `agy` | **Google Antigravity CLI** (`agy`) | Google Gemini (`gemini-4-neon`, `gemini-4-hydrogen` 등) |

---

## 주요 기능

- **멀티-AI 방별 전환 & 한도 초과 자동 전환 (Failover)**: CLI 1개만 있어도 바로 동작합니다. 2개 이상(또는 A/B 멀티 계정)을 연결해 두면 방마다 `/model`로 엔진을 바꾸고, 한도 초과 시 동기화된 잔여 한도·사용량·쿨다운·응답 속도를 기준으로 여유 있는 대체 모델/계정으로 자동 전환합니다.
- **백그라운드 서브에이전트 (`/bg`)**: 1분 이상 걸리는 긴 작업(코드 수정·조사·미디어 생성 등)은 메인 대화를 막지 않고 백그라운드에서 병렬 실행(최대 1시간, 자동 모델 배정·결과 자동 보고·이미지/영상 자동 첨부)해, 작업 중에도 방에서 계속 대화할 수 있습니다.
- **토픽별 독립 세션 & 작업공간**: 텔레그램 포럼 토픽마다 대화 이력, 기억, 스킬, 선택 모델, 파일 작업 디렉터리(`core/edits.py`)가 완전히 분리되며, 자동 요약 후에도 최근 30분 대화 원문과 예약 보고·서브에이전트 결과가 세션 맥락에 끊김 없이 이어집니다.
- **방 간 기억 검색 & 자동 압축**: SQLite(WAL) 대화 기록 + FTS5 방 간 작업 인계 검색(`core/handoff_store.py`) + 한국어 조사·유사도 기반 TF-IDF 기억 랭킹(`core/memory_rank.py`) + 지정 턴 수 도달 시 자동 요약 압축.
- **권한 & 손님방 격리**:
  - 오너 개인방과 공용/손님방(`guest_chat`)의 권한과 컨텍스트를 엄격히 분리합니다.
  - 3개 엔진 공통 권한 정책(`_native_access`)과 허용 문법 기반 명령 가드(`core/guard.py`)를 적용합니다.
  - 손님방은 읽기 전용 샌드박스로 격리되어 오너의 개인 파일·기억·비밀키가 유출되지 않습니다.
- **실시간 UX & 내구 답장 큐**:
  - 구조화된 진행 카드와 비동기 실시간 스트리밍(`core/work_card.py`), 텔레그램 429 제한 자동 백오프.
  - 메시지 단위 체크포인트가 있는 내구 답장 큐(`core/delivery.py`)와 메시지 수정/취소 제어(`core/control.py`).
- **무중단 자체 재시작 & 크론 자동화**:
  - 실행 중인 작업과 답장 큐가 모두 끝난 뒤 안전하게 재시작하는 드레인 가드(`scripts/self_restart.sh`, `scripts/restart_guard.py`).
  - 내장 크론 스케줄러(`jobs.json`) 및 AI 호출 없는 사용량 동기화(`core/quota_sync.py`).
- **네트워크 차단 격리 테스트**: `tests/run.sh`가 `libseccomp`로 네트워크 소켓을 차단한 임시 복사본에서 전체 테스트 스위트를 실행합니다.

---

## 전체 아키텍처

```text
텔레그램 수신 (메시지 / 수정 / 파일 / 음성)
   │
   ▼  intake.py (SQLite 영속 큐) + 선택 faster-whisper 로컬 STT
방·권한 라우팅 & 작업 제어
   │  control.py (오너 토픽방 / 공용방 / 손님방, 취소·병렬 처리)
   ▼
기억 & 컨텍스트 조립
   │  store.py (WAL 기록·요약·중복제거) + handoff_store.py (FTS5) + memory_rank.py
   ▼
멀티-AI 실행 & 보안 가드
   │  relay.py (Claude / Codex / AGY, 워밍풀·자동압축·Failover) + guard.py
   ▼
실시간 스트리밍 & 내구 전송
   │  work_card.py (진행 카드·DraftStreamer) + delivery.py (체크포인트 재전송)
   ▼
백그라운드 운영 자동화
      quota_sync.py (/usage) · jobs.json (크론) · scripts/self_restart.sh (안전 재시작)
```

---

## 사전 준비

1. **텔레그램 계정 + [@BotFather](https://t.me/BotFather) 봇 토큰** (`/newbot`으로 생성 — 설치 마법사 안의 `봇파더 열기` 버튼으로 바로 열 수 있습니다)
2. **사용할 AI 계정 최소 1개** (ChatGPT/Codex, Claude, Google 중 선택 — AI 프로그램 설치와 로그인 모두 마법사 안에서 진행합니다)
3. *(선택 · 24시간 서버 모드 사용 시)* 우분투 서버 주소(IP)와 **SSH 접속 키 파일(`.key`/`.pem`)**

---

## 설치 (TaemongWay 설치 마법사)

### 윈도우 간편 설치 (추천 · Python 설치 불필요)

1. [GitHub Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest)에서 **`TaemongWay-Setup.exe`** 파일을 내려받아 더블클릭합니다.
   - 처음 실행 시 *"Windows의 PC 보호"* 파란 경고창이 뜨면 **`추가 정보` → `실행`**을 눌러 주세요.
2. **언어 선택**(한국어/English) 후 실행 방식을 고릅니다.
   - **내 PC에서만 사용하기**: 윈도우 PC에서 바로 사용 (필요한 실행 환경과 음성·브라우저 기능 자동 설치)
   - **24시간 서버에 설치하기**: 우분투 서버 IP와 접속 키(`.key`/`.pem`)를 선택해 원격으로 자동 설치
3. 마법사 안내를 따라 **AI 설치·로그인 → 봇 토큰 입력·본인 인증 → 저장 및 시작**까지 클릭으로 마칩니다.

### 한 줄 설치 (Ubuntu · WSL Ubuntu)

아무것도 설치되지 않은 Ubuntu에서도 아래 한 줄이면 됩니다. 기본 패키지를 설치하고 프로젝트를 `~/TaemongWay`에 받은 뒤, 화면이 있으면 설정 창을 엽니다.

```bash
curl -fsSL https://raw.githubusercontent.com/Se0taeh0/TaemongWay/main/install.sh | bash
```

### 직접 설치

```bash
git clone https://github.com/Se0taeh0/TaemongWay.git
cd TaemongWay
python3 setup_wizard/wizard.py
```

화면 안내를 따라가면 됩니다.

1. **AI 선택과 로그인**: 설치된 CLI를 찾아 사용할 AI와 모델을 고릅니다.
2. **텔레그램 연결**: 봇 토큰을 넣고, 화면에 나온 일회용 코드를 봇에게 보내 본인 인증을 합니다. 숫자 ID를 직접 찾을 필요가 없습니다.
3. **확인과 저장**: 설정은 `data/`에 본인만 읽을 수 있게 저장됩니다.
4. **연결 테스트와 실행**: 바로 실행하거나, 로그인할 때 자동으로 시작되게 등록합니다(`systemd --user`).

끝나면 봇과의 개인 채팅에 "안녕"을 보내 답장이 오는지 확인하세요.

### 창으로 설치하기

| 환경 | 실행 방법 |
|---|---|
| Linux 데스크톱 | `python3 setup_wizard/wizard.py gui` (Tkinter 필요: `sudo apt install python3-tk`) |
| 윈도우 + WSL | 프로젝트를 WSL 홈 폴더에 받은 뒤, 윈도우용 Python으로 `\\wsl.localhost\Ubuntu\home\<사용자>\TaemongWay\setup_wizard\wizard_windows.py` 실행 |
| 윈도우 (더블클릭) | [Releases](https://github.com/Se0taeh0/TaemongWay/releases/latest)에서 **`TaemongWay-Setup.exe`** 실행 → 언어 선택 → 내 PC(WSL) 또는 24시간 우분투 서버(SSH) 원클릭 설치 |

### 설치한 뒤

| 하고 싶은 것 | 방법 |
|---|---|
| AI 추가·변경, 토큰 갱신, 상태 확인, 자동 시작 해제 | `python3 setup_wizard/wizard.py`를 다시 실행 |
| 터미널에서 직접 실행 | `python3 setup_wizard/wizard.py start` |
| 그룹·토픽방에서 사용 | 텔레그램 그룹방(토픽 활성화)에 봇을 **관리자**로 초대한 뒤, `@봇이름 안녕`처럼 한 번만 부르면 자동 연결되고 모든 토픽방이 최근 대화 맥락을 자동 공유합니다 |

---

## 주요 설정 (`data/routes.json`)

설치 마법사가 `data/routes.json`을 자동 생성합니다. 수동으로 조정할 수 있는 주요 항목:

| 항목 | 설명 |
|---|---|
| `owner_id` | 본인 텔레그램 숫자 ID (개인방 전체 제어 권한) |
| `bot_username` | `@`를 뺀 봇 사용자명 |
| `allowed_chats` | 허용할 그룹/슈퍼그룹 chat ID 배열 |
| `guest_chat` | 손님방/공용방 chat ID (읽기 전용 격리, 미사용 시 `0`) |
| `wake_words` | 공용방에서 봇을 부르는 호출어 목록 (예: `["relay"]`) |
| `default` | 기본 엔진·모델 (`{"engine": "claude", "model": "sonnet"}`) |
| `choices` | `/model` 명령으로 선택 가능한 엔진·모델 목록 |
| `rooms` | 토픽별 개별 모델 지정 및 방 이름 설정 |
| `share_all_topics` | `true`면 새로 만든 방까지 소유자 그룹의 모든 주제방이 최근 질문과 답을 공유 (손님방 제외) |
| `share_rooms` | `share_all_topics`를 끈 경우 공유할 방 목록 (`["<chat_id>:<topic_id>"]`) |
| `excluded_share_topics` | 공유에서 뺄 주제방 번호 (`["<topic_id>"]`) |
| `switch_history_chars` | 모델을 바꿀 때 넘길 대화 글자 수 (최대 40000, `0`이면 끔) |
| `reply_style` | 개인방 답변 말투·형식 커스텀 지침 (선택) |
| `max_task_tokens` | 메시지 하나를 처리하며 쓸 수 있는 토큰 한도. 다시 읽은 캐시는 10분의 1로 계산하고, 넘으면 중단 (`0`이면 끔) |
| `auto_compact` / `compact_after_turns` | 일정 턴 수마다 자동 요약 및 세션 압축 |
| `allow_external` | Gmail · Notion · 브라우저 · SSH 어댑터 활성화 여부 |

---

## 텔레그램 명령어

| 명령어 | 기능 |
|---|---|
| `/model` | 현재 방의 AI 엔진/모델 변경 |
| `/new` / `/reset` | 현재 방 세션 초기화 (모델·추론 강도·남은 한도 표시) |
| `/compact` | 현재 대화 요약 및 컨텍스트 압축 |
| `/claude`, `/gpt`, `/gemini` | 이 방의 AI를 바로 전환 (예: `/claude opus`) |
| `/usage` | 총 토큰 사용량 및 연동 프로바이더 잔여 한도 조회 |
| `/memory` | 저장된 기억 조회 (소유자의 모든 방 공유) |
| `/teach` / `/erase` | 공용 스킬 저장("앞으로 ~해"처럼 말로 해도 저장) / 현재 방의 로컬 이력 삭제 |
| `/common` | 방 간 공유 컨텍스트 조회 및 설정 |
| `/search` | 방 이력 및 공유 인계 기록 검색 |
| `/gmail` / `/notion` / `/vault` | 선택형 외부 검색 어댑터 (오너 전용, `allow_external: true` 필요) |
| `/open` / `/click` | 선택형 격리 브라우저 브로커 명령 |
| `/restart` | 진행 중 작업 완료 후 안전 재시작 |

토큰 사용량은 모델과 작업, 시작 문맥을 동일하게 맞춰 비교합니다. 입력과 출력 토큰 합계를 사용량이 기록된 요청 수로 나누고, 캐시 읽기 수가 제공되면 별도로 표시합니다. 코드 규모만으로 실행 시 절감률을 판단할 수 없습니다.

---

## 격리 테스트 실행

네트워크를 차단한 임시 복사본 환경에서 전체 테스트를 실행합니다:

```bash
./tests/run.sh
```

> 참고: `tests/run.sh`는 `libseccomp.so.2`(Ubuntu/Debian 기본 포함)를 사용합니다.

---

## 폴더 구조

| 경로 | 역할 |
|---|---|
| `relay.py` | 메인 런타임 (폴링, 라우팅, 멀티-AI 실행, 캐시, 자동 압축) |
| `core/intake.py` / `core/control.py` | 영속 수신 큐, 방 병렬 제어, 취소 관리 |
| `core/store.py` / `core/handoff_store.py` / `core/memory_rank.py` | SQLite 기록, FTS5 방 간 인계 검색, TF-IDF 기억 랭킹 |
| `core/work_card.py` / `core/delivery.py` | 진행 카드, 비동기 스트리밍, 체크포인트 답장 큐 |
| `core/guard.py` / `core/edits.py` / `core/broker.py` | 명령어 보안 가드, 방별 작업공간, 격리 브라우저 브로커 |
| `core/adapters.py` / `core/quota_sync.py` / `core/lane_rank.py` | 외부 어댑터, 비AI 한도 동기화, Failover 모델 랭킹 |
| `core/recovery.py` / `scripts/` | 재시작 복구 알림, 드레인 보호 재시작(`self_restart.sh`, `restart_guard.py`), 문구 갱신 |
| `setup_wizard/` | 원클릭 설치 마법사: 언어 선택, 내 PC(WSL)·24시간 서버(SSH) 설치, AI 로그인, 텔레그램 연결 |
| `install.sh` | 우분투 한 줄 설치 스크립트 |
| `tests/` | 네트워크 차단 격리 테스트 스위트 및 실행기(`tests/run.sh`) |

---

## 라이선스

[MIT](LICENSE)

