#!/usr/bin/env bash
# One-line installer for Ubuntu / WSL Ubuntu:
#   curl -fsSL https://raw.githubusercontent.com/Se0taeh0/TaemongWay/main/install.sh | bash
# Installs base packages, downloads TaemongWay, then opens the setup wizard
# (a window when a desktop is available, otherwise the terminal wizard).
set -euo pipefail

REPO="${TAEMONG_REPO:-https://github.com/Se0taeh0/TaemongWay.git}"
DIR="${TAEMONG_DIR:-$HOME/TaemongWay}"

echo "=== TaemongWay 설치 ==="

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Ubuntu(또는 WSL Ubuntu)에서 실행해 줘." >&2
  exit 1
fi

need=()
for pkg in git curl ca-certificates xz-utils ffmpeg python3 python3-venv python3-tk; do
  dpkg -s "$pkg" >/dev/null 2>&1 || need+=("$pkg")
done
if [ "${#need[@]}" -gt 0 ]; then
  echo "기본 패키지 설치: ${need[*]} (sudo 비밀번호를 물어볼 수 있어)"
  sudo apt-get update -y
  sudo apt-get install -y "${need[@]}"
fi

if [ -d "$DIR/.git" ]; then
  echo "기존 폴더 업데이트: $DIR"
  git -C "$DIR" pull --ff-only
else
  echo "내려받는 중: $DIR"
  git clone --depth 1 "$REPO" "$DIR"
fi

echo "음성·브라우저 기능 패키지 설치 중… (처음에는 몇 분 걸릴 수 있습니다)"
if [ ! -x "$DIR/.venv/bin/python3" ]; then
  python3 -m venv "$DIR/.venv"
fi
"$DIR/.venv/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
"$DIR/.venv/bin/pip" install -r "$DIR/requirements-optional.txt" || true
"$DIR/.venv/bin/playwright" install chromium || true
if [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; then
  sudo "$DIR/.venv/bin/playwright" install-deps chromium >/dev/null 2>&1 || true
fi

case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) export PATH="$HOME/.local/bin:$PATH"
     grep -qs 'HOME/.local/bin' "$HOME/.bashrc" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.bashrc" ;;
esac

cd "$DIR"
mode=""
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && python3 -c "import tkinter; tkinter.Tk().destroy()" >/dev/null 2>&1; then
  mode="gui"
  echo "설정 창을 열게. 로그인이 필요하면 이 터미널에 안내가 나와."
else
  echo "화면을 찾지 못해서 터미널에서 설정할게."
fi
# curl | bash leaves stdin on the pipe; give the wizard the real terminal.
if [ -r /dev/tty ]; then
  exec python3 setup_wizard/wizard.py $mode </dev/tty
fi
exec python3 setup_wizard/wizard.py $mode
