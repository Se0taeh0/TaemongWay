"""Double-click TaemongWay Launcher: Language -> PC-only (WSL) or 24/7 Ubuntu Server (SSH).

Build on Windows:
  py -m PyInstaller --onefile --windowed --name TaemongWaySetup setup_wizard/windows_setup.py
"""
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

if not getattr(sys, 'frozen', False):
    sys.path[:0] = [str(Path(__file__).resolve().parent)]

import wizard_remote as remote

APP_NAME = 'TaemongWay'
REPO = os.environ.get('TAEMONG_REPO', 'https://github.com/Se0taeh0/TaemongWay.git')
PACKAGES = 'git curl ca-certificates xz-utils ffmpeg python3 python3-venv python3-tk'
HIDE = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

WHITE = '#ffffff'
FOOT = '#f0f0f0'
LINE = '#d0d7de'
INK = '#111111'
MUTED = '#4b5563'
BLUE = '#0067b8'
BLUE_SOFT = '#eef6fc'
GREEN = '#15803d'
GREEN_BG = '#f0fdf4'
RED = '#b91c1c'
RED_BG = '#fef2f2'


def run(args, timeout=1800, stdin=None):
    kwargs = {'input': stdin, 'capture_output': True, 'timeout': timeout}
    if HIDE:
        kwargs['creationflags'] = HIDE
    return subprocess.run(args, **kwargs)


def text(raw):
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff') or raw[1:2] == b'\x00':
        return raw.decode('utf-16-le', 'ignore').replace('\ufeff', '')
    return raw.decode('utf-8', 'ignore')


def ubuntu():
    try:
        out = run(['wsl.exe', '-l', '-q'], 60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    names = [n.strip() for n in text(out.stdout).splitlines() if n.strip()]
    return next((n for n in names if n.lower().startswith('ubuntu')), None)


def sh(distro, script, root=False, timeout=1800):
    args = ['wsl.exe', '-d', distro] + (['-u', 'root'] if root else []) + ['--', 'bash', '-s']
    res = run(args, timeout, script.replace('\r', '').encode())
    return res.returncode, text(res.stdout + res.stderr).strip()


def install_windows_autostart(distro):
    """Register a silent Windows Startup launcher so WSL wakes up on PC reboot."""
    if sys.platform != 'win32' or not distro or not re.fullmatch(r'[A-Za-z0-9._-]+', distro):
        return False
    appdata = os.environ.get('APPDATA')
    if not appdata:
        return False
    startup = Path(appdata) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup'
    if not startup.is_dir():
        return False
    vbs = startup / 'TaemongWay-Autostart.vbs'
    content = (
        "' Wake WSL Ubuntu silently on Windows login so TaemongWay starts automatically.\r\n"
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'sh.Run "wsl.exe -d {distro} -- true", 0, False\r\n'
    )
    try:
        vbs.write_text(content, encoding='utf-8')
        return True
    except OSError:
        return False


def _pick_font(root):
    families = set(tkfont.families(root))
    return next((f for f in ('Malgun Gothic', '맑은 고딕', 'Noto Sans CJK KR', 'NanumGothic') if f in families), 'Arial')


class Setup:
    """Classic white-canvas TaemongWay installer: Language -> PC / 24h Server -> Wizard."""

    def __init__(self, root, language='한국어'):
        self.root = root
        self.font = _pick_font(root)
        self.language = tk.StringVar(root, value=language)
        root.title(APP_NAME)
        root.configure(bg=WHITE)
        self.container = tk.Frame(root, bg=WHITE)
        self.container.pack(fill='both', expand=True)
        self.server_vars = {
            'host': tk.StringVar(root, value=''),
            'user': tk.StringVar(root, value='ubuntu'),
            'port': tk.StringVar(root, value='22'),
            'key_path': tk.StringVar(root, value=''),
        }
        self.mode_var = tk.StringVar(root, value='pc')
        self.show_language()

    def _en(self):
        return self.language.get() == 'English'

    def _t(self, ko, en):
        return en if self._en() else ko

    def _clear(self):
        for w in self.container.winfo_children():
            w.destroy()

    def _footer(self):
        foot = tk.Frame(self.container, bg=FOOT, height=54)
        foot.pack(side='bottom', fill='x')
        foot.pack_propagate(False)
        tk.Frame(foot, height=1, bg='#aeaeae').pack(fill='x')
        return foot

    def _foot_btn(self, foot, label, cmd, *, main=False, side='right', enabled=True):
        edge = tk.Frame(foot, bg=BLUE if main else '#adadad')
        edge.pack(side=side, padx=(14, 0) if side == 'left' else (0, 12 if not main else 8), pady=11)
        b = tk.Button(
            edge, text=label, command=cmd, relief='flat', bd=0, padx=6, pady=0,
            fg=INK, bg='#e1e1e1', activebackground='#cee6fa', activeforeground=INK,
            font=(self.font, -13), highlightthickness=0, cursor='hand2',
            state='normal' if enabled else 'disabled',
        )
        b.pack(padx=2 if main else 1, pady=2 if main else 1, fill='both', expand=True)
        edge.configure(width=104 if main else 94, height=28)
        edge.pack_propagate(False)
        return b

    def _inline_btn(self, parent, label, cmd):
        return tk.Button(
            parent, text=label, command=cmd, relief='flat', bd=0,
            bg='#e8eef5', fg=INK, activebackground='#d8e6f5', activeforeground=INK,
            font=(self.font, -12), padx=12, pady=5, cursor='hand2',
            highlightthickness=1, highlightbackground=LINE,
        )

    # ---------------- Screen 0: Language Selection ----------------
    def show_language(self):
        from wizard_gui import emblem
        self._clear()
        self.root.title(APP_NAME)
        self.root.minsize(560, 310)
        self.root.geometry('560x310')

        foot = self._footer()
        self._lang_cancel = self._foot_btn(foot, self._t('취소', 'Cancel'), self.root.destroy)
        self._lang_next = self._foot_btn(foot, self._t('다음(N) >', 'Next >'), self.show_mode_picker, main=True)
        self._lang_back = self._foot_btn(foot, self._t('< 이전(B)', '< Back'), lambda: None, enabled=False)

        art = tk.Canvas(self.container, width=130, height=132, bg=WHITE, highlightthickness=0)
        art.place(x=24, rely=.42, anchor='w')
        emblem(art)

        body = tk.Frame(self.container, bg=WHITE)
        body.pack(fill='both', expand=True, padx=(176, 28), pady=28)
        tk.Label(body, text=APP_NAME, bg=WHITE, fg=BLUE, font=(self.font, -12, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text='언어 선택 / Select Language', bg=WHITE, fg=INK, font=(self.font, -18, 'bold'), anchor='w').pack(fill='x', pady=(2, 8))
        tk.Label(
            body,
            text='설치 마법사에서 사용할 언어를 선택해 주세요.\nSelect a language for the setup wizard.',
            bg=WHITE, fg=MUTED, font=(self.font, -12), justify='left', anchor='w',
        ).pack(fill='x', pady=(0, 14))

        picker = ttk.Combobox(body, values=('한국어', 'English'), state='readonly', textvariable=self.language, font=(self.font, -13))
        picker.pack(fill='x', ipady=4)

        def on_lang(_=None):
            self._lang_next.config(text=self._t('다음(N) >', 'Next >'))
            self._lang_back.config(text=self._t('< 이전(B)', '< Back'))
            self._lang_cancel.config(text=self._t('취소', 'Cancel'))

        picker.bind('<<ComboboxSelected>>', on_lang)
        picker.focus_set()

    # ---------------- Screen 1: Mode Selection ----------------
    def show_mode_picker(self):
        from wizard_gui import emblem
        self._clear()
        self.root.title(self._t(f'{APP_NAME} 설치 마법사', f'{APP_NAME} Setup Wizard'))
        self.root.minsize(640, 470)
        self.root.geometry('660x480')

        foot = self._footer()
        self._foot_btn(foot, self._t('취소', 'Cancel'), self.root.destroy)
        self._foot_btn(foot, self._t('다음(N) >', 'Next >'), self._proceed_mode, main=True)
        self._foot_btn(foot, self._t('< 이전(B)', '< Back'), self.show_language)
        tk.Label(
            foot, text=self._t('준비물 : 텔레그램 @BotFather 토큰', 'Required: Telegram @BotFather token'),
            bg=FOOT, fg=MUTED, font=(self.font, -11),
        ).pack(side='left', padx=14)

        art = tk.Canvas(self.container, width=130, height=132, bg=WHITE, highlightthickness=0)
        art.place(x=24, rely=.42, anchor='w')
        emblem(art)

        body = tk.Frame(self.container, bg=WHITE)
        body.pack(fill='both', expand=True, padx=(176, 28), pady=24)

        tk.Label(body, text=APP_NAME, bg=WHITE, fg=BLUE, font=(self.font, -12, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text=self._t(f'{APP_NAME} 설치 마법사', f'{APP_NAME} Setup Wizard'), bg=WHITE, fg=INK, font=(self.font, -20, 'bold'), anchor='w').pack(fill='x', pady=(2, 6))
        tk.Label(
            body,
            text=self._t(
                '어디에 설치할지 선택하신 뒤 [다음(N) >]을 눌러 주세요.\n봇 토큰만 준비하시면 나머지는 버튼으로 진행됩니다.',
                'Choose where to install and click Next.\nWith your bot token ready, the rest takes just a few clicks.',
            ),
            bg=WHITE, fg=MUTED, font=(self.font, -12), justify='left', anchor='w',
        ).pack(fill='x', pady=(0, 16))

        self._mode_cards = {}
        self._mode_option(
            body, 'pc',
            badge=self._t('PC 전용', 'PC Only'), badge_bg=BLUE_SOFT, badge_fg=BLUE,
            title=self._t('내 PC에서만 사용하기', 'Run on this PC only'),
            desc=self._t(
                '현재 컴퓨터에 설치합니다. PC가 켜져 있을 때만 봇이 작동합니다.\n(필요한 실행 환경 자동 설치)',
                'Installs on this computer. Works while your PC is turned on.\n(Prepares required runtime automatically)',
            ),
        )
        self._mode_option(
            body, 'server',
            badge=self._t('24시간 추천', '24/7 Recommended'), badge_bg=GREEN_BG, badge_fg=GREEN,
            title=self._t('24시간 서버에 설치하기', 'Install on a 24/7 Ubuntu server'),
            desc=self._t(
                '오라클 무료 서버 같은 외부 우분투 서버에 원격으로 설치합니다.\n내 PC를 꺼 두어도 24시간 계속 작동합니다.',
                'Installs remotely on an Ubuntu server via SSH.\nRuns 24/7 even when your PC is off.',
            ),
        )
        self._refresh_mode_cards()

    def _mode_option(self, parent, value, *, badge, badge_bg, badge_fg, title, desc):
        card = tk.Frame(parent, bg=WHITE, highlightthickness=2, highlightbackground=LINE, highlightcolor=LINE, cursor='hand2')
        card.pack(fill='x', pady=(0, 12))
        inner = tk.Frame(card, bg=WHITE, cursor='hand2')
        inner.pack(fill='x', padx=14, pady=12)

        top = tk.Frame(inner, bg=WHITE, cursor='hand2')
        top.pack(fill='x')
        rb = tk.Radiobutton(
            top, variable=self.mode_var, value=value, bg=WHITE, activebackground=WHITE,
            highlightthickness=0, command=self._refresh_mode_cards, cursor='hand2',
        )
        rb.pack(side='left')
        b_lbl = tk.Label(top, text=f' {badge} ', bg=badge_bg, fg=badge_fg, font=(self.font, -11, 'bold'), padx=5, pady=1, cursor='hand2')
        b_lbl.pack(side='left', padx=(2, 6))
        t_lbl = tk.Label(top, text=title, bg=WHITE, fg=INK, font=(self.font, -14, 'bold'), cursor='hand2')
        t_lbl.pack(side='left')

        d_lbl = tk.Label(inner, text=desc, bg=WHITE, fg=MUTED, font=(self.font, -12), justify='left', anchor='w', cursor='hand2')
        d_lbl.pack(fill='x', padx=(26, 0), pady=(5, 0))

        def pick(_=None):
            self.mode_var.set(value)
            self._refresh_mode_cards()

        for w in (card, inner, top, b_lbl, t_lbl, d_lbl):
            w.bind('<Button-1>', pick)
        self._mode_cards[value] = (card, inner, top, rb, t_lbl, d_lbl)

    def _refresh_mode_cards(self):
        cur = self.mode_var.get()
        for val, (card, inner, top, rb, t_lbl, d_lbl) in self._mode_cards.items():
            active = val == cur
            bg = BLUE_SOFT if active else WHITE
            border = BLUE if active else LINE
            card.configure(bg=bg, highlightbackground=border, highlightcolor=border)
            for w in (inner, top, rb, t_lbl, d_lbl):
                w.configure(bg=bg)
            rb.configure(activebackground=bg)

    def _proceed_mode(self):
        if self.mode_var.get() == 'server':
            self.show_server_form()
        else:
            self.start_pc_install()

    # ---------------- PC-only (WSL / Local Linux) ----------------
    def start_pc_install(self):
        if sys.platform != 'win32':
            self._open_local_wizard()
            return
        self._show_progress(self._t(f'{APP_NAME} 내 PC 설치 준비', f'Preparing {APP_NAME} on this PC'), [
            self._t('우분투(WSL) 환경 확인', 'Checking WSL Ubuntu'),
            self._t('필수 프로그램 설치', 'Installing required packages'),
            self._t(f'{APP_NAME} 최신 코드 내려받기', f'Downloading {APP_NAME}'),
            self._t('음성·브라우저 확장 기능 설치', 'Installing voice & browser packages'),
        ])
        Thread(target=self._prepare_pc, daemon=True).start()

    def _open_local_wizard(self):
        from wizard_bridge import WizardBridge
        from wizard_gui import Window
        self.container.destroy()
        self.root.geometry('')
        Window(self.root, WizardBridge(), language=self.language.get(),
               target_label=self._t('내 PC (우분투)', 'This PC (Ubuntu)'), skip_language=True)

    def _show_progress(self, title, steps):
        self._clear()
        foot = self._footer()
        self._foot_btn(foot, self._t('취소', 'Cancel'), self.root.destroy)

        body = tk.Frame(self.container, bg=WHITE)
        body.pack(fill='both', expand=True, padx=28, pady=20)
        tk.Label(body, text=self._t('설치 준비', 'Preparing'), bg=WHITE, fg=BLUE, font=(self.font, -12, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text=title, bg=WHITE, fg=INK, font=(self.font, -18, 'bold'), anchor='w').pack(fill='x', pady=(2, 8))
        tk.Frame(body, height=2, bg=BLUE).pack(fill='x', pady=(0, 14))

        self._step_labels = []
        for idx, text_item in enumerate(steps, 1):
            row = tk.Frame(body, bg=WHITE)
            row.pack(fill='x', pady=8)
            dot = tk.Label(row, text='○', bg=WHITE, fg=MUTED, font=(self.font, -14, 'bold'), width=2)
            dot.pack(side='left')
            lbl = tk.Label(row, text=f'{idx}. {text_item}', bg=WHITE, fg=MUTED, font=(self.font, -13), anchor='w')
            lbl.pack(side='left', fill='x', expand=True)
            self._step_labels.append((dot, lbl))

        self._status_lbl = tk.Label(body, text=self._t('준비 중입니다…', 'Preparing…'), bg=WHITE, fg=BLUE, font=(self.font, -13, 'bold'), anchor='w')
        self._status_lbl.pack(fill='x', pady=(18, 6))
        self._bar = ttk.Progressbar(body, mode='indeterminate')
        self._bar.pack(fill='x')
        self._bar.start(14)

    def _set_step(self, active_idx, message):
        def _apply():
            if hasattr(self, '_status_lbl') and self._status_lbl.winfo_exists():
                self._status_lbl.config(text=message)
            for i, (dot, lbl) in enumerate(getattr(self, '_step_labels', []), 1):
                if not dot.winfo_exists():
                    continue
                if i < active_idx:
                    dot.config(text='✓', fg=GREEN)
                    lbl.config(fg=INK, font=(self.font, -13))
                elif i == active_idx:
                    dot.config(text='●', fg=BLUE)
                    lbl.config(fg=BLUE, font=(self.font, -13, 'bold'))
                else:
                    dot.config(text='○', fg=MUTED)
                    lbl.config(fg=MUTED, font=(self.font, -13))
        self.root.after(0, _apply)

    def _fail_back(self, title, msg, retry_cmd):
        def _show():
            if hasattr(self, '_bar') and self._bar.winfo_exists():
                self._bar.stop()
            messagebox.showerror(title, msg)
            retry_cmd()
        self.root.after(0, _show)

    def _prepare_pc(self):
        self._set_step(1, self._t('우분투(WSL) 환경을 확인하고 있습니다…', 'Checking WSL Ubuntu…'))
        distro = ubuntu()
        if not distro:
            self.root.after(0, self.offer_wsl)
            return
        ucode, uout = sh(distro, 'id -u', timeout=30)
        if ucode != 0 or uout.strip() == '0':
            return self._fail_back(
                f'{APP_NAME} 설치',
                self._t(
                    '우분투(WSL)의 기본 사용자 계정이 아직 만들어지지 않았습니다.\n\n'
                    '시작 메뉴에서 "Ubuntu" 앱을 한 번 열어 아이디와 비밀번호를 설정하신 뒤,\n'
                    '이 설치 프로그램을 다시 실행해 주세요.',
                    'Ubuntu (WSL) user setup is not complete yet.\n\n'
                    'Open the "Ubuntu" app from Start once to create your username and password,\n'
                    'then run this installer again.',
                ),
                self.show_mode_picker,
            )
        install_windows_autostart(distro)
        self._set_step(2, self._t('우분투 기본 프로그램을 설치하고 있습니다… (처음에는 1~2분 소요됩니다)', 'Installing base Ubuntu packages…'))
        code, out = sh(distro, f'dpkg -s {PACKAGES} >/dev/null 2>&1 || '
                               f'(apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y {PACKAGES})',
                       root=True)
        if code:
            return self._fail_back(f'{APP_NAME} 설치', '우분투 패키지 설치에 실패했습니다.\n\n' + out[-700:], self.show_mode_picker)
        self._set_step(3, self._t(f'{APP_NAME} 최신 코드를 내려받고 있습니다…', f'Downloading {APP_NAME}…'))
        code, out = sh(distro, 'H=$(getent passwd "$(id -un)" | cut -d: -f6); export HOME="$H"; cd "$H"; '
                               f'UPDATED=0; if [ -d "$H/TaemongWay/.git" ]; then git -C "$H/TaemongWay" pull --ff-only && UPDATED=1; '
                               f'else git clone --depth 1 {REPO} "$H/TaemongWay"; fi; '
                               'grep -qs "HOME/.local/bin" "$H/.bashrc" || echo \'export PATH="$HOME/.local/bin:$PATH"\' >> "$H/.bashrc"; '
                               'if [ "$UPDATED" = "1" ] && systemctl --user is-active --quiet taemong-relay.service 2>/dev/null; then '
                               'systemctl --user restart taemong-relay.service 2>/dev/null || true; fi; '
                               'echo "HOME=$H"')
        home = next((l[5:] for l in out.splitlines() if l.startswith('HOME=/')), '')
        if code or not home:
            return self._fail_back(f'{APP_NAME} 설치', '코드를 내려받지 못했습니다.\n\n' + out[-700:], self.show_mode_picker)
        self._set_step(4, self._t('음성·브라우저 패키지를 설치하고 있습니다… (1~3분 소요, 멈춘 것이 아닙니다)', 'Installing voice & browser packages… (1-3 min)'))
        sh(distro, 'H=$(getent passwd "$(id -un)" | cut -d: -f6); DIR="$H/TaemongWay"; '
                   '[ -x "$DIR/.venv/bin/python3" ] || python3 -m venv "$DIR/.venv"; '
                   '"$DIR/.venv/bin/pip" install --no-cache-dir --upgrade pip >/dev/null 2>&1 || true; '
                   '"$DIR/.venv/bin/pip" install --no-cache-dir -r "$DIR/requirements-optional.txt" || true',
           timeout=1200)
        self._set_step(4, self._t('웹 브라우저 엔진을 설치하고 있습니다… (약 1분 소요)', 'Installing headless Chromium browser…'))
        sh(distro, 'H=$(getent passwd "$(id -un)" | cut -d: -f6); DIR="$H/TaemongWay"; '
                   '[ -x "$DIR/.venv/bin/playwright" ] && "$DIR/.venv/bin/playwright" install chromium || true',
           timeout=600)
        sh(distro, 'H=$(getent passwd "$(id -un)" | cut -d: -f6); '
                   '[ -x "$H/TaemongWay/.venv/bin/playwright" ] && '
                   '"$H/TaemongWay/.venv/bin/playwright" install-deps chromium >/dev/null 2>&1 || true',
           root=True, timeout=600)
        script = '\\\\wsl.localhost\\' + distro + home.replace('/', '\\') + '\\TaemongWay\\setup_wizard\\wizard_windows.py'
        os.environ['TAEMONG_WSL_SCRIPT'] = script
        self.root.after(0, lambda: self.open_wizard_wsl(distro))

    def offer_wsl(self):
        if not messagebox.askyesno(
            f'{APP_NAME} 설치',
            '내 PC에서 실행하려면 윈도우용 우분투(WSL)가 필요합니다.\n지금 자동으로 설치할까요?\n\n'
            '관리자 권한 창이 열리며, 설치 후 PC를 한 번 재시작하신 뒤\n'
            '우분투 아이디·비밀번호를 설정하고 이 프로그램을 다시 실행해 주세요.',
        ):
            self.show_mode_picker()
            return
        subprocess.Popen(['powershell.exe', '-NoProfile', '-Command',
                          'Start-Process wsl.exe -ArgumentList "--install","-d","Ubuntu" -Verb RunAs'])
        self.root.destroy()

    def open_wizard_wsl(self, distro='Ubuntu'):
        from wizard_gui import Window
        from wizard_windows import WindowsBridge
        self.container.destroy()
        self.root.geometry('')
        Window(self.root, WindowsBridge(), language=self.language.get(),
               target_label=f'내 PC ({distro})', skip_language=True)

    # ---------------- 24/7 Remote Ubuntu Server (SSH) ----------------
    def show_server_form(self):
        self._clear()
        foot = self._footer()
        self._foot_btn(foot, self._t('취소', 'Cancel'), self.root.destroy)
        self._foot_btn(foot, self._t('설치 시작 >', 'Install >'), self.start_server_install, main=True)
        self._foot_btn(foot, self._t('< 이전(B)', '< Back'), self.show_mode_picker)
        self._foot_btn(foot, self._t('연결 테스트', 'Test SSH'), self._test_server, side='left')

        body = tk.Frame(self.container, bg=WHITE)
        body.pack(fill='both', expand=True, padx=28, pady=20)
        tk.Label(body, text=self._t('24시간 서버 연결', '24/7 Server Connection'), bg=WHITE, fg=BLUE, font=(self.font, -12, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text=self._t('우분투 서버 정보 입력', 'Enter Ubuntu Server Details'), bg=WHITE, fg=INK, font=(self.font, -18, 'bold'), anchor='w').pack(fill='x', pady=(2, 6))
        tk.Frame(body, height=2, bg=BLUE).pack(fill='x', pady=(0, 14))

        grid = tk.Frame(body, bg=WHITE)
        grid.pack(fill='x')
        grid.columnconfigure(1, weight=1)

        def add_row(r, label, var, placeholder='', browse=False):
            tk.Label(grid, text=label, bg=WHITE, fg=INK, font=(self.font, -12, 'bold'),
                     width=14, anchor='w').grid(row=r, column=0, sticky='w', pady=8)
            ent = ttk.Entry(grid, textvariable=var, font=(self.font, -12))
            ent.grid(row=r, column=1, sticky='ew', pady=8, ipady=4)
            if browse:
                self._inline_btn(grid, self._t('찾아보기…', 'Browse…'), self._browse_key).grid(row=r, column=2, padx=(8, 0), pady=8)
            elif placeholder:
                tk.Label(grid, text=placeholder, bg=WHITE, fg=MUTED, font=(self.font, -11)).grid(
                    row=r, column=2, sticky='w', padx=(8, 0))
            return ent

        host_entry = add_row(0, self._t('서버 주소 (IP)', 'Server IP / Host'), self.server_vars['host'], self._t('예: 123.45.67.89', 'e.g. 123.45.67.89'))
        add_row(1, self._t('사용자 이름', 'Username'), self.server_vars['user'], self._t('우분투 기본: ubuntu', 'Default: ubuntu'))
        add_row(2, self._t('SSH 포트', 'SSH Port'), self.server_vars['port'], self._t('기본: 22', 'Default: 22'))
        add_row(3, self._t('접속 키 파일', 'SSH Key File'), self.server_vars['key_path'], browse=True)

        tk.Label(
            body,
            text=self._t(
                '오라클 무료 서버에서 받은 .key / .pem 파일을 선택하시면 비밀번호 없이 바로 연결됩니다.',
                'Select your .key / .pem file (e.g. Oracle Cloud) to connect without a password.',
            ),
            bg=WHITE, fg=MUTED, font=(self.font, -11), anchor='w',
        ).pack(fill='x', pady=(8, 10))

        self._probe_banner = tk.Label(body, text='', bg=WHITE, fg=MUTED, font=(self.font, -12), anchor='w', wraplength=580, justify='left')
        self._probe_banner.pack(fill='x', pady=(2, 0))
        host_entry.focus_set()

    def _browse_key(self):
        picked = filedialog.askopenfilename(
            title=self._t('서버 접속 키 파일 선택 (.key / .pem)', 'Select SSH Key File'),
            filetypes=[('SSH Key', '*.key *.pem *id_*'), ('All Files', '*.*')],
        )
        if picked:
            self.server_vars['key_path'].set(picked)

    def _current_target(self):
        return {k: v.get() for k, v in self.server_vars.items()}

    def _test_server(self):
        try:
            target = remote.validate_target(**self._current_target())
        except ValueError as exc:
            self._probe_banner.config(text=f'⚠️ {exc}', fg=RED, bg=RED_BG, padx=10, pady=8)
            return
        self._probe_banner.config(text=self._t('서버 연결을 확인하고 있습니다…', 'Testing server connection…'), fg=BLUE, bg=BLUE_SOFT, padx=10, pady=8)

        def _work():
            ok, msg = remote.probe_server(target)
            self.root.after(0, lambda: self._probe_banner.config(
                text=('✓ ' if ok else '⚠️ ') + msg,
                fg=GREEN if ok else RED,
                bg=GREEN_BG if ok else RED_BG,
                padx=10, pady=8,
            ))
        Thread(target=_work, daemon=True).start()

    def start_server_install(self):
        try:
            target = remote.validate_target(**self._current_target())
        except ValueError as exc:
            self._probe_banner.config(text=f'⚠️ {exc}', fg=RED, bg=RED_BG, padx=10, pady=8)
            return
        self._show_progress(f"{APP_NAME} 24시간 서버 설치 ({target['host']})", [
            self._t('우분투 서버 연결 확인', 'Checking Ubuntu server'),
            self._t('필수 프로그램 설치', 'Installing required packages'),
            self._t(f'{APP_NAME} 최신 코드 내려받기', f'Downloading {APP_NAME}'),
            self._t('음성·브라우저 확장 기능 및 24시간 실행 준비', 'Installing voice/browser & 24/7 service'),
        ])

        def _work():
            try:
                script = remote.bootstrap_server(target, repo=REPO, on_step=self._set_step)
            except ValueError as exc:
                self._fail_back(self._t('서버 설치 오류', 'Server Setup Error'), str(exc), self.show_server_form)
                return
            self.root.after(0, lambda: self._open_remote_wizard(target, script))
        Thread(target=_work, daemon=True).start()

    def _open_remote_wizard(self, target, remote_script):
        from wizard_gui import Window
        bridge = remote.RemoteBridge(target, remote_script)
        self.container.destroy()
        self.root.geometry('')
        Window(self.root, bridge, language=self.language.get(), target_label=bridge.label, skip_language=True)


def main():
    root = tk.Tk()
    Setup(root)
    root.mainloop()


if __name__ == '__main__':
    main()
