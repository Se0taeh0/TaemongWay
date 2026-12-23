"""One private stdio app-server per interactive Codex job. No listening sockets."""
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time

import control


def available(env):
    # app-server lacks exec's --ignore-user-config. Keep exec when a user
    # configuration could be loaded, including unreadable or dangling links.
    home = Path(env.get('CODEX_HOME') or Path(env['HOME']) / '.codex')
    try:
        (home / 'config.toml').lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def usage(raw):
    return {key: raw.get(field, 0) for key, field in (
        ('input_tokens', 'inputTokens'), ('cached_input_tokens', 'cachedInputTokens'),
        ('output_tokens', 'outputTokens'))}


ITEM_TYPES = {'agentMessage': 'agent_message', 'commandExecution': 'command_execution',
              'fileChange': 'file_change', 'webSearch': 'web_search', 'mcpToolCall': 'mcp_tool_call',
              'collabAgentToolCall': 'collab_tool_call', 'dynamicToolCall': 'dynamic_tool_call'}


class Turn:
    def __init__(self, job, thread, inputs, effort, callback):
        self.job, self.thread, self.inputs = job, thread, inputs
        self.effort, self.callback = effort, callback
        self.sid = self.tid = self.inflight = None
        self.started = self.deferred = self.finished = False
        self.events, self.answer, self.error = [], '', ''
        self.total, self.last, self.baseline = {}, {}, {}
        self.serial = 3
        self.accepted = 0

    def emit(self, kind, **kwargs):
        line = json.dumps(dict(type=kind, **kwargs), ensure_ascii=False) + '\n'
        self.events.append(line)
        if self.callback:
            self.callback(line)

    def steer(self, send):
        if not self.tid or self.inflight or self.deferred or self.finished:
            return
        with control.lock:
            if self.job.stop.is_set() or len(self.job.pending_steers) <= self.accepted:
                return
            count = len(self.job.pending_steers)
            text = '\n'.join(self.job.pending_steers[self.accepted:])
        self.serial += 1
        self.inflight = (self.serial, count)
        send(id=self.serial, method='turn/steer', params={
            'threadId': self.sid, 'expectedTurnId': self.tid,
            'input': [{'type': 'text', 'text': text}]})

    def receive(self, msg, send):
        ident, method = msg.get('id'), msg.get('method')
        params, result = msg.get('params') or {}, msg.get('result') or {}
        if method and ident is not None:
            # Do not grant permissions or answer interactive requests on the user's behalf.
            send(id=ident, error={'code': -32601, 'message': 'unsupported request'})
        elif self.inflight and ident == self.inflight[0]:
            if result.get('turnId') == self.tid and not msg.get('error'):
                self.accepted = self.inflight[1]
            else:
                self.deferred = True
            self.inflight = None
        elif ident is not None and msg.get('error'):
            self.error = msg['error'].get('message') or 'Codex RPC failed'
            self.finished = True
        elif ident == 1:
            send(method='initialized')
            method = 'thread/resume' if 'threadId' in self.thread else 'thread/start'
            send(id=2, method=method, params=self.thread)
        elif ident == 2:
            self.sid = result['thread']['id']
            if self.sid != self.thread.get('threadId', self.sid):
                raise ValueError('thread mismatch')
            self.emit('thread.started', thread_id=self.sid)
            self.started = True  # Never replay via exec after submitting a turn.
            self.job.live_steer = True
            send(id=3, method='turn/start', params=dict(threadId=self.sid, input=self.inputs,
                                                       effort=self.effort or None))
        elif ident == 3:
            self.tid = result['turn']['id']
        elif not self.sid or params.get('threadId') != self.sid:
            return
        elif method == 'turn/started':
            self.tid = params['turn']['id']
        elif method == 'thread/tokenUsage/updated' and not self.tid:
            # Resuming a thread emits its previous cumulative usage before turn/start.
            self.baseline = usage(params['tokenUsage']['total'])
        elif not self.tid or params.get('turnId', self.tid) != self.tid:
            return
        elif method == 'thread/tokenUsage/updated':
            info = params['tokenUsage']
            self.last = usage(info['last'])
            self.total = {k: max(0, v - self.baseline.get(k, 0))
                          for k, v in usage(info['total']).items()}
            self.emit('turn.usage', usage=self.total)
        elif method in ('item/started', 'item/completed'):
            raw = params['item']
            kind = ITEM_TYPES.get(raw['type'])
            if not kind:
                return
            item = dict(type=kind, id=raw.get('id'), status=raw.get('status'),
                        exit_code=raw.get('exitCode'), command=raw.get('command'), tool=raw.get('tool'))
            if kind == 'agent_message':
                item.update(text=raw.get('text', ''), phase=raw.get('phase'))
                if method == 'item/completed' and item['phase'] != 'commentary':
                    self.answer = item['text']
            if raw.get('outputTruncated') is True or raw.get('truncated') is True:
                item['output_truncated'] = True
            self.emit(method.replace('/', '.'), item=item)
        elif method == 'turn/completed' and params['turn']['id'] == self.tid:
            turn = params['turn']
            if turn['status'] == 'completed':
                self.emit('turn.completed', usage=self.total, last_token_usage=self.last)
            else:
                self.error = (turn.get('error') or {}).get('message') or 'Codex turn failed'
            self.finished = True


def run(job, flags, thread, prompt, effort, *, env, cwd, timeout, callback):
    """Return None only before turn/start, allowing a safe CLI fallback."""
    cmd = ['codex', 'app-server', '--stdio', *flags]
    state = Turn(job, thread, [{'type': 'text', 'text': prompt}], effort, callback)
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
    deadline = time.monotonic() + timeout
    setup_deadline = min(deadline, time.monotonic() + 20)
    pending = bytearray()
    def send(**message):
        pending.extend(json.dumps(message, ensure_ascii=False).encode() + b'\n')
    send(id=1, method='initialize', params={'clientInfo': {'name': 'taemong', 'version': '1.0'}})
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            os.set_blocking(proc.stdin.fileno(), False)
            buf = bytearray()
            while not state.finished or state.inflight:
                if job.stop.is_set():
                    raise control.Halt()
                if time.monotonic() >= (deadline if state.started else setup_deadline):
                    raise TimeoutError()
                state.steer(send)
                if pending:
                    try:
                        del pending[:os.write(proc.stdin.fileno(), pending)]
                    except BlockingIOError:
                        pass
                if not sel.select(.01 if pending else .08):
                    continue
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    raise EOFError()
                buf.extend(data)
                while (pos := buf.find(b'\n')) >= 0:
                    line = buf[:pos]
                    del buf[:pos+1]
                    if line.strip():
                        state.receive(json.loads(line), send)
        if job.stop.is_set():
            raise control.Halt()
        if not state.started:
            return None
        # Keep accepted input available for engine failover until the turn succeeds.
        if not state.error and state.answer.strip() and state.accepted:
            with control.lock:
                del job.pending_steers[:state.accepted]
        return (subprocess.CompletedProcess(cmd, int(bool(state.error)), ''.join(state.events),
                                            state.error), state.answer.strip())
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        if state.started:
            raise control.Uncertain() from exc
        return None
    finally:
        job.live_steer = False
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=.5 if state.finished else .05)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
