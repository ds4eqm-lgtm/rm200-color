# -*- coding: utf-8 -*-
"""공통 고친 이력 (파이썬·tkinter PC 프로그램용) — 대표님 프로젝트 지침 50, 2026-12-10
hist.js 와 같은 방식: 넣고·고치고·지울 때마다 누가·언제(초까지)·무엇을·바뀌기 전 → 바뀐 뒤,
[◀ 뒤로 되돌리기]·[앞으로 되돌리기 ▶] 두 방향, 줄마다 [◀ 이 고침 전으로 뒤로 되돌리기](그 뒤 고침까지), 알림·미리 보기 연월일 시분초.

쓰는 법
  H = HistLog(path, who=lambda: 'PC 이름', remote=(get_fn, put_fn) 또는 None, max_n=1000)
  H.record(kind, before, after, what='', depth=2, extra=None)   # 바뀐 것만 남김
  H.revert_entries(entries)  → {kind: [(path, value, ia), ...]} 거꾸로 넣을 값 목록 (프로그램이 자기 자료에 set_at)
  open_window(root, H, title, on_undo(entries,label), names=...)   # 이력 창
"""
import json
import os
import threading
import time
import uuid


def _clone(x):
    return None if x is None else json.loads(json.dumps(x, ensure_ascii=False))


def _J(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def when(t):
    """2026-12-10 오후 05시 24분 00초 (t 는 ms)"""
    lt = time.localtime(t / 1000.0)
    h = lt.tm_hour
    return "%04d.%02d.%02d %s %02d시 %02d분 %02d초" % (
        lt.tm_year, lt.tm_mon, lt.tm_mday, "오전" if h < 12 else "오후", (h % 12) or 12, lt.tm_min, lt.tm_sec)


def _id_arr(a):
    return (isinstance(a, list) and len(a) > 0 and all(isinstance(x, dict) and x.get("id") not in (None, "") for x in a)
            and len(set(str(x["id"]) for x in a)) == len(a))


def _kids(v):
    if isinstance(v, list) and not v:
        return []
    if isinstance(v, dict):
        return [(k, v[k], None) for k in v]
    if _id_arr(v):
        return [({"id": x["id"]}, x, i) for i, x in enumerate(v)]
    return None


def _sk(s):
    return "#" + str(s["id"]) if isinstance(s, dict) else str(s)


def diff(a, b, depth=2, ignore=(), _p=None, _out=None, _ix=None):
    p = _p or []
    out = [] if _out is None else _out
    if _J(a) == _J(b):
        return out
    if isinstance(a, dict) and isinstance(b, dict) and ignore:
        if _J({k: v for k, v in a.items() if k not in ignore}) == _J({k: v for k, v in b.items() if k not in ignore}):
            return out
    ka = None if a is None else _kids(a)
    kb = None if b is None else _kids(b)
    if len(p) >= depth or ka is None or kb is None or isinstance(a, list) != isinstance(b, list):
        c = {"p": p, "a": _clone(a), "b": _clone(b)}
        if _ix:
            if _ix[0] is not None:
                c["ia"] = _ix[0]
            if _ix[1] is not None:
                c["ib"] = _ix[1]
        out.append(c)
        return out
    m = {}
    order = []
    for k, v, i in ka:
        m[_sk(k)] = [k, v, None, i, None]
        order.append(_sk(k))
    for k, v, i in kb:
        s = _sk(k)
        if s in m:
            m[s][2] = v
            m[s][4] = i
        else:
            m[s] = [k, None, v, None, i]
            order.append(s)
    for s in order:
        k, va, vb, ia, ib = m[s]
        diff(va, vb, depth, ignore, p + [k], out, (ia, ib))
    return out


def get_at(o, p):
    c = o
    for s in p:
        if c is None:
            return None
        if isinstance(s, dict):
            c = next((x for x in c if isinstance(x, dict) and str(x.get("id")) == str(s["id"])), None) if isinstance(c, list) else None
        else:
            c = c.get(s) if isinstance(c, dict) else None
    return c


def set_at(o, p, v, ix=None):
    """v 가 None 이면 지움. 맨 위(p 가 빔)면 v 를 돌려줌."""
    if not p:
        return _clone(v)
    c = o
    for i in range(len(p) - 1):
        s, nx = p[i], p[i + 1]
        if isinstance(s, dict):
            n = next((x for x in c if isinstance(x, dict) and str(x.get("id")) == str(s["id"])), None)
            if n is None:
                n = {"id": s["id"]}
                c.append(n)
        else:
            n = c.get(s)
            if n is None:
                n = [] if isinstance(nx, dict) else {}
                c[s] = n
        c = n
    s = p[-1]
    if isinstance(s, dict):
        i = next((j for j, x in enumerate(c) if isinstance(x, dict) and str(x.get("id")) == str(s["id"])), -1)
        if v is None:
            if i >= 0:
                c.pop(i)
        elif i >= 0:
            c[i] = _clone(v)
        elif ix is not None and ix <= len(c):
            c.insert(ix, _clone(v))
        else:
            c.append(_clone(v))
    elif v is None:
        c.pop(s, None)
    else:
        c[s] = _clone(v)
    return o


def kind_of(c):
    return "add" if c.get("a") is None else "del" if c.get("b") is None else "edit"


KIND = {"add": "넣음", "edit": "고침", "del": "지움"}


def brief(v):
    if v is None or v == "":
        return "(없음)"
    if isinstance(v, bool):
        return "예" if v else "아니오"
    if isinstance(v, (int, float)):
        return str(round(v, 3)) if isinstance(v, float) else str(v)
    if isinstance(v, str):
        return v if len(v) <= 80 else v[:80] + "…"
    if isinstance(v, list):
        if len(v) == 3 and all(isinstance(x, (int, float)) for x in v):
            return "L %.2f a %.2f b %.2f" % tuple(v)
        return "%d개" % len(v)
    for k in ("name", "title", "lot", "date", "no", "code"):
        if v.get(k) not in (None, ""):
            return str(v[k])[:60]
    return ", ".join("%s %s" % (k, brief(x)) for k, x in list(v.items())[:3] if not isinstance(x, (dict, list))) or "{…}"


def undone_set(log):
    """되돌려진 줄 id. 뒤에서부터: 안 되돌려진 되돌림만 대상을 되돌린 것으로 셈."""
    s = set()
    for e in reversed(log):
        if e["id"] in s:
            continue
        for u in e.get("u") or []:
            s.add(u)
    return s


class HistLog:
    def __init__(self, path, who, remote=None, max_n=1000, dev="PC"):
        self.path, self.who, self.remote, self.max_n, self.dev = path, who, remote, max_n, dev
        self.log = []
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.log = json.load(f).get("log", [])
        except Exception:
            self.log = []

    def _save_local(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"log": self.log[-self.max_n:]}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception:
            pass

    def record(self, kind, before, after, what="", depth=2, extra=None, ignore=()):
        ch = diff(before, after, depth, ignore)
        if not ch:
            return None
        try:
            who = self.who()
        except Exception:
            who = self.dev
        e = {"id": "p" + uuid.uuid4().hex[:10], "t": int(time.time() * 1000), "who": who or self.dev, "dev": self.dev,
             "k": kind, "w": what or "", "ch": ch}
        if extra:
            e.update(extra)
        if getattr(self, "next_extra", None):
            e.update(self.next_extra)
            self.next_extra = None
        with self.lock:
            self.log.append(e)
            self.log = self.log[-self.max_n:]
            self._save_local()
        if self.remote:
            threading.Thread(target=self._push, args=([e],), daemon=True).start()
        return e

    def _push(self, entries):
        """공용 이력 문서에 덧붙임 (같은 id 는 한 번만)."""
        get_fn, put_fn = self.remote
        for _ in range(5):
            try:
                data, upd = get_fn()
                L = (data or {}).get("log", []) if isinstance(data, dict) else []
                have = set(x.get("id") for x in L)
                L = L + [x for x in entries if x["id"] not in have]
                L = L[-self.max_n:]
                r = put_fn({"log": L}, upd)
                if r is not False:
                    return True
            except Exception:
                pass
            time.sleep(0.5)
        return False

    def pull(self):
        """공용 이력과 합침 (다른 PC·모바일 폰에서 고친 것도 보이게)."""
        if not self.remote:
            return False
        try:
            data, upd = self.remote[0]()
        except Exception:
            return False
        L = (data or {}).get("log", []) if isinstance(data, dict) else []
        with self.lock:
            have = set(x["id"] for x in self.log)
            mine = [x for x in self.log if x["id"] not in set(y.get("id") for y in L)]
            merged = sorted([x for x in L if isinstance(x, dict) and x.get("id")] + mine, key=lambda x: x.get("t", 0))
            changed = len(merged) != len(self.log) or any(x["id"] not in have for x in merged)
            self.log = merged[-self.max_n:]
            self._save_local()
        if mine:
            threading.Thread(target=self._push, args=(mine,), daemon=True).start()
        return changed

    def rows(self):
        U = undone_set(self.log)
        return [(e, e["id"] in U) for e in reversed(self.log)]

    def last_action(self, kinds=None):
        U = undone_set(self.log)
        for e in reversed(self.log):
            if e.get("u") or e["id"] in U:
                continue
            if kinds and e.get("k") not in kinds:
                continue
            return e
        return None

    # 지침 51·52·53 (2026-12-11): [◀ 뒤로 되돌리기] [앞으로 되돌리기 ▶] 두 방향, 연월일 시분초
    def back_next(self, kinds=None):
        return self.last_action(kinds)

    def fwd_next(self):
        """가장 최근에 뒤로 되돌린 줄 (그 뒤 새로 고친 것이 있으면 None)."""
        U = undone_set(self.log)
        for e in reversed(self.log):
            if e["id"] in U or e.get("fw"):
                continue
            return e if e.get("u") else None
        return None

    def orig_of(self, u):
        L = [x for x in self.log if x["id"] in (u.get("u") or [])]
        return min(L, key=lambda x: x.get("t", 0)) if L else None

    def peek(self):
        b, f = self.back_next(), self.fwd_next()
        o = self.orig_of(f) if f else None
        return ("「%s」 (고친 시각 %s)" % (b.get("w", ""), when(b["t"])) if b else "",
                "「%s」 (처음 고친 시각 %s, 뒤로 되돌린 시각 %s)" % (orig_w(f.get("w", "")), when(o["t"]) if o else "모름", when(f["t"])) if f else "")

    def since(self, eid, kinds=None):
        """그 줄과 그 뒤 줄 가운데 아직 효과가 남은 것 (서로 되돌린 짝은 뺌)."""
        i = next((j for j, e in enumerate(self.log) if e["id"] == eid), -1)
        if i < 0:
            return []
        R = self.log[i:]
        ids = set(e["id"] for e in R)
        pair = set()
        for y in R:
            for t in y.get("u") or []:
                if t in ids:
                    pair.add(t)
                    pair.add(y["id"])
        return [e for e in R if e["id"] not in pair and (not kinds or e.get("k") in kinds)]

    @staticmethod
    def apply_reverse(data, entries):
        """entries(시간순)를 최근 것부터 바뀌기 전 값으로 되돌린 자료를 돌려줌."""
        for e in sorted(entries, key=lambda x: x.get("t", 0), reverse=True):
            for c in reversed(e.get("ch", [])):
                r = set_at(data, c["p"], c.get("a"), c.get("ia"))
                if not c["p"]:
                    data = r
        return data


def orig_w(w):
    import re
    w = re.sub(r"^(↶|◀|↷|▶) ?(직전 취소: |뒤로 되돌림: |다시 하기: |앞으로 되돌림: )?", "", w or "")
    return re.sub(r" \((그 기록을 고친|처음 고친) 시각 [^)]*\)$", "", w)


def detail_lines(e, names=None):
    names = names or {}
    out = []
    for c in e.get("ch", []):
        p = c["p"]
        k = kind_of(c)
        where = " › ".join(names.get(str(s), str(s)) if not isinstance(s, dict) else "#" + str(s["id"]) for s in (p[:-1] if k != "edit" and len(p) > 1 else p))
        a, b = c.get("a"), c.get("b")
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                if _J(a.get(key)) != _J(b.get(key)):
                    out.append("%s › %s: %s → %s" % (where, names.get(key, key), brief(a.get(key)), brief(b.get(key))))
        else:
            out.append("%s: %s → %s" % (where, brief(a), brief(b)))
    return out


def open_window(root, H, title, on_undo, names=None, can=None):
    """이력 창. on_undo(entries, label, redo=False) 가 실제로 되돌림. can(e) 가 False 면 되돌리기 단추를 숨김."""
    import tkinter as tk
    from tkinter import messagebox
    w = tk.Toplevel(root)
    w.title("📜 " + title)
    w.geometry("860x640")
    top = tk.Frame(w)
    top.pack(fill="x", padx=8, pady=6)
    tk.Label(top, text="📜 " + title, font=("맑은 고딕", 14, "bold")).pack(side="left")
    tk.Button(top, text="닫기 ✕", command=w.destroy, bg="#777", fg="white").pack(side="right")
    tk.Label(w, text="넣고·고치고·지운 것이 모두 남습니다. 누가·언제(초까지)·무엇을, 바뀌기 전 → 바뀐 뒤. "
                     "[◀ 이 고침 전으로 뒤로 되돌리기]는 그 고침과 그 뒤 고침을 한꺼번에 되돌립니다. 되돌린 것도 남습니다.",
             wraplength=820, justify="left", fg="#555").pack(fill="x", padx=8)
    bar = tk.Frame(w)
    bar.pack(fill="x", padx=8, pady=4)
    q = tk.StringVar()

    say = tk.StringVar()

    def undo_last():
        e = H.last_action()
        if not e:
            messagebox.showinfo("◀ 뒤로 되돌리기", "뒤로 되돌릴 고침이 없습니다.", parent=w)
            return
        if not messagebox.askyesno("◀ 뒤로 되돌리기", "뒤로 되돌릴까요? 아래 고침이 되돌아갑니다.\n\n고친 시각 %s · %s\n「%s」" % (when(e["t"]), e.get("who", ""), e.get("w", "")), parent=w):
            return
        on_undo([e], "◀ 뒤로 되돌림: %s (그 기록을 고친 시각 %s)" % (e.get("w", ""), when(e["t"])))
        say.set("◀ 뒤로 되돌렸습니다: %s · 그 기록을 고친 시각 %s" % (e.get("w", ""), when(e["t"])))
        draw()

    def fwd_last():
        f = H.fwd_next()
        if f:
            redo(f)
        else:
            messagebox.showinfo("앞으로 되돌리기 ▶", "앞으로 되돌릴 것이 없습니다.", parent=w)

    tk.Button(bar, text="◀ 뒤로 되돌리기", command=undo_last, bg="#b3541e", fg="white").pack(side="left")
    bF = tk.Button(bar, text="앞으로 되돌리기 ▶", command=fwd_last, bg="#2e7d32", fg="white")
    bF.pack(side="left", padx=4)
    tk.Label(bar, text="  찾기").pack(side="left")
    ent = tk.Entry(bar, textvariable=q, width=40)
    ent.pack(side="left", fill="x", expand=True)
    cnt = tk.Label(bar, text="", fg="#666")
    cnt.pack(side="left", padx=6)
    pk = tk.Label(w, text="", fg="#333", anchor="w", justify="left", wraplength=820)
    pk.pack(fill="x", padx=8)
    tk.Label(w, textvariable=say, fg="#b3541e", anchor="w", justify="left", wraplength=820, font=("맑은 고딕", 10, "bold")).pack(fill="x", padx=8)
    outer = tk.Frame(w)
    outer.pack(fill="both", expand=True, padx=8)
    cv = tk.Canvas(outer, highlightthickness=0)
    sb = tk.Scrollbar(outer, orient="vertical", command=cv.yview)
    inner = tk.Frame(cv)
    inner.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
    _iw = cv.create_window((0, 0), window=inner, anchor="nw")
    cv.bind("<Configure>", lambda e: cv.itemconfigure(_iw, width=e.width))
    cv.configure(yscrollcommand=sb.set)
    cv.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")
    cv.bind_all("<MouseWheel>", lambda e: cv.yview_scroll(int(-e.delta / 120), "units") if w.winfo_exists() else None)
    bot = tk.Frame(w)
    bot.pack(fill="x", padx=8, pady=6)
    tk.Button(bot, text="닫기 ✕", command=w.destroy, bg="#777", fg="white").pack(side="right")

    def to_point(e):
        L = H.since(e["id"])
        L = [x for x in L if not x.get("u")] + [x for x in L if x.get("u")]
        S = sorted(H.since(e["id"]), key=lambda x: x.get("t", 0), reverse=True)
        lst = "\n".join("· %s  「%s」" % (when(x["t"]), x.get("w", "")) for x in S[:25]) + ("\n… 그 밖에 %d가지" % (len(S) - 25) if len(S) > 25 else "")
        if not messagebox.askyesno("◀ 이 고침 전으로 뒤로 되돌리기", "아래 고침이 뒤로 되돌아갑니다 (최근 것부터):\n%s\n\n되돌린 것도 이력에 초까지 남고 [앞으로 되돌리기 ▶]로 다시 살릴 수 있습니다." % lst, parent=w):
            return
        on_undo(H.since(e["id"]), "◀ 뒤로 되돌림 (%d가지): %s 「%s」 전으로" % (len(S), when(e["t"]), e.get("w", "")))
        say.set("◀ 뒤로 되돌렸습니다 (%d가지): %s 「%s」 전으로" % (len(S), when(e["t"]), e.get("w", "")))
        draw()

    def redo(e):
        o = H.orig_of(e)
        t0 = when(o["t"]) if o else "모름"
        if not messagebox.askyesno("앞으로 되돌리기 ▶", "앞으로 되돌릴까요? 아래 것이 다시 살아납니다.\n\n「%s」\n처음 고친 시각 %s\n뒤로 되돌린 시각 %s" % (orig_w(e.get("w", "")), t0, when(e["t"])), parent=w):
            return
        H.next_extra = {"fw": 1}
        try:
            on_undo([e], "▶ 앞으로 되돌림: %s (처음 고친 시각 %s, 뒤로 되돌린 시각 %s)" % (orig_w(e.get("w", "")), t0, when(e["t"])), True)
        except TypeError:
            on_undo([e], "▶ 앞으로 되돌림: %s (처음 고친 시각 %s, 뒤로 되돌린 시각 %s)" % (orig_w(e.get("w", "")), t0, when(e["t"])))
        H.next_extra = None
        say.set("앞으로 되돌렸습니다 ▶ %s · 처음 고친 시각 %s · 뒤로 되돌린 시각 %s" % (orig_w(e.get("w", "")), t0, when(e["t"])))
        draw()

    def draw(*_):
        for c in inner.winfo_children():
            c.destroy()
        f = q.get().strip()
        rows = H.rows()
        shown = 0
        for e, off in rows:
            lines = detail_lines(e, names)
            txt = e.get("w", "") + " " + e.get("who", "") + " " + when(e["t"]) + " " + " ".join(lines)
            if f and f not in txt:
                continue
            shown += 1
            if shown > 300:
                break
            fr = tk.Frame(inner, bd=1, relief="groove")
            fr.pack(fill="x", pady=2, ipadx=4, ipady=2)
            kinds = set(kind_of(c) for c in e.get("ch", []))
            tag = "앞으로" if e.get("fw") else "뒤로" if e.get("u") else KIND.get(kinds.pop(), "고침") if len(kinds) == 1 else "고침"
            fg = "#999" if off else "#222"
            tk.Label(fr, text="[%s] %s%s" % (tag, e.get("w", "") or (lines[0] if lines else ""), "  (되돌려짐)" if off else ""),
                     font=("맑은 고딕", 11, "bold"), fg=fg, anchor="w", justify="left", wraplength=780).pack(fill="x")
            tk.Label(fr, text="%s · %s" % (when(e["t"]), e.get("who", "")), fg="#666", anchor="w").pack(fill="x")
            for ln in lines[:8]:
                tk.Label(fr, text="   " + ln, fg="#1b4f72" if not off else "#999", anchor="w", justify="left", wraplength=780).pack(fill="x")
            bf = tk.Frame(fr)
            bf.pack(fill="x")
            ok = can(e) if can else True
            if not off and ok and not e.get("u"):
                tk.Button(bf, text="◀ 이 고침 전으로 뒤로 되돌리기", bg="#b3541e", fg="white", command=lambda e=e: to_point(e)).pack(side="left")
            if not off and ok and e.get("u") and not e.get("fw"):
                tk.Button(bf, text="이것 앞으로 되돌리기 ▶", bg="#2e7d32", fg="white", command=lambda e=e: redo(e)).pack(side="left")
            if shown % 6 == 0:
                tk.Button(inner, text="닫기 ✕", command=w.destroy, bg="#777", fg="white").pack(anchor="e")
        cnt.config(text="모두 %d건" % len(rows))
        pb, pf = H.peek()
        pk.config(text="◀ 뒤로 되돌리기를 누르면: %s\n앞으로 되돌리기 ▶를 누르면: %s" % (pb + " → 이것이 되돌아갑니다" if pb else "되돌릴 것 없음", pf + " → 이것이 다시 살아납니다" if pf else "앞으로 돌릴 것 없음"))
        bF.config(state="normal" if pf else "disabled")

    q.trace_add("write", draw)
    draw()

    def bg_pull():
        if H.pull() and w.winfo_exists():
            w.after(0, draw)

    threading.Thread(target=bg_pull, daemon=True).start()
    return w
