import _paths
import os
import queue
import time
import unittest
from unittest.mock import Mock

@unittest.skipUnless(os.getenv('DISPLAY'),'requires X display')
class Desktop(unittest.TestCase):
    def setUp(self):
        import wizard_gui as ui
        self.root=ui.tk.Tk()
        self.addCleanup(self.root.destroy)
        self.worker=Mock(events=queue.Queue())
        self.win=ui.Window(self.root,self.worker)
        self.wait_layout()
        self.assertLessEqual(self.win.title.winfo_reqwidth(),self.win.body.winfo_width()+1)
        self.win.next.invoke()
        self.win.next.invoke()

    def wait_layout(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.root.update()
            if self.root.winfo_ismapped() and self.win.body.winfo_width() > 1:
                self.root.update_idletasks()
                return
            time.sleep(.01)
        self.fail('Window was not laid out')

    def feed(self,*events):
        for event in events:
            self.worker.events.put(event)
        self.win.poll()
        self.wait_layout()
        for w in self.win.content.winfo_children():
            self.assertTrue(w.winfo_ismapped())
            self.assertLessEqual(w.winfo_y()+w.winfo_height(),self.win.content.winfo_height())

    def test_setup(self):
        self.feed(('step',(1,'AI 선택과 로그인')),('text','1. GPT'),('text','2. Claude'),
                  ('input','AI 번호 [Enter · 1] › '))
        self.assertEqual(self.win.stage.get(),'1 / 3    AI 선택')
        self.win.content.winfo_children()[-1].invoke()
        self.win.next.invoke()
        self.worker.answer.assert_called_with('1,2')
        self.feed(('step',(2,'텔레그램 연결')),('secret','봇 토큰'))
        self.assertEqual(self.win.content.winfo_children()[-1].cget('show'),'●')
        self.win.back.invoke()
        self.worker.answer.assert_called_with('b')
        self.feed(('step',(3,'저장 전 확인')),('text','기본 AI'),('input','저장할까? [y · 저장 / b · 뒤로]'))
        self.win.next.invoke()
        self.worker.answer.assert_called_with('y')
        self.feed(('text','비용 안내'),('input','실제 연결을 테스트할까? [y/N] › '))
        self.win.next.invoke()
        self.worker.answer.assert_called_with('n')
        self.feed(('done','ok'))
        self.assertEqual(self.win.next.cget('text'),'마침')
        self.assertEqual(self.win.stage.get(),'완료')

    def test_management_exit(self):
        self.feed(('heading','설정'),('text','1. AI 변경'),('input','번호 선택 · Enter로 종료 › '))
        self.win.back.invoke()
        self.worker.answer.assert_called_once_with('')

    def test_error_is_not_completion(self):
        self.feed(('done','error'))
        self.assertEqual(self.win.stage.get(),'확인 필요')
        self.assertFalse(self.win.track.find_all())

    def test_management(self):
        self.feed(('heading','설정'),('text','1. AI 변경   2. 토큰 갱신   3. 실행 방법'),
                  ('text','4. 연결 상태    5. 자동 실행 해제    6. 테스트'),('input','번호 선택 · Enter로 종료 › '))
        self.assertEqual(len(self.win.content.winfo_children()),6)
        self.win.content.winfo_children()[3].invoke()
        self.win.next.invoke()
        self.worker.answer.assert_called_with('4')

    def panel_text(self):
        panel = self.win.content.winfo_children()[0]
        return panel.winfo_children()[0].get('1.0','end')

    def test_no_terminal(self):
        self.feed(('terminal',False),('text','codex login'),
                  ('input','지금 로그인할까? [y · 로그인 / Enter · 재확인 / b · 뒤로] › '))
        self.assertIn('codex login',self.panel_text())
        self.assertEqual(self.win.next.cget('text'),'재확인')
        self.assertEqual(self.win.content.winfo_children()[-1].winfo_class(),'Label')
        self.win.next.invoke()
        self.worker.answer.assert_called_with('')
        self.feed(('text','1. 지금 실행'),('text','2. 자동 실행'),('text','3. 나중에 실행'),
                  ('input','실행 방법 [3] › '))
        self.assertIn('python3 setup_wizard/wizard.py start',self.panel_text())
        buttons=self.win.content.winfo_children()[1:]
        self.assertEqual([w.cget('text') for w in buttons],['자동 실행','나중에 실행'])
        buttons[0].invoke()
        self.win.next.invoke()
        self.worker.answer.assert_called_with('2')

    def test_pairing_link_and_retry(self):
        link='✓ 봇 확인  https://t.me/demo_bot'
        self.feed(('text',link),('input','이 봇으로 인증할까? [y/N] › '))
        self.win.content.winfo_children()[-2].invoke()
        self.win.next.invoke()
        self.feed(('text','demo-code'))
        self.assertIn(link,self.panel_text())
        self.feed(('input','텔레그램 연결에 실패했어. 같은 토큰으로 다시 시도할까? [Y/n · b 뒤로] › '))
        self.win.next.invoke()
        self.assertIn('demo-code',self.panel_text())
        self.feed(('input','텔레그램 연결에 실패했어. 같은 토큰으로 다시 시도할까? [Y/n · b 뒤로] › '))
        self.assertIn('demo-code',self.panel_text())
        self.win.next.invoke()
        self.feed(('input','인증 시간이 지났어. 새 코드로 다시 시도할까? [Y/n · b 뒤로] › '))
        self.assertNotIn('demo-code',self.panel_text())
        self.win.next.invoke()
        self.feed(('text','replacement'))
        self.assertIn(link,self.panel_text())
        self.assertNotIn('demo-code',self.panel_text())
        self.feed(('text','✓ 개인 채팅 인증 완료'),('input','저장할까?'))
        self.assertNotIn('replacement',self.panel_text())


@unittest.skipUnless(os.getenv('DISPLAY'), 'requires X display')
class LanguageSelection(unittest.TestCase):
    def test_language_before_setup(self):
        import wizard_gui as ui
        root = ui.tk.Tk()
        self.addCleanup(root.destroy)
        worker = Mock(events=queue.Queue())
        win = ui.Window(root, worker)
        self.assertEqual(win.picker.get(), '한국어')
        win.next.invoke()
        self.assertEqual(win.title.cget('text'), 'TaemongWay 설정 마법사 시작')
        win.back.invoke()
        win.picker.current(1)
        win.next.invoke()
        self.assertIn('Welcome', win.title.cget('text'))
        win.back.invoke()
        self.assertEqual(win.picker.get(), 'English')
        win.next.invoke()
        worker.start.assert_not_called()
        win.next.invoke()
        worker.start.assert_called_once()
        worker.events.put(('step', (1, 'AI 선택과 로그인')))
        worker.events.put(('text', '1. GPT'))
        worker.events.put(('input', 'AI 번호 [Enter · 1] › '))
        win.poll()
        root.update()
        self.assertNotRegex(win.title.cget('text'), '[가-힣]')
        self.assertEqual(win.next.cget('text'), 'Next >')
        win.next.invoke()
        worker.answer.assert_called_once_with('1')
        worker.events.put(('done', 'ok'))
        win.poll()
        self.assertEqual(win.next.cget('text'), 'Finish')


@unittest.skipUnless(os.getenv('DISPLAY'), 'requires X display')
class InstallPrompt(unittest.TestCase):
    def window(self):
        import wizard_gui as ui
        root = ui.tk.Tk()
        self.addCleanup(root.destroy)
        worker = Mock(events=queue.Queue())
        win = ui.Window(root, worker)
        win.next.invoke(); win.next.invoke()
        return ui, root, worker, win

    def boxes(self, ui, win):
        return [w for w in win.content.winfo_children() if isinstance(w, ui.tk.Checkbutton)]

    def test_required_install(self):
        ui, root, worker, win = self.window()
        worker.events.put(('step', (1, 'AI 선택과 로그인')))
        worker.events.put(('text', '설치된 AI가 없어. 쓸 AI를 골라 설치해 줘.'))
        worker.events.put(('text', '  1. Claude Code'))
        worker.events.put(('text', '  2. Codex CLI (GPT)'))
        worker.events.put(('input', '설치할 AI 번호 (여러 개는 쉼표로 구분) [필수] › '))
        win.poll(); root.update()
        self.assertEqual(win.title.cget('text'), 'AI 설치')
        boxes = self.boxes(ui, win)
        self.assertEqual([b.cget('text') for b in boxes], ['Claude Code', 'Codex CLI (GPT)'])
        self.assertEqual(str(win.next.cget('state')), 'disabled')
        boxes[1].invoke(); boxes[0].invoke()
        win.next.invoke()
        worker.answer.assert_called_once_with('2,1')

    def test_optional_skip(self):
        ui, root, worker, win = self.window()
        worker.events.put(('step', (1, 'AI 선택과 로그인')))
        worker.events.put(('text', '  1. Antigravity CLI (Gemini)'))
        worker.events.put(('input', '설치할 AI 번호 (여러 개는 쉼표로 구분) [Enter · 건너뛰기] › '))
        win.poll(); root.update()
        self.assertEqual(str(win.next.cget('state')), 'normal')
        win.next.invoke()
        worker.answer.assert_called_once_with('')
