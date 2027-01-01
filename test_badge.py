# -*- coding: utf-8 -*-
"""badge.py の机上テスト（小窓は出さない・Claude アプリは起こさない）。python test_badge.py

2027-01-01：読み直せないまま古くなった Claude の数字を「更新待ち」にしたので、↻ を押したときの動きを確かめる。
・Claude が開いているなら、Claude の窓を前に出さず「更新できません」と出す
・数字がまだ新しくても、この回に読み直せなかったら「✓ 更新済み」と言わない
・足した字が、今ある一番長い字より広くならない（左の名前欄を押さない）
・名前に「（更新待ち）」が付いても、窓からはみ出さない（隠した窓を本物の部品で組んで測る）
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import badge as B  # noqa: E402
import providers as P  # noqa: E402

fails = []


def check(name, cond, detail=''):
    print(('OK  ' if cond else 'NG  ') + name + ('' if cond else f'  <- {detail}'))
    if not cond:
        fails.append(name)


class FakeButton:
    def __init__(self):
        self.texts = []

    def config(self, text=None, **kw):
        self.texts.append(text)


class FakeRoot:
    def __init__(self):
        self.later = []

    def after(self, ms, fn):
        self.later.append((ms, fn))


class FakeOverlay:
    """Overlay の ↻ まわりだけを、窓なしで動かすための入れ物"""
    _after_manual = B.Overlay._after_manual
    _btn_done = B.Overlay._btn_done
    _btn_failed = B.Overlay._btn_failed
    _poll_check = B.Overlay._poll_check

    def __init__(self, stale):
        self.rows = {'claude': {'stale': stale}}
        self.refresh_btn = FakeButton()
        self.root = FakeRoot()
        self.polled = []

    def _poll_claude_refresh(self, attempt):
        self.polled.append(attempt)


class FakePoller(FakeOverlay):
    """Claude を起こしたあとの待ち（_poll_claude_refresh）だけ本物にした入れ物"""
    _poll_claude_refresh = B.Overlay._poll_claude_refresh

    def __init__(self, busy=False):
        FakeOverlay.__init__(self, stale=True)
        self._busy = busy
        self.reads = []

    def refresh(self, force=False, done=None):
        self.reads.append(force)


real = (P._claude_is_running, P.launch_claude_desktop, P.claude_ask_again, P._claude_is_running_now)
launched = []
asked = []
NEW = {'claude': {'ok': True, 't': 2000}}     # 起こす前（t=1000）より新しい数字
OLD = {'claude': {'ok': True, 't': 1000}}     # 起こす前と同じ数字


def set_env(running, can_launch=True, cached=None):
    del launched[:]
    P._claude_is_running = lambda: running if cached is None else cached
    P._claude_is_running_now = lambda: running
    P.launch_claude_desktop = lambda: (launched.append(1) or can_launch)


try:
    set_env(running=True)
    o = FakeOverlay(stale=False)
    o._after_manual(None)
    check('1a 読み直せた：「✓ 更新済み」、Claude は起こさない', o.refresh_btn.texts == ['✓ 更新済み'] and not launched, str(o.refresh_btn.texts))

    set_env(running=True)
    o = FakeOverlay(stale=True)
    o._after_manual(None)
    check('1b 更新待ちで Claude は開いている：「更新できません」と出し、Claude の窓を前に出さない',
          o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT] and not launched and not o.polled, f'{o.refresh_btn.texts} launched={launched}')
    ms, fn = o.root.later[-1]
    fn()
    check('1b 少しして「↻ 更新」に戻る（更新済みとは言わない）', o.refresh_btn.texts[-1] == '↻ 更新' and '✓ 更新済み' not in o.refresh_btn.texts and ms >= 1400, f'{ms} {o.refresh_btn.texts}')

    set_env(running=False)
    o = FakeOverlay(stale=True)
    o._after_manual(None)
    check('1c 更新待ちで Claude が閉じている：今までどおり Claude を起こして待つ',
          o.refresh_btn.texts == ['Claude更新中…'] and launched == [1] and len(o.root.later) == 1, f'{o.refresh_btn.texts} launched={launched}')

    set_env(running=False, can_launch=False)
    o = FakeOverlay(stale=True)
    o._after_manual(None)
    check('1d Claude を起こせない：今までどおり「Claudeを開いて」', o.refresh_btn.texts == ['Claudeを開いて'], str(o.refresh_btn.texts))

    # 数字はまだ新しい（印は付かない）が、この回の読み直しはできなかった
    set_env(running=True)
    o = FakeOverlay(stale=False)
    o._after_manual({'claude': {'ok': True, 'stale': False, 'refreshed': False}})
    check('1e 数字は新しいが、この回は読み直せなかった：「更新できません」（「✓ 更新済み」と言わない）',
          o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT] and not launched, f'{o.refresh_btn.texts} launched={launched}')
    set_env(running=False)
    o = FakeOverlay(stale=False)
    o._after_manual({'claude': {'ok': True, 'stale': False, 'refreshed': False}})
    check('1e 数字が新しいうちは、Claude が閉じていても起こさない', o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT] and not launched, f'{o.refresh_btn.texts} launched={launched}')
    o = FakeOverlay(stale=False)
    o._after_manual({'claude': {'ok': True, 'stale': False, 'refreshed': True}})
    check('1f この回に読めた：「✓ 更新済み」', o.refresh_btn.texts == ['✓ 更新済み'], str(o.refresh_btn.texts))
    o = FakeOverlay(stale=False)
    o._after_manual({'claude': {'ok': False, 'stale': False, 'note': '読取失敗'}})
    check('1g 読み取りそのものが失敗した：「更新できません」', o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT], str(o.refresh_btn.texts))
    o = FakeOverlay(stale=False)
    o._after_manual({'chatgpt': {'ok': True}})
    check('1h Claude の答えが無い（ほかの AI だけ読んだ）：今までどおり「✓ 更新済み」', o.refresh_btn.texts == ['✓ 更新済み'], str(o.refresh_btn.texts))

    set_env(running=True)
    o = FakeOverlay(stale=True)
    o._poll_check(3)
    check('2a 待っている途中（まだ更新待ち）：続けて待つ', o.refresh_btn.texts == [] and len(o.root.later) == 1, str(o.refresh_btn.texts))
    o = FakeOverlay(stale=False)
    o._poll_t0 = 1000
    o._poll_check(3, NEW)
    check('2b 待っている途中で新しくなった：「✓ 更新済み」', o.refresh_btn.texts == ['✓ 更新済み'], str(o.refresh_btn.texts))
    o = FakeOverlay(stale=True)
    o._poll_check(29)
    check('2c 待ち切れた・Claude は開いた：「更新できません」（「Claudeを開いて」とは言わない）',
          o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT], str(o.refresh_btn.texts))
    set_env(running=False)
    o = FakeOverlay(stale=True)
    o._poll_check(29)
    check('2d 待ち切れた・Claude は開いていない：今までどおり「Claudeを開いて」', o.refresh_btn.texts == ['Claudeを開いて'], str(o.refresh_btn.texts))

    # Claude が起きると印は外れるが、数字は前のまま（2027-01-02 再確認の指摘）
    set_env(running=True)
    o = FakeOverlay(stale=False)
    o._poll_t0 = 1000
    o._poll_check(3, OLD)
    check('2h 印は外れたが数字は前のまま：「✓ 更新済み」と言わず、続けて待つ', o.refresh_btn.texts == [] and len(o.root.later) == 1, str(o.refresh_btn.texts))
    o = FakeOverlay(stale=False)
    o._poll_t0 = 1000
    o._poll_check(29, OLD)
    check('2i 最後まで数字が前のまま：「更新できません」', o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT], str(o.refresh_btn.texts))
    set_env(running=False)
    o = FakeOverlay(stale=True)
    o._after_manual(OLD)
    check('2j Claude を起こすとき、起こす前の数字の時刻を控える', getattr(o, '_poll_t0', None) == 1000, str(getattr(o, '_poll_t0', None)))
    # 「閉じている」の控えが残っていても、最後は今を調べる
    set_env(running=True, cached=False)
    o = FakeOverlay(stale=True)
    o._poll_check(29, OLD)
    check('2k 控えは「閉じている」でも、今は開いている：「Claudeを開いて」と言わない', o.refresh_btn.texts == [B.REFRESH_FAILED_TEXT], str(o.refresh_btn.texts))
    P.claude_ask_again = real[2]
    P._CLAUDE_RUNNING_CACHE[0] = time.time()
    P.claude_ask_again()
    check('2l 聞き直すとき、「閉じている」の控えも捨てる', P._CLAUDE_RUNNING_CACHE[0] == 0.0, str(P._CLAUDE_RUNNING_CACHE))

    # Claude を起こして待つ間（約30秒）に、claude.exe にも聞き直す
    P.claude_ask_again = lambda: asked.append(1)
    o = FakePoller()
    o._poll_claude_refresh(3)
    check('2e 待ちの間：ふだんは使用量ファイルを見るだけ（急がせない読み取りを1回）', o.reads == [False] and not asked, f'{o.reads} asked={asked}')
    for attempt in (9, 19, 29):
        o = FakePoller()
        o._poll_claude_refresh(attempt)
    check('2f 約10秒おきに claude.exe にも聞き直す（待ちの最後の回も）', len(asked) == 3 and o.reads == [False], f'asked={asked} {o.reads}')
    o = FakePoller(busy=True)
    o._poll_claude_refresh(9)
    check('2g ほかの読み取りの最中は待つだけ（聞き直しを先に使わない）', o.reads == [] and len(asked) == 3 and len(o.root.later) == 1, f'{o.reads} asked={asked}')
finally:
    P._claude_is_running, P.launch_claude_desktop, P.claude_ask_again, P._claude_is_running_now = real

# ---- 字の幅（窓は出さない。字体を測るだけ）
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'badge.py'), encoding='utf-8').read()
used = [t for t in B.REFRESH_TEXTS if f"text='{t}'" in src]
check('3a 測る相手の字は、どれも今のプログラムで使っている', used == list(B.REFRESH_TEXTS), str(set(B.REFRESH_TEXTS) - set(used)))
try:
    import tkinter as tk
    import tkinter.font as tkfont
    root = tk.Tk()
    root.withdraw()
except Exception as e:            # 画面の無い所では測れない
    root = None
    print(f'SKIP 3b 字の幅（Tk を起こせない：{e}）')
if root is not None:
    try:
        worst = None
        for key, T in B.THEMES.items():
            for pct in range(50, 301, 5):
                s = pct / 100.0
                f = tkfont.Font(root=root, family=T.get('font', 'Yu Gothic UI'), size=max(7, int((9 + T.get('dl', 0)) * s)))
                limit = max(f.measure(t) for t in B.REFRESH_TEXTS)
                over = f.measure(B.REFRESH_FAILED_TEXT) - limit
                if worst is None or over > worst[0]:
                    worst = (over, key, pct, f.measure(B.REFRESH_FAILED_TEXT), limit)
        check('3b 「更新できません」は、どのテーマ・どの大きさでも、今ある一番長い字より広くならない',
              worst[0] <= 0, f'はみ出し {worst[0]}px（テーマ {worst[1]}・大きさ {worst[2]}%・{worst[3]}px > {worst[4]}px）')
        print(f'    一番きわどい所：テーマ {worst[1]}・大きさ {worst[2]}%・「更新できません」{worst[3]}px／今ある一番長い字 {worst[4]}px')

        # ---- 名前に「（更新待ち）」が付いたときの幅（隠した窓に本物の部品を組んで測る。画面には何も出さない）
        def make_overlay(theme, scale, name):
            top = tk.Toplevel(root)
            top.withdraw()
            ov = B.Overlay.__new__(B.Overlay)       # __init__ は通さない（本物の窓・トレイ・定期の読み取りを起こさない）
            ov.cfg = json.loads(json.dumps(B.DEFAULT_CFG))
            ov.cfg.update(theme=theme, scale=scale, x=0, y=0, work_meter=False, ask_line=False)
            ov.cfg['providers'] = [{'id': 'claude', 'name': name, 'type': 'claude_local',
                                    'enabled': True, 'icon': 'moon', 'color': '#c58af9'}]
            ov.root = top
            ov.cv = tk.Canvas(top, bg=B.KEY, highlightthickness=0, bd=0)
            ov.cv.pack()
            ov.content, ov._winid, ov._drag, ov.tray, ov._busy = None, None, None, None, False
            ov.build()
            return ov, top

        def overflow(ov):
            """中身が窓の幅からはみ出す px（0 以下なら収まっている）"""
            ov.content.update_idletasks()
            return ov.content.winfo_reqwidth() + 2 * int(ov.theme()['radius']) - int(ov.cv.cget('width'))

        fresh = P._result(ok=True, five=40, week=70, t=int(time.time() * 1000), url='x')
        waiting = dict(fresh, stale=True)
        closed = P._result(note='Claudeを開いて更新', url='x', stale=True)
        names = ('Claude', 'Claude Code', 'Claude（仕事用）')
        worst_over, back_ng, grew, fits = None, [], 0, []
        for key in B.THEMES:
            for pct in (80, 100, 130, 200):
                for name in names:
                    ov, top = make_overlay(key, pct / 100.0, name)
                    try:
                        count = []
                        real_fit = ov.fit
                        ov.fit = lambda: (count.append(1), real_fit())[1]
                        w0 = int(ov.cv.cget('width'))
                        ov._draw_results({'claude': fresh})
                        fits.append(len(count))                  # 名前が同じなら取り直さない
                        for shown in (waiting, closed):
                            ov._draw_results({'claude': shown})
                            over = overflow(ov)
                            if worst_over is None or over > worst_over[0]:
                                worst_over = (over, key, pct, name, ov.rows['claude']['nm'].cget('text'))
                        grew += int(int(ov.cv.cget('width')) > w0)
                        ov._draw_results({'claude': fresh})
                        if int(ov.cv.cget('width')) != w0 or overflow(ov) > 0:
                            back_ng.append((key, pct, name))
                    finally:
                        top.destroy()
        check('4a 名前に「（更新待ち）」「（Claudeを開いて更新）」が付いても、窓からはみ出さない（4テーマ×4つの大きさ×3つの名前）',
              worst_over[0] <= 0, f'はみ出し {worst_over[0]}px（テーマ {worst_over[1]}・{worst_over[2]}%・「{worst_over[4]}」）')
        check('4b 印が付いて足りなくなったら窓を広げ、外れたら元の幅に戻る', grew > 0 and not back_ng, f'広がった組 {grew} 戻らない {back_ng[:3]}')
        print(f'    一番きわどい所：テーマ {worst_over[1]}・大きさ {worst_over[2]}%・「{worst_over[4]}」 はみ出し {worst_over[0]}px／窓が広がった組 {grew}/{len(fits)}')
        check('4c 名前の字が変わらない描き直しでは、窓の幅を取り直さない', set(fits) == {0}, str(sorted(set(fits))))
        # 物差しの確かめ：幅を取り直さなければ、長い名前ははみ出す（直す前の動き）
        ov, top = make_overlay('pop', 1.0, 'Claude（仕事用）')
        try:
            ov.fit = lambda: None
            ov._draw_results({'claude': waiting})
            over = overflow(ov)
        finally:
            top.destroy()
        check('4d 物差しの確かめ：幅を取り直さなければ、長い名前ははみ出す（この測り方で見切れを見つけられる）', over > 0, f'{over}px')
    finally:
        root.destroy()

print()
print('RESULT:', 'ALL OK' if not fails else f'{len(fails)} failed: {fails}')
sys.exit(1 if fails else 0)
