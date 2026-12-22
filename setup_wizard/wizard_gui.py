"""Desktop presentation of the personal relay setup wizard."""
import queue
import re
import tkinter as tk
from tkinter import ttk
import webbrowser

APP_NAME = 'TaemongWay'
INK = '#111111'
MUTED = '#4b5563'
BLUE = '#0067b8'
BLUE_DARK = '#005499'
BLUE_SOFT = '#eef6fc'
GREEN = '#15803d'
GREEN_BG = '#f0fdf4'
FOOT = '#f0f0f0'
LINE = '#d0d7de'
FONT = 'Noto Sans CJK KR'

_URL_RE = re.compile(r'https://[^\s]+')
_CODE_RE = re.compile(r'^(?:[0-9A-F]{16}|[A-Z0-9]{4,5}-[A-Z0-9]{4,5})$')
_LOGIN_CMD_RE = re.compile(r'^(?:(?:CLAUDE_CONFIG_DIR|CODEX_HOME)=\S+\s+|env -u CODEX_HOME\s+)?(?:claude|codex|agy)\s+(?:auth\s+)?login\b.*$')


def emblem(canvas, scale=1.0):
    # A speech bubble with a crescent and a four-point star.
    s = lambda *vals: tuple(v * scale for v in vals)
    canvas.create_oval(*s(7, 8, 121, 122), fill='#1352a0', outline='')
    canvas.create_polygon(*s(16, 91, 12, 124, 47, 111), fill='#176bc2')
    canvas.create_oval(*s(7, 8, 121, 117), fill='#176bc2', outline='')
    canvas.create_oval(*s(30, 29, 98, 97), fill='white', outline='')
    canvas.create_oval(*s(49, 19, 108, 79), fill='#176bc2', outline='')
    canvas.create_polygon(
        *s(79, 32, 83, 45, 96, 49, 83, 53, 79, 66, 75, 53, 62, 49, 75, 45),
        fill='white',
    )


_POLITE_MAP = (
    ('저장할까?', '이 설정으로 저장할까요?'),
    ('실제 연결을 테스트할까?', '실제 연결을 테스트할까요?'),
    ('이 봇으로 인증할까?', '이 봇으로 인증할까요?'),
    ('지금 로그인할까?', '지금 로그인할까요?'),
    ('같은 토큰으로 다시 시도할까?', '같은 토큰으로 다시 시도할까요?'),
    ('새 코드로 다시 시도할까?', '새 코드로 다시 시도할까요?'),
    ('자동 시작 설정을 다시 시도할까?', '자동 시작 설정을 다시 시도할까요?'),
    ('만들어 줘.', '만들어 주세요.'),
    ('눌러 줘.', '눌러 주세요.'),
    ('보내 줘.', '보내 주세요.'),
    ('입력해 줘.', '입력해 주세요.'),
    ('확인해 줘.', '확인해 주세요.'),
    ('골라 줘.', '골라 주세요.'),
    ('써 줘.', '사용해 주세요.'),
    ('공유하지 마.', '공유하지 마세요.'),
    ('바꿀 수 있어.', '바꿀 수 있습니다.'),
    ('실행할 수 있어.', '실행할 수 있습니다.'),
    ('확인할 수 있어.', '확인할 수 있습니다.'),
    ('걸릴 수 있어요.', '걸릴 수 있습니다.'),
    ('확인하지 못했어.', '확인하지 못했습니다.'),
    ('인증 시간이 지났어.', '인증 시간이 지났습니다.'),
    ('텔레그램 연결에 실패했어.', '텔레그램 연결에 실패했습니다.'),
    ('로그인을 확인하지 못했어.', '로그인을 확인하지 못했습니다.'),
    ('로그인할 수 있어.', '로그인할 수 있습니다.'),
    ('설정을 확인하고 있어요', '설정을 확인하고 있습니다'),
    ('설정을 종료하고 있어요', '설정을 종료하고 있습니다'),
    ('간편 로그인을 시작하고 있어요…', '간편 로그인을 시작하고 있습니다…'),
)


def _polite_ko(text):
    for src, dst in _POLITE_MAP:
        if src in text:
            text = text.replace(src, dst)
    return text


class Window:
    def tr(self, text):
        if self.language.get() == 'English' and (self.started or self.finished):
            from wizard_en import translate
            return translate(text)
        if self.language.get() == '한국어':
            return _polite_ko(text)
        return text

    def __init__(self, root, bridge, language='한국어', target_label='', skip_language=False):
        from tkinter import font
        global FONT
        families = set(font.families(root))
        FONT = next((f for f in ('Malgun Gothic', '맑은 고딕', 'Noto Sans CJK KR', 'NanumGothic') if f in families), 'Arial')
        self.language = tk.StringVar(root, value=language)
        self.root, self.bridge = root, bridge
        self.target_label = target_label or getattr(bridge, 'label', '')
        self.started = self.finished = self.closing = False
        self.lines, self.options = [], []
        self.page = 0
        self.return_home = False
        self.terminal = False
        self.prompt = ""
        root.configure(bg='white')
        root.option_add('*Font', (FONT, -13))
        root.protocol('WM_DELETE_WINDOW', self.close)

        footer = tk.Frame(root, bg=FOOT, height=54)
        footer.pack(side='bottom', fill='x')
        footer.pack_propagate(False)
        tk.Frame(footer, height=1, bg='#aeaeae').pack(fill='x')

        def button(name, cmd, main=False):
            edge = tk.Frame(footer, bg=BLUE if main else '#adadad')
            edge.pack(side='right', padx=(0, 12 if not main else 8), pady=11)
            b = tk.Button(
                edge, text=name, command=cmd, relief='flat', bd=0, padx=4, pady=0,
                fg=INK, bg='#e1e1e1', highlightthickness=0, activebackground='#cee6fa', activeforeground=INK,
                font=(FONT, -13), cursor='hand2', disabledforeground='#9ca3af',
            )
            b.pack(padx=2 if main else 1, pady=2 if main else 1, fill='both', expand=True)
            edge.configure(width=98 if main else 94, height=28)
            edge.pack_propagate(False)
            return b

        self.cancel = button('취소', self.close)
        self.next = button('', self.forward, True)
        self.back = button('', lambda: self.submit('b'))
        if self.target_label:
            tk.Label(
                footer, text=f'설치 대상 · {self.target_label}', bg=FOOT, fg=MUTED,
                font=(FONT, -11), anchor='w',
            ).pack(side='left', padx=14)

        self.actions = tk.Frame(root, bg='white')

        self.art = tk.Canvas(root, width=130, height=132, bg='white', highlightthickness=0)
        self.art.place(x=23, rely=.43, anchor='w')
        emblem(self.art)
        self.stage = tk.StringVar(root)
        self.body = tk.Frame(root, bg='white')
        self.body.pack(fill='both', expand=True, padx=(176, 26), pady=24)
        self.track = tk.Canvas(self.body, height=2, bg='#eeeeee', highlightthickness=0)
        self.kicker = self.label('', 10, BLUE)
        self.title = self.label('', 17)
        self.content = tk.Frame(self.body, bg='white')
        self.content.pack(fill='both', expand=True, pady=(10, 0))
        if skip_language:
            self.welcome()
            self.back.config(state='disabled')
        else:
            self.choose_language()
        root.bind('<Return>', lambda e: e.widget.invoke() if isinstance(e.widget, tk.Button) else self.next.invoke())
        root.bind('<Alt-n>', lambda e: self.next.invoke())
        root.bind('<Alt-b>', lambda e: self.back.invoke())
        root.bind('<Escape>', lambda e: self.close())
        self.timer = None
        root.bind('<Destroy>', self._destroyed)
        self.timer = root.after(60, self.poll)

    def _destroyed(self, event):
        if event.widget is self.root:
            self.stop_timer()
            if self.started and not self.finished:
                self.bridge.cancel()

    def stop_timer(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def choose_language(self):
        self.intro = 'language'
        self.clear()
        self.root.minsize(530, 285)
        self.root.geometry('530x285')
        self.kicker.pack_forget()
        self.title.config(text='언어 선택 / Select Language')
        self.label('설정 마법사에서 사용할 언어를 선택하세요.\nSelect a language for the setup wizard.', 10, parent=self.content)
        self.picker = ttk.Combobox(self.content, values=('한국어', 'English'), state='readonly', textvariable=self.language, font=(FONT, -13))
        self.picker.pack(fill='x', pady=12, ipady=3)
        self.picker.bind('<<ComboboxSelected>>', lambda _: self.navigation())
        self.navigation()
        self.picker.focus_set()

    def navigation(self):
        en = self.language.get() == 'English'
        self.root.title(APP_NAME if self.intro == 'language' else (f'{APP_NAME} Setup' if en else f'{APP_NAME} 설정 마법사'))
        self.next.config(text=self.tr('Next >' if en else '다음(N) >'), state='normal')
        self.cancel.config(text='Cancel' if en else '취소')
        self.back.config(text=self.tr('< Back' if en else '< 이전(B)'))

    def welcome(self):
        self.intro = 'welcome'
        self.clear()
        self.navigation()
        self.root.minsize(570, 366)
        self.root.geometry('570x366')
        self.back.config(state='normal', command=self.choose_language)
        en = self.language.get() == 'English'
        self.title.config(text=self.tr(f'Welcome to the {APP_NAME} Setup Wizard' if en else f'{APP_NAME} 설정 마법사 시작'))
        messages = (
            (f'This wizard connects {APP_NAME} to your Telegram bot for private chats.',
             'Choose an AI model, link your bot, then review and save your settings.',
             'Click Next to continue or Cancel to exit Setup.'),
            (f'이 마법사는 {APP_NAME}를 텔레그램 봇에 연결해 개인 채팅에서 사용할 수 있도록 설정합니다.',
             '사용할 AI와 모델을 선택하고 봇을 연결한 다음, 설정을 확인하고 저장합니다.',
             '계속하려면 [다음]을, 마법사를 종료하려면 [취소]를 클릭하세요.'))
        for paragraph in messages[0 if en else 1]:
            self.label(paragraph, 10, parent=self.content)
        self.next.focus_set()

    def label(self, text, size, color=INK, parent=None):
        w = tk.Label(
            parent or self.body, text=self.tr(text), bg='white', fg=color,
            wraplength=320 if not self.started else 550,
            font=(FONT, -18 if size >= 15 else -13, 'bold' if size >= 15 or color == BLUE else 'normal'),
            justify='left', anchor='w',
        )
        w.pack(fill='x', pady=5)
        return w

    def progress(self, step, caption):
        self.stage.set(self.tr(caption))
        self.track.delete('all')
        if step:
            self.track.create_rectangle(0, 0, 185 * step, 2, fill=BLUE, outline='')

    def _clear_actions(self):
        for w in self.actions.winfo_children():
            w.destroy()
        self.actions.pack_forget()

    def _add_action(self, label, cmd, *, accent=False):
        if not self.actions.winfo_ismapped():
            self.actions.pack(side='bottom', fill='x', padx=28, pady=(0, 10))
        bg = BLUE_SOFT if accent else '#f5f7fa'
        fg = BLUE if accent else INK
        b = tk.Button(
            self.actions, text=self.tr(label), command=cmd, relief='flat', bd=0,
            bg=bg, fg=fg, activebackground='#dbeafe' if accent else '#e5e7eb', activeforeground=fg,
            font=(FONT, -12, 'bold' if accent else 'normal'), padx=12, pady=5, cursor='hand2',
            highlightthickness=1, highlightbackground='#b6d4f0' if accent else LINE,
        )
        b.pack(side='left', padx=(0, 8))
        return b

    def _copy(self, value, btn=None):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.root.update_idletasks()
            if btn and btn.winfo_exists():
                orig = btn.cget('text')
                btn.config(text=self.tr('복사됨 ✓'), bg=GREEN_BG, fg=GREEN)
                self.root.after(1600, lambda: btn.winfo_exists() and btn.config(text=orig, bg=BLUE_SOFT, fg=BLUE))
        except tk.TclError:
            pass

    def _open_url(self, url):
        try:
            webbrowser.open(url)
        except Exception:
            pass

    def clear(self):
        for w in self.content.winfo_children():
            w.destroy()
        self._clear_actions()
        self.read = lambda: ''
        self.back.config(state='disabled', text='< Back' if self.language.get() == 'English' else '< 이전(B)', command=lambda: self.submit('b'))
        self.next.config(state='disabled', text='Next >' if self.language.get() == 'English' else '다음(N) >')

    def forward(self):
        if self.finished:
            self.root.destroy()
        elif not self.started and self.intro == 'language':
            self.welcome()
        elif not self.started:
            self.started = True
            self.art.place_forget()
            self.body.pack_configure(padx=28, pady=14)
            self.root.minsize(620, 490)
            self.root.geometry('620x490')
            self.kicker.pack(before=self.title, fill='x')
            self.track.pack(before=self.content, fill='x')
            self.title.config(wraplength=550)
            self.clear()
            self.title.config(text=self.tr('설정을 확인하고 있어요'))
            self.bridge.start()
        else:
            self.submit(self.read())

    def submit(self, value):
        if value is None:
            return
        self.clear()
        if self.prompt.startswith(('이 봇으로 인증', '인증 시간이 지났어')) and value == 'y':
            self.lines = [line for line in self.lines if line.startswith('✓ 봇 확인  https://t.me/')]
        elif not (self.prompt.startswith('텔레그램 연결에 실패') and value == 'y'):
            self.lines = []
        if self.lines and self.prompt.startswith('텔레그램 연결에 실패'):
            self.render('')
        else:
            self.label('처리 중입니다…', 11, parent=self.content)
        self.bridge.answer(value)

    def home(self):
        self.return_home = True
        self.close()

    def close(self):
        if self.started and not self.finished:
            if not self.closing:
                self.closing = True
                self.clear()
                self.title.config(text=self.tr('설정을 종료하고 있어요'))
                self.cancel.config(state='disabled')
                self.bridge.cancel()
        else:
            self.root.destroy()

    def poll(self):
        self.stop_timer()
        dirty = False
        while True:
            try:
                kind, val = self.bridge.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'terminal':
                self.terminal = val
            elif kind in ('heading', 'step'):
                if kind == 'step':
                    self.page, title = val
                    self.lines = []
                    self.options = []
                else:
                    self.page, title = 0, val
                self.kicker.config(text=self.tr(f'단계  {self.page} / 3' if self.page else '설정 관리'))
                self.progress(self.page, f'{self.page} / 3    ' + {1: 'AI 선택', 2: '텔레그램 연결', 3: '설정 확인'}.get(self.page, '설정') if self.page else '설정 관리')
                self.title.config(text=self.tr(title))
            elif kind in ('text', 'error'):
                if kind == 'error' or val == '✓ 개인 채팅 인증 완료':
                    self.lines = []
                elif val.startswith('✓ 봇 확인  https://t.me/'):
                    self.lines = [l for l in self.lines if l.startswith('✓ 봇 확인  https://t.me/')]
                elif val.endswith(('로그인을 확인하지 못했어.', '간편 로그인을 시작하고 있어요…')):
                    self.lines = []
                self.lines.extend(x.strip() for x in val.splitlines() if x.strip() and 'Ctrl+C · 종료' not in x and not x.startswith('Welcome to '))
                dirty = True
            elif kind in ('input', 'secret'):
                if not self.closing:
                    self.render(val, kind == 'secret')
                dirty = False
            elif kind == 'done':
                self.finished = True
                if self.return_home:
                    root = self.root
                    for w in root.winfo_children():
                        w.destroy()
                    self.__init__(root, self.bridge.new_session(), self.language.get(), self.target_label)
                    return
                if self.closing:
                    self.root.destroy()
                    return
                self.progress(3 if val == 'ok' else 0, {'ok': '완료', 'error': '확인 필요'}.get(val, '취소됨'))
                self.kicker.config(text=self.stage.get())
                self.title.config(text=self.tr({'ok': '설정 마법사를 마쳤습니다', 'error': '설정을 확인해 주세요'}.get(val, '설정을 취소했습니다')))
                self.render('')
                self.next.config(text=self.tr('마침'), state='normal')
                self.cancel.config(state='disabled')
                return
        if dirty and not self.closing:
            self.render('')
        self.timer = self.root.after(60, self.poll)

    def _populate_helpers(self, lines, secret, prompt):
        if secret:
            self._add_action('봇파더 열기 (t.me/BotFather)', lambda: self._open_url('https://t.me/BotFather'), accent=True)
            return
        bot_url = None
        code = None
        login_cmd = None
        login_url = None
        for line in lines:
            if not code and _CODE_RE.fullmatch(line.strip()):
                code = line.strip()
            if not login_cmd and _LOGIN_CMD_RE.match(line.strip()):
                login_cmd = line.strip()
            for m in _URL_RE.findall(line):
                u = m.rstrip('.,)')
                if 't.me/' in u and 'BotFather' not in u and not bot_url:
                    bot_url = u
                elif 't.me/' not in u and not login_url:
                    login_url = u
        if bot_url:
            self._add_action('내 봇 채팅방 열기', lambda u=bot_url: self._open_url(u), accent=True)
        if code:
            b = None
            label = f'인증 코드 복사 ({code})' if len(code) <= 10 else f'인증 코드 복사 ({code[:6]}…)'
            b = self._add_action(label, lambda: self._copy(code, b), accent=True)
        if login_url:
            self._add_action('브라우저에서 로그인 열기', lambda u=login_url: self._open_url(u), accent=True)
        if '지금 로그인' in prompt and not self.terminal:
            self._add_action('브라우저로 간편 로그인', lambda: self.submit('g'), accent=True)
        if login_cmd and not self.terminal:
            b = None
            b = self._add_action('로그인 명령 복사', lambda: self._copy(login_cmd, b))

    def render(self, prompt, secret=False):
        self.clear()
        self.prompt = prompt
        if prompt.startswith('인증 시간이 지났어'):
            self.lines = [line for line in self.lines if line.startswith('✓ 봇 확인  https://t.me/')]
        ai = prompt.startswith('AI 번호')
        menu = prompt.startswith(('번호 선택', '실행 방법'))
        model = prompt.startswith('모델 번호')
        install = prompt.startswith('설치할 AI')
        optional = install and '필수' not in prompt
        lines = []
        choices = []
        for line in self.lines:
            if (ai or menu or model or install) and re.match(r'^\d+\. ', line):
                choices.extend(re.findall(r'(\d+)\. (.*?)(?=\s+\d+\. |$)', line))
            elif not (ai and line.startswith('사용할 AI를')):
                lines.append(line)
        if ai:
            if choices:
                self.options = choices
            choices = self.options
            lines.insert(0, '사용할 AI를 선택하세요. 처음 선택한 AI가 기본값이 됩니다.')
        if install:
            self.title.config(text=self.tr('AI 설치'))
            lines.append('체크한 AI를 이 컴퓨터에 설치합니다. 설치에는 몇 분 걸릴 수 있어요.')
        if menu or prompt.startswith('실제 연결'):
            self.kicker.config(text=self.tr('설정 관리' if self.page == 0 else '연결 및 실행'))
        if menu and prompt.startswith('실행 방법'):
            self.title.config(text=self.tr('실행 방법 선택'))
            if not self.terminal:
                choices = [(key, name) for key, name in choices if key != '1']
                lines.append('한 번만 실행하려면 프로젝트 폴더의 터미널에서 python3 setup_wizard/wizard.py start 를 입력해 줘.')
        if prompt.startswith('실제 연결'):
            self.title.config(text=self.tr('연결 테스트'))
        if lines:
            panel = tk.Frame(self.content, bg='white')
            panel.pack(fill='both', expand=True, pady=(0, 8))
            view = tk.Text(
                panel, wrap='word', height=min(10, max(2, len(lines) + 1)), width=45,
                relief='flat', bg='white', fg=INK, font=(FONT, -13), spacing3=5, highlightthickness=0,
            )
            scroll = ttk.Scrollbar(panel, command=view.yview)
            view.configure(yscrollcommand=lambda a, b: self.scrollbar(scroll, a, b))
            view.pack(side='left', fill='both', expand=True)
            view.insert('end', '\n'.join(self.tr(line) for line in lines))
            view.configure(state='disabled')
            view.see('end')
        self._populate_helpers(lines, secret, prompt)
        if not prompt:
            return
        self.next.config(state='normal')
        if secret or model or ai or install or '뒤로' in prompt or '테스트 종료' in prompt:
            self.back.config(state='normal')
        if ai and self.page == 1:
            self.back.config(command=self.home)
        if prompt.startswith('이 봇으로 인증'):
            self.back.config(state='normal')
        if ai or menu or install:
            multi = ai or install
            default = re.search(r'Enter · ([0-9,]+)', prompt)
            selected = default[1].split(',') if default else (['3'] if prompt.startswith('실행 방법') else [])
            single = tk.StringVar(self.root, value=selected[0] if selected else '')

            def update(key):
                if key in selected:
                    selected.remove(key)
                else:
                    selected.append(key)
                self.next.config(state='normal' if selected or optional else 'disabled')

            for key, name in choices:
                if multi:
                    w = tk.Checkbutton(self.content, command=lambda k=key: update(k))
                    if key in selected:
                        w.select()
                else:
                    w = tk.Radiobutton(self.content, variable=single, value=key, command=lambda: self.next.config(state='normal'))
                w.config(text=self.tr(name), bg='white', activebackground=BLUE_SOFT, fg=INK, anchor='w', pady=5, cursor='hand2')
                w.pack(fill='x')
            self.read = lambda: ','.join(selected) if multi else single.get()
            self.next.config(state='normal' if selected or optional else 'disabled')
            if install:
                self.next.config(text=self.tr('설치' if not optional else '설치 / 건너뛰기'))
            if 'Enter로 종료' in prompt:
                self.back.config(text=self.tr('종료'), state='normal', command=lambda: self.submit(''))
            elif '테스트 종료' in prompt:
                self.back.config(text=self.tr('테스트 종료'), command=lambda: self.submit(''))
        elif secret or model:
            self.label('봇 토큰' if secret else '모델을 선택하거나 이름을 입력하세요', 10, parent=self.content)
            if secret:
                field = ttk.Entry(self.content, show='●', exportselection=False)
                shown = [False]

                def _paste():
                    try:
                        clip = self.root.clipboard_get().strip()
                    except tk.TclError:
                        return
                    field.delete(0, 'end')
                    field.insert(0, clip)
                    field.focus_set()

                def _toggle_show():
                    shown[0] = not shown[0]
                    field.configure(show='' if shown[0] else '●')
                    show_btn.config(text=self.tr('숨기기' if shown[0] else '토큰 보기'))

                self._add_action('클립보드 붙여넣기', _paste)
                show_btn = self._add_action('토큰 보기', _toggle_show)
            else:
                field = ttk.Combobox(self.content, values=[name for _, name in choices])
                default = re.search(r'Enter · (.+?)\]', prompt)
                if default:
                    field.set(default[1])
            field.pack(fill='x', ipady=5, pady=5)
            field.focus_set()
            self.read = field.get
        elif '연결 유지' in prompt or '지금 로그인' in prompt:
            login = '로그인' in prompt
            self.next.config(text=self.tr('재확인' if login else '연결 유지'))
            if login and not self.terminal:
                self.label('아래 [브라우저로 간편 로그인]을 누르거나 터미널에서 로그인한 뒤 [재확인]을 눌러 주세요.', 10, parent=self.content)
            else:
                ttk.Button(self.content, text=self.tr('로그인' if login else '다시 연결'),
                           command=lambda: self.submit('y' if login else 'r')).pack(anchor='w')
        else:
            self.label(prompt.split(' [')[0].strip(' ›'), 11, parent=self.content)
            if '저장할까' in prompt:
                self.next.config(text=self.tr('저장'))
                self.read = lambda: 'y'
            else:
                answer = tk.StringVar(self.root, value='n' if '[y/N]' in prompt else 'y')
                for value, label in [('y', '예'), ('n', '아니요')]:
                    tk.Radiobutton(self.content, text=self.tr(label), variable=answer, value=value, bg='white', fg=INK, cursor='hand2').pack(anchor='w', pady=4)
                self.read = answer.get

    @staticmethod
    def scrollbar(bar, a, b):
        if not bar.winfo_exists():
            return
        bar.set(a, b)
        if float(a) > 0.01 or float(b) < 0.99:
            bar.pack(side='right', fill='y')
        else:
            bar.pack_forget()


def main():
    from wizard_bridge import WizardBridge
    try:
        root = tk.Tk()
    except tk.TclError:
        raise SystemExit('그래픽 화면에 연결할 수 없어. 데스크톱에서 실행하거나 python3 setup_wizard/wizard.py 로 터미널 설정을 열어 줘.') from None
    import sys
    if sys.platform == "win32":
        from wizard_windows import WindowsBridge
        Window(root, WindowsBridge())
    else:
        Window(root, WizardBridge())
    root.mainloop()
