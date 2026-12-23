# -*- coding: utf-8 -*-
"""공통 관리자 잠금 - 파이썬 tkinter PC판 (대표님 지침 43·44, 2026-12-09)
기준: 연차유급휴가계산기 Ver0.168~0.175, 웹판 admlock.js 와 같은 규칙
- 관리자 기능은 관리자 비밀번호를 두 번 넣어야 열림 (프로그램을 닫을 때까지 다시 묻지 않음)
- 틀린 횟수 1~10번, 잠금 시간 1~10분
- 지문으로 열기 = Windows Hello (윈도우 헬로: 지문·얼굴·PIN), PowerShell 로 UserConsentVerifier 호출
- 이 기기 기억하기: 계속 / 30·7·1일 / 하지 않음
- 기계 접근 차단: 비밀번호 1초 5번 / 1분 30번 넘으면 60분 막음
- 프로그램을 열 때도 묻기(설정에서 켤 때만)
쓰는 법:
    from admlock_tk import AdmLock
    adm = AdmLock('RM200 측색계', path_to_json)
    if adm.need(parent, '팔레트 지우기'): ...
    adm.open_settings(parent)
    adm.gate(parent)       # 열 때 묻기를 켰으면 묻고, 못 열면 False
비밀번호는 저장하지 않고 PBKDF2 지문만 json 에 둡니다."""
import os, json, time, hashlib, base64, subprocess, threading
import tkinter as tk
from tkinter import ttk, messagebox

# ---- SAVEWARN_TK 공통 저장 안 함 경고 (2026-12-24 대표님 지시, 모든 프로그램, tkinter판) ----
# 저장 단추가 있는 창에서 고친 뒤 저장하지 않고 [닫기]·창 ✕·Esc로 닫으려 하면 연차유급휴가계산기와 같은 물음:
# "⚠ 저장하지 않고 닫으려고 합니다" + 고친 것 N가지와 이름 + [돌아가기] [저장하지 않고 그냥 닫기] [💾 저장하고 닫기]
# 쓰는 법: sw_guard(win, getter, save_fn) — getter()는 {'칸 이름': 보여 줄 값} (비밀번호는 '●●●' 등으로),
#          창을 연 때 값을 기억했다가 닫을 때 다르면 물음. save_fn()은 저장 단추와 같은 일.
#          돌려주는 함수 close_try를 [닫기] 단추 command로 쓰면 됨.
def sw_ask(parent, items):
    import tkinter as tk
    r = {'v': 'back'}
    d = tk.Toplevel(parent); d.title('⚠ 저장하지 않고 닫으려고 합니다'); d.resizable(False, False); d.configure(bg='white')
    try:
        d.transient(parent); d.grab_set(); d.attributes('-topmost', True)
    except Exception:
        pass
    f = tk.Frame(d, bg='white', padx=18, pady=14); f.pack(fill=tk.BOTH)
    tk.Label(f, text='⚠ 저장하지 않고 닫으려고 합니다', fg='#b71c1c', bg='white', font=('Malgun Gothic', 15, 'bold')).pack(anchor='w')
    tk.Label(f, text='이 창에서 고친 것 %d가지를 아직 저장하지 않았습니다.' % len(items), bg='white', font=('Malgun Gothic', 12)).pack(anchor='w', pady=(6, 4))
    tk.Label(f, text='\n'.join('· ' + s for s in items[:12]) + ('\n· 그 밖에 %d가지' % (len(items) - 12) if len(items) > 12 else ''),
             bg='#f6f6f6', fg='#555', justify='left', anchor='w', font=('Malgun Gothic', 11), padx=8, pady=6).pack(anchor='w', fill=tk.X)
    bb = tk.Frame(f, bg='white'); bb.pack(anchor='e', pady=(12, 0))
    def pick(v):
        r['v'] = v; d.destroy()
    tk.Button(bb, text='돌아가기', bg='#e0e0e0', relief=tk.FLAT, padx=12, pady=6, font=('Malgun Gothic', 11), command=lambda: pick('back')).pack(side=tk.LEFT, padx=4)
    tk.Button(bb, text='저장하지 않고 그냥 닫기', bg='#d32f2f', fg='white', relief=tk.FLAT, padx=12, pady=6, font=('Malgun Gothic', 11), command=lambda: pick('drop')).pack(side=tk.LEFT, padx=4)
    sb = tk.Button(bb, text='💾 저장하고 닫기', bg='#2e7d32', fg='white', relief=tk.FLAT, padx=12, pady=6, font=('Malgun Gothic', 11, 'bold'), command=lambda: pick('save'))
    sb.pack(side=tk.LEFT, padx=4); sb.focus_set()
    d.protocol('WM_DELETE_WINDOW', lambda: pick('back')); d.bind('<Escape>', lambda e: pick('back'))
    d.update_idletasks()
    try:
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - d.winfo_width()) // 2); y = parent.winfo_rooty() + max(0, (parent.winfo_height() - d.winfo_height()) // 3)
        d.geometry('+%d+%d' % (x, y))
    except Exception:
        pass
    d.wait_window()
    return r['v']

def sw_guard(win, getter, save_fn):
    first = dict(getter())
    def close_try(*_):
        now = getter()
        ch = ['%s (%s → %s)' % (k, first.get(k, ''), v) for k, v in now.items() if first.get(k) != v]
        if not ch:
            win.destroy(); return
        v = sw_ask(win, ch)
        if v == 'drop':
            win.destroy()
        elif v == 'save':
            save_fn()
    win.protocol('WM_DELETE_WINDOW', close_try); win.bind('<Escape>', close_try)
    return close_try
# ---- SAVEWARN_TK 끝 ----


HELLO_PS = r"""
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$m=([System.WindowsRuntimeSystemExtensions].GetMethods()|?{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0]
$null=[Windows.Security.Credentials.UI.UserConsentVerifier,Windows.Security.Credentials.UI,ContentType=WindowsRuntime]
function W($op,$t){$x=$m.MakeGenericMethod($t).Invoke($null,@($op));$x.Wait(-1)|Out-Null;$x.Result}
if($args[0] -eq 'can'){W ([Windows.Security.Credentials.UI.UserConsentVerifier]::CheckAvailabilityAsync()) ([Windows.Security.Credentials.UI.UserConsentVerifierAvailability])}
else{W ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync($args[1])) ([Windows.Security.Credentials.UI.UserConsentVerificationResult])}
"""


def _hello(mode, msg=''):
    """mode 'can' → 'Available' 등, 'ask' → 'Verified' 등. 윈도우가 아니거나 실패하면 ''"""
    if os.name != 'nt':
        return ''
    try:
        ps = os.path.join(os.environ.get('TEMP') or '.', 'adm_hello.ps1')
        with open(ps, 'w', encoding='utf-8-sig') as f:
            f.write(HELLO_PS)
        r = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ps, mode, msg],
                           capture_output=True, text=True, timeout=120, creationflags=0x08000000)
        return (r.stdout or '').strip().splitlines()[-1] if (r.stdout or '').strip() else ''
    except Exception:
        return ''


class AdmLock:
    W = '⚠'

    def __init__(self, name, path, font=('맑은 고딕', 12)):
        self.name, self.path, self.font = name, path, font
        self.unlocked = False
        self.d = {}
        try:
            with open(path, encoding='utf-8') as f:
                self.d = json.load(f) or {}
        except Exception:
            self.d = {}

    # ---- 저장 ----
    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
            with open(self.path, 'w', encoding='utf-8') as f:
                json.dump(self.d, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def cfg(self):
        c = self.d.get('cfg')
        return c if c and c.get('h') and c.get('s') else None

    @staticmethod
    def hash(pw, s):
        return base64.b64encode(hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), base64.b64decode(s), 150000, 32)).decode()

    # 2026-12-11 넓은 글자(전각, 한글 입력기 Shift+Space) ｅｑｍ９ → eqm9, 한글 자판 상태로 친 ㅁㅠㅊ → abc
    # 예전에 넓은 글자로 정한 비밀번호도 match() 가 맞춰 봐서 열림
    _HK = {'ㄱ':'r','ㄲ':'R','ㄴ':'s','ㄷ':'e','ㄸ':'E','ㄹ':'f','ㅁ':'a','ㅂ':'q','ㅃ':'Q','ㅅ':'t','ㅆ':'T','ㅇ':'d','ㅈ':'w','ㅉ':'W','ㅊ':'c','ㅋ':'z','ㅌ':'x','ㅍ':'v','ㅎ':'g','ㅏ':'k','ㅐ':'o','ㅑ':'i','ㅒ':'O','ㅓ':'j','ㅔ':'p','ㅕ':'u','ㅖ':'P','ㅗ':'h','ㅛ':'y','ㅜ':'n','ㅠ':'b','ㅡ':'m','ㅣ':'l','ㅘ':'hk','ㅙ':'ho','ㅚ':'hl','ㅝ':'nj','ㅞ':'np','ㅟ':'nl','ㅢ':'ml','ㄳ':'rt','ㄵ':'sw','ㄶ':'sg','ㄺ':'fr','ㄻ':'fa','ㄼ':'fq','ㄽ':'ft','ㄾ':'fx','ㄿ':'fv','ㅀ':'fg','ㅄ':'qt'}
    _HC = 'ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ'; _HV = 'ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ'
    _HT = ['','ㄱ','ㄲ','ㄳ','ㄴ','ㄵ','ㄶ','ㄷ','ㄹ','ㄺ','ㄻ','ㄼ','ㄽ','ㄾ','ㄿ','ㅀ','ㅁ','ㅂ','ㅄ','ㅅ','ㅆ','ㅇ','ㅈ','ㅊ','ㅋ','ㅌ','ㅍ','ㅎ']

    @staticmethod
    def half(v):
        return ''.join(chr(ord(ch) - 0xFEE0) if 0xFF01 <= ord(ch) <= 0xFF5E else (' ' if ch == '\u3000' else ch) for ch in (v or ''))

    @staticmethod
    def full(v):
        return ''.join(chr(ord(ch) + 0xFEE0) if 0x21 <= ord(ch) <= 0x7E else ch for ch in (v or ''))

    @classmethod
    def norm(cls, v):
        out = []
        for ch in cls.half(v):
            c = ord(ch)
            if 0xAC00 <= c <= 0xD7A3:
                i = c - 0xAC00
                out.append(cls._HK.get(cls._HC[i // 588], '') + cls._HK.get(cls._HV[i % 588 // 28], '') + cls._HK.get(cls._HT[i % 28], ''))
            else:
                out.append(cls._HK.get(ch, ch))
        return ''.join(out)

    def match(self, pw, c):
        n = self.norm(pw); L = []
        for v in (n, pw, self.half(pw), self.full(n)):
            if v and v not in L:
                L.append(v)
        return any(self.hash(v, c['s']) == c['h'] for v in L)

    # ---- 기억·잠김 ----
    def trusted(self):
        c, t = self.cfg(), self.d.get('trust')
        return bool(c and t and t.get('h') == c['h'] and (not t.get('until') or t['until'] > time.time()))

    def ok(self):
        c = self.cfg()
        return (not c) or self.trusted()   # 지침 49 (2026-12-10): 들어갈 때마다 묻기

    def rate(self, key='pw', ps=5, pm=30):
        now = time.time(); r = self.d.setdefault('rate', {}).setdefault(key, {})
        if r.get('bot', 0) > now:
            return r['bot'] - now
        t = [x for x in r.get('t', []) if now - x < 60] + [now]
        r['t'] = t[-(pm + 5):]
        if len([x for x in t if now - x < 1]) >= ps or len(t) >= pm:
            r['bot'] = now + 3600; r['t'] = []
        self._save()
        return max(0, r.get('bot', 0) - now)

    def bot_left(self):
        now = time.time()
        return max([0] + [v.get('bot', 0) - now for v in self.d.get('rate', {}).values()])

    def lock_left(self):
        return max(0, self.d.get('fail', {}).get('until', 0) - time.time(), self.bot_left())

    def bio_on(self):
        # 2026-12-22 대표님 지시 (모든 프로그램): 한 번 켠 지문(Windows Hello)은 업데이트·비밀번호 바뀜과 상관없이 그대로 씀
        c, b = self.cfg(), self.d.get('bio')
        return bool(c and isinstance(b, dict) and not b.get('off'))

    def bio_fix(self):
        c, b = self.cfg(), self.d.get('bio')
        if c and isinstance(b, dict) and not b.get('off') and b.get('h') != c['h']:
            b['h'] = c['h']; b['re'] = time.strftime('%Y-%m-%d %H:%M'); self._save()

    # ---- 비밀번호 두 번 창 ----
    @staticmethod
    def _noclip(e, say=None):
        """비밀번호 칸 복사·잘라내기·붙여넣기·오른쪽 단추 막기 (2026-12-10)"""
        def blk(ev=None):
            try:
                (say or (lambda t: None))('⚠ 비밀번호 칸은 복사·붙여넣기를 막아 두었습니다. 직접 쳐 주세요')
            except Exception:
                pass
            return 'break'
        for seq in ('<<Copy>>', '<<Cut>>', '<<Paste>>', '<<PasteSelection>>', '<Control-c>', '<Control-x>', '<Control-v>',
                    '<Control-C>', '<Control-X>', '<Control-V>', '<Shift-Insert>', '<Control-Insert>', '<Button-2>', '<Button-3>'):
            try:
                e.bind(seq, blk)
            except Exception:
                pass
        try:
            e.configure(exportselection=False)
        except Exception:
            pass

    def need(self, parent, what='', full=False):
        if self.ok():
            return True
        return self._ask(parent, what, full)

    def _ask(self, parent, what, full):
        c = self.cfg(); res = {'ok': False}
        w = tk.Toplevel(parent); w.title('🔐 관리자 확인'); w.resizable(False, False)
        w._alk_lock = True  # 2026-12-11 잠금 창 표시: 프로그램의 '하던 일' 검사에서 빼서 잠금 화면에서도 자동 업데이트
        try:
            w.transient(parent); w.grab_set(); w.attributes('-topmost', True)
        except Exception:
            pass
        f = tk.Frame(w, padx=18, pady=14); f.pack()
        tk.Label(f, text='🔐 관리자 확인', font=(self.font[0], 15, 'bold')).pack(anchor='w')
        tk.Label(f, text=self.name + (' · ' + what if what else '') + '\n관리자만 쓰는 기능입니다. 관리자 비밀번호를 두 번 넣어 주세요.',
                 font=self.font, justify='left', fg='#444').pack(anchor='w', pady=(2, 8))
        if self.bio_on():
            tk.Button(f, text='👆 Windows Hello(지문·얼굴)로 열기', font=(self.font[0], 13, 'bold'), bg='#2b5fa8', fg='white',
                      relief=tk.FLAT, padx=10, pady=6, command=lambda: bio()).pack(fill=tk.X, pady=(0, 6))
        tk.Label(f, text='관리자 비밀번호', font=self.font).pack(anchor='w')
        p1 = tk.Entry(f, show='●', font=(self.font[0], 15), width=26); p1.pack(fill=tk.X)
        tk.Label(f, text='한 번 더', font=self.font).pack(anchor='w', pady=(6, 0))
        p2 = tk.Entry(f, show='●', font=(self.font[0], 15), width=26); p2.pack(fill=tk.X)
        self._noclip(p1, lambda t: msg.config(text=t)); self._noclip(p2, lambda t: msg.config(text=t))
        see = tk.BooleanVar()
        tk.Checkbutton(f, text='비밀번호 보기', variable=see, font=self.font,
                       command=lambda: [e.config(show='' if see.get() else '●') for e in (p1, p2)]).pack(anchor='w')
        tf = tk.Frame(f); tf.pack(anchor='w', pady=(4, 0))
        tk.Label(tf, text='이 기기 기억하기', font=self.font).pack(side=tk.LEFT)
        opts = [('계속 (관리자 본인 기기)', -1), ('30일', 30), ('7일', 7), ('1일', 1), ('하지 않음 (열 때마다 묻기)', 0)]
        tv = tk.StringVar(value=opts[4][0])   # 지침 49: 처음부터 [하지 않음]
        ttk.Combobox(tf, textvariable=tv, values=[o[0] for o in opts], state='readonly', width=24, font=self.font).pack(side=tk.LEFT, padx=6)
        msg = tk.Label(f, text='', font=(self.font[0], 12, 'bold'), fg='#c0392b', wraplength=380, justify='left'); msg.pack(anchor='w', pady=6)
        tk.Button(f, text='👆 지문 추가', font=self.font, command=lambda: (self.add_finger(w), msg.config(text='지문을 등록한 뒤 비밀번호를 두 번 넣어 들어오면 바로 지문으로 열기가 켜집니다'))).pack(anchor='w', pady=(0, 6))
        bf = tk.Frame(f); bf.pack(fill=tk.X)
        go = tk.Button(bf, text='🔓 들어가기', font=(self.font[0], 13, 'bold'), bg='#2e7d32', fg='white', relief=tk.FLAT, padx=12, pady=6)
        go.pack(side=tk.LEFT, expand=True, fill=tk.X)
        tk.Button(bf, text='🚪 나가기' if full else '닫기', font=self.font, bg='#777', fg='white', relief=tk.FLAT, padx=12, pady=6,
                  command=lambda: close()).pack(side=tk.LEFT, padx=(8, 0))

        def keep():
            days = dict(opts).get(tv.get(), 0)
            if days:
                self.d['trust'] = {'h': c['h'], 'until': 0 if days < 0 else time.time() + days * 86400, 'days': days}
            else:
                self.d.pop('trust', None)

        def done():
            self.d['fail'] = {}; self.unlocked = True; keep(); self._save(); self.bio_fix(); res['ok'] = True; w.destroy()
            if not self.bio_on() and self.d.pop('wantBio', None):
                self._save(); parent.after(400, lambda: self.bio_enroll(parent))
            elif not self.bio_on() and self.d.get('bioAsked') != c['h']:
                self.d['bioAsked'] = c['h']; self._save()
                parent.after(400, lambda: self._offer_bio(parent))

        def close():
            w.destroy()

        def tick():
            if not w.winfo_exists():
                return
            L = self.lock_left()
            if L > 0:
                s = int(L) + 1
                msg.config(text=('⛔ 사람이 할 수 없는 빠르기로 계속 시도해 기계 접근으로 보고 막았습니다. ' if self.bot_left() > 0 else
                                 '⛔ 비밀번호를 %d번 틀려 ' % c['n']) + '%d분 %d초 동안 넣을 수 없습니다' % (s // 60, s % 60))
                go.config(state=tk.DISABLED)
            elif str(go['state']) == 'disabled':
                msg.config(text=''); go.config(state=tk.NORMAL)
            w.after(1000, tick)

        def try_go(e=None):
            if self.lock_left() > 0:
                return
            if self.rate('pw') > 0:
                return
            ra = p1.get(); a, b = self.norm(ra), self.norm(p2.get())
            if not a or not b:
                msg.config(text='두 칸 모두 넣어 주세요'); return
            if a == b and self.match(ra, c):
                done(); return
            fl = self.d.setdefault('fail', {}); fl['n'] = fl.get('n', 0) + 1
            p1.delete(0, tk.END); p2.delete(0, tk.END)
            if fl['n'] >= c['n']:
                fl['n'] = 0; fl['until'] = time.time() + c['m'] * 60
            else:
                msg.config(text='%s (%d/%d번 틀림, %d번 틀리면 %d분 동안 막힘)' % ('두 칸의 비밀번호가 서로 다릅니다' if a != b else '비밀번호가 맞지 않습니다', fl['n'], c['n'], c['n'], c['m']))
            self._save(); p1.focus_set()

        def bio():
            if self.lock_left() > 0:
                return
            msg.config(text='Windows Hello 창을 확인해 주세요…')
            def run():
                r = _hello('ask', self.name + ' 관리자 확인')
                w.after(0, lambda: done() if r == 'Verified' else msg.config(text='지문으로 열지 못했습니다 (%s). 비밀번호로 열어 주세요' % (r or '취소')))
            threading.Thread(target=run, daemon=True).start()

        go.config(command=try_go); p2.bind('<Return>', try_go); p1.bind('<Return>', lambda e: p2.focus_set())
        w.protocol('WM_DELETE_WINDOW', close)
        tick(); p1.focus_set()
        if self.bio_on():
            w.after(300, bio)
        parent.wait_window(w)
        return res['ok']

    def _offer_bio(self, parent):
        if _hello('can') != 'Available':
            return
        if messagebox.askyesno('👆 지문으로 열기', '다음부터 이 PC에서는 비밀번호 두 번 대신 Windows Hello(지문·얼굴·PIN)로 관리자 기능을 열까요?\n나중에 [🔐 관리자 비밀번호]에서 켜고 끌 수 있습니다.', parent=parent):
            self.bio_enroll(parent)

    def add_finger(self, parent=None):
        """2026-12-10 [👆 지문 추가]: Windows 지문 등록 화면을 바로 열고, 다음에 비밀번호로 들어오면 곧바로 Windows Hello 켜기"""
        self.d['wantBio'] = 1; self._save()
        ok = False
        if os.name == 'nt':
            for u in ('ms-settings:signinoptions-launchfingerprintenrollment', 'ms-settings:signinoptions'):
                try:
                    os.startfile(u); ok = True; break
                except Exception:
                    pass
        messagebox.showinfo('👆 지문 추가', 'Windows 지문 등록 화면을 열었습니다. 손가락을 더 등록한 뒤 돌아와 비밀번호로 한 번 들어오면 바로 Windows Hello(지문)로 열기가 켜집니다.' if ok else
                            'Windows 설정 > 계정 > 로그인 옵션 > 지문 인식(Windows Hello)에서 [다른 손가락 추가]를 눌러 주세요.', parent=parent)

    def bio_enroll(self, parent):
        if _hello('can') != 'Available':
            messagebox.showinfo('지문으로 열기', '이 PC에서는 Windows Hello를 쓸 수 없습니다. 윈도우 설정 > 계정 > 로그인 옵션에서 먼저 켜 주세요.', parent=parent)
            return False
        if _hello('ask', self.name + ' 지문 등록') != 'Verified':
            return False
        self.d['bio'] = {'h': self.cfg()['h'], 'at': time.strftime('%Y-%m-%d %H:%M')}; self._save()
        messagebox.showinfo('지문으로 열기', '✔ 이 PC에서 다음부터 Windows Hello로 관리자 기능이 열립니다.', parent=parent)
        return True

    # ---- 열 때 묻기 ----
    # ---- 2026-12-11 대표님 지시 (모든 프로그램): 업데이트 통행증 ----
    # 프로그램 잠금을 한 번 연 뒤에는 업데이트를 한 번 누르든 연달아 누르든 다시 묻지 않음 (처음 켤 때만 물음).
    # 업데이트로 다시 켜기 바로 전에 upd_pass() → 10분짜리 통행증 (몇 번이고 씀, 비밀번호를 바꾸면 맞지 않아 다시 물음)
    def upd_pass(self):
        c = self.cfg()
        if not c or not c.get('open') or not (self.unlocked or self.ok()):
            return
        self.d['updpass'] = {'t': time.time(), 'h': c['h']}
        self._save()

    def upd_pass_ok(self):
        c, p = self.cfg(), self.d.get('updpass')
        if not (c and isinstance(p, dict)):
            return False
        age = time.time() - float(p.get('t', 0) or 0)
        if p.get('h') == c['h'] and 0 <= age < 600:
            return True
        if age >= 600 or age < 0:
            self.d.pop('updpass', None)
            self._save()
        return False

    def gate(self, parent):
        c = self.cfg()
        if not c or not c.get('open') or self.ok():
            return True
        if self.upd_pass_ok():
            self.unlocked = True
            return True
        r = self._ask(parent, '프로그램 열기', True)
        self.unlocked = self.unlocked or r
        return r

    # ---- 설정 창 ----
    def open_settings(self, parent):
        c = self.cfg()
        if c and not self.need(parent, '관리자 비밀번호 설정'):
            return
        w = tk.Toplevel(parent); w.title('🔐 관리자 비밀번호'); w.resizable(False, False)
        try:
            w.transient(parent); w.grab_set()
        except Exception:
            pass
        f = tk.Frame(w, padx=18, pady=14); f.pack()
        _ct = []  # 2026-12-24 저장 안 함 경고: 위·아래 [닫기]는 고친 것이 있으면 먼저 묻습니다
        tk.Button(f, text='닫기', command=lambda: _ct[0](), font=self.font).pack(anchor='e')
        tk.Label(f, text='🔐 관리자 비밀번호', font=(self.font[0], 15, 'bold')).pack(anchor='w')
        tk.Label(f, text=self.name + '의 관리자 기능(⚠ 표시)은 이 비밀번호를 두 번 넣어야 열립니다.\n정해 둔 횟수만큼 틀리면 정해 둔 시간 동안 넣을 수 없습니다.\n'
                 '사람이 할 수 없는 빠르기(1초 5번, 1분 30번)로 넣으면 60분 막습니다.\n비밀번호를 잊으면 관리자 기능을 쓸 수 없습니다. 종이에 적어 두십시오.',
                 font=self.font, justify='left', fg='#444').pack(anchor='w', pady=4)
        tk.Label(f, text='지금: ' + ('켜짐 (%d번 틀리면 %d분 막힘)' % (c['n'], c['m']) if c else '꺼짐 (아직 정하지 않음)'),
                 font=(self.font[0], 12, 'bold')).pack(anchor='w', pady=4)
        tk.Label(f, text='새 비밀번호' + (' (횟수·시간만 바꾸려면 비워 두기)' if c else ' (4자 이상)'), font=self.font).pack(anchor='w')
        n1 = tk.Entry(f, show='●', font=(self.font[0], 15)); n1.pack(fill=tk.X)
        tk.Label(f, text='새 비밀번호 한 번 더', font=self.font).pack(anchor='w', pady=(6, 0))
        n2 = tk.Entry(f, show='●', font=(self.font[0], 15)); n2.pack(fill=tk.X)
        self._noclip(n1); self._noclip(n2)
        rf = tk.Frame(f); rf.pack(anchor='w', pady=8)
        nv = tk.StringVar(value='%d번' % (c['n'] if c else 5)); mv = tk.StringVar(value='%d분' % (c['m'] if c else 10))
        tk.Label(rf, text='틀린 횟수', font=self.font).pack(side=tk.LEFT)
        ttk.Combobox(rf, textvariable=nv, values=['%d번' % i for i in range(1, 11)], state='readonly', width=5, font=self.font).pack(side=tk.LEFT, padx=4)
        tk.Label(rf, text='틀리면  잠금 시간', font=self.font).pack(side=tk.LEFT)
        ttk.Combobox(rf, textvariable=mv, values=['%d분' % i for i in range(1, 11)], state='readonly', width=5, font=self.font).pack(side=tk.LEFT, padx=4)
        tk.Label(rf, text='동안 못 들어옴', font=self.font).pack(side=tk.LEFT)
        ov = tk.BooleanVar(value=bool(c and c.get('open')))
        tk.Checkbutton(f, text='프로그램을 열 때도 비밀번호 묻기 (프로그램 전체 잠금)', variable=ov, font=self.font).pack(anchor='w')
        if c:
            bf0 = tk.LabelFrame(f, text='👆 이 PC에서 Windows Hello(지문·얼굴)로 열기: ' + ('켜짐' if self.bio_on() else '꺼짐'), font=self.font, padx=8, pady=6)
            bf0.pack(fill=tk.X, pady=6)
            if self.bio_on():
                tk.Button(bf0, text='지문으로 열기 끄기', font=self.font, command=lambda: (self.d.pop('bio', None), self._save(), w.destroy())).pack(anchor='w')
            else:
                tk.Button(bf0, text='👆 지문으로 열기 켜기', font=self.font, bg='#2b5fa8', fg='white',
                          command=lambda: (self.bio_enroll(w), w.destroy())).pack(anchor='w')
            tk.Button(bf0, text='👆 지문 추가 (손가락 더 등록)', font=self.font, command=lambda: self.add_finger(w)).pack(anchor='w', pady=(4, 0))
            if self.trusted():
                tk.Button(f, text='이 PC 기억 지우기 (다음부터 다시 묻기)', font=self.font,
                          command=lambda: (self.d.pop('trust', None), setattr(self, 'unlocked', False), self._save(), w.destroy())).pack(anchor='w', pady=4)

        def save():
            a, b = self.norm(n1.get()), self.norm(n2.get())
            if not c and len(a) < 4:
                messagebox.showwarning('관리자 비밀번호', '새 비밀번호를 4자 이상 넣어 주세요', parent=w); return
            if a and len(a) < 4:
                messagebox.showwarning('관리자 비밀번호', '새 비밀번호는 4자 이상입니다', parent=w); return
            if a != b:
                messagebox.showwarning('관리자 비밀번호', '새 비밀번호 두 칸이 서로 다릅니다', parent=w); return
            x = dict(c or {})
            if a:
                x['s'] = base64.b64encode(os.urandom(16)).decode(); x['h'] = self.hash(a, x['s'])
            x['n'] = int(nv.get().rstrip('번')); x['m'] = int(mv.get().rstrip('분')); x['open'] = bool(ov.get())
            x['at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
            if self.d.get('trust'):
                self.d['trust']['h'] = x['h']
            self.d['cfg'] = x; self.d['fail'] = {}; self.unlocked = True; self._save(); w.destroy()
            messagebox.showinfo('관리자 비밀번호', '✔ 저장했습니다 (%d번 틀리면 %d분 막힘). ⚠ 관리자 기능은 이제 두 번 넣어야 열립니다.' % (x['n'], x['m']), parent=parent)

        def off():
            if messagebox.askyesno('비밀번호 끄기', '관리자 비밀번호를 끌까요? 그러면 누구나 ⚠ 관리자 기능을 쓸 수 있습니다.', parent=w):
                for k in ('cfg', 'bio', 'trust'):
                    self.d.pop(k, None)
                self._save(); w.destroy()

        bb = tk.Frame(f); bb.pack(fill=tk.X, pady=(8, 0))
        # 단추 자리 통일(2026-12-24): 되돌리기 어려운 [비밀번호 끄기]는 맨 왼쪽, 오른쪽 끝은 … [💾 저장] [닫기]
        if c:
            tk.Button(bb, text='비밀번호 끄기', font=self.font, command=off).pack(side=tk.LEFT)
        _pw = lambda x: ('●' * min(len(x), 8)) if x else '(빈 칸)'
        _ct.append(sw_guard(w, lambda: {'새 비밀번호': _pw(n1.get()), '새 비밀번호 한 번 더': _pw(n2.get()), '틀린 횟수': nv.get(), '잠금 시간': mv.get(),
                                         '프로그램을 열 때도 비밀번호 묻기': '켬' if ov.get() else '끔'}, save))
        tk.Button(bb, text='닫기', font=self.font, command=lambda: _ct[0]()).pack(side=tk.RIGHT)
        tk.Button(bb, text='💾 저장', font=(self.font[0], 13, 'bold'), bg='#2e7d32', fg='white', relief=tk.FLAT, padx=14, pady=5, command=save).pack(side=tk.RIGHT, padx=(0, 8))
        n1.focus_set()
