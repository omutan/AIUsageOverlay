# -*- coding: utf-8 -*-
"""providers.py の机上テスト（Claude アプリ・claude.exe・画面には触らない）。python test_providers.py

2027-01-01：Claude の使用量の読み直しに失敗し続けても、最後に読めた値を印なしで出し続けていた件の確かめ。
"""
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import providers as P  # noqa: E402

fails = []


def check(name, cond, detail=''):
    print(('OK  ' if cond else 'NG  ') + name + ('' if cond else f'  <- {detail}'))
    if not cond:
        fails.append(name)


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace('+00:00', 'Z')


T0 = 1_800_000_000.0   # 読めた時刻（秒）
live = P._result(ok=True, five=40, week=70, plan='max', reset_five=T0 + 3600, reset_week=T0 + 86400,
                 fable_week=20, fable_t=int(T0 * 1000), t=int(T0 * 1000))

# ---- 読めた値を出し続けるときの手当て
r = P._claude_live_aged(live, T0 + 60)
check('1a 読めて1分：そのまま出す（更新待ちにしない）', r == live and r is not live, str(r))
r = P._claude_live_aged(live, T0 + P.CLAUDE_LIVE_MAX_AGE)
check('1b 上限ちょうどまでは今の値として出す', r['stale'] is False, str(r['stale']))
r = P._claude_live_aged(live, T0 + P.CLAUDE_LIVE_MAX_AGE + 1)
check('1c 上限を超えたら「更新待ち」（数字は残す）', r['stale'] is True and r['five'] == 40 and r['week'] == 70 and r['ok'], str(r))
check('1c 読み直しの間隔3回ぶんは待つ（1〜2回の失敗では付けない）', P.CLAUDE_LIVE_MAX_AGE >= 3 * P.CLAUDE_LIVE_INTERVAL, str(P.CLAUDE_LIVE_MAX_AGE))
r = P._claude_live_aged(live, T0 + 3601)
check('1d 5時間枠のリセットを過ぎたら使用 0% に戻す（週間はそのまま）',
      r['five'] == 0 and r['reset_five'] is None and r['week'] == 70 and r['reset_week'] == T0 + 86400 and r['stale'] is True, str(r))
r = P._claude_live_aged(live, T0 + 86401)
check('1e 週間枠のリセットも過ぎたら両方 0%', r['five'] == 0 and r['week'] == 0 and r['reset_week'] is None, str(r))
check('1f もとの値は書き換えない', live['five'] == 40 and live['reset_five'] == T0 + 3600 and live['stale'] is False, str(live))
full = dict(live, five=100, note='⚠上限')
r = P._claude_live_aged(full, T0 + 60)
check('1g 上限に達している間は ⚠上限 を残す', r['note'] == '⚠上限' and r['five'] == 100, str(r['note']))
r = P._claude_live_aged(full, T0 + 3601)
check('1g リセットを過ぎて 0% に戻したら ⚠上限 を外す', r['note'] == '' and r['five'] == 0, str(r['note']))
r = P._claude_live_aged(dict(full, week=100), T0 + 3601)
check('1g ほかの枠がまだ上限なら ⚠上限 は残す', r['note'] == '⚠上限' and r['five'] == 0 and r['week'] == 100, str(r['note']))
r = P._claude_live_aged(dict(live, reset_five=None, reset_week=None), T0 + 999999)
check('1h リセットの時刻が分からない枠は数字を変えない（更新待ちにはする）', r['five'] == 40 and r['week'] == 70 and r['stale'] is True, str(r))

# ---- Fable の週間枠も、リセットを過ぎたら戻す（時刻は reset_fable に持つ）
fb = dict(live, fable_week=100, reset_fable=T0 + 7200, note='⚠上限')
r = P._claude_live_aged(fb, T0 + 7199)
check('1i リセットの前は、Fable の数字も ⚠上限 もそのまま', r['fable_week'] == 100 and r['reset_fable'] == T0 + 7200 and r['note'] == '⚠上限', str(r))
r = P._claude_live_aged(fb, T0 + 7201)
check('1i Fable の枠も、リセットを過ぎたら使用 0% に戻し ⚠上限 を外す（週間はそのまま）',
      r['fable_week'] == 0 and r['reset_fable'] is None and r['note'] == '' and r['week'] == 70, str(r))
lim = {'subscription_type': 'max', 'rate_limits': {'limits': [
    {'kind': 'session', 'percent': 10, 'resets_at': iso(T0 + 3600)},
    {'kind': 'weekly_all', 'percent': 20, 'resets_at': iso(T0 + 86400)},
    {'kind': 'weekly_scoped', 'percent': 100, 'resets_at': iso(T0 + 7200),
     'scope': {'model': {'display_name': 'Claude Fable'}}}]}}
r = P._claude_live_result(lim, T0, T0)
check('1i get_usage の答えから、Fable のリセットの時刻も覚える',
      r['fable_week'] == 100 and r['reset_fable'] == T0 + 7200 and r['note'] == '⚠上限', str(r))
r = P._claude_live_aged(r, T0 + 7201)
check('1i その値を読めないまま Fable のリセットを過ぎたら戻る', r['fable_week'] == 0 and r['note'] == '' and r['week'] == 20, str(r))
check('1i 契約の鍵に reset_fable がある（どの結果にも入る）',
      'reset_fable' in P.CONTRACT_KEYS and set(P._result()) == set(P.CONTRACT_KEYS), str(set(P._result()) ^ set(P.CONTRACT_KEYS)))

# ---- 使用量ファイル・画面から読んだ値（リセットの時刻を持たない）には、最後に get_usage で読めた時刻を使う
filed = P._result(ok=True, five=90, week=72, t=int((T0 + 1800) * 1000))     # get_usage の30分後に書かれたファイルの値
r = P._claude_live_aged(filed, T0 + 3601, live)
check('1j ファイルの値も、リセットを過ぎたら使用 0% に戻す（時刻は最後に読めた get_usage の分）',
      r['five'] == 0 and r['week'] == 72 and r['stale'] is True, str(r))
later = P._result(ok=True, five=3, week=73, t=int((T0 + 3700) * 1000))       # リセットの後に書かれた値
r = P._claude_live_aged(later, T0 + 3800, live)
check('1j リセットより後に読めた値は戻さない（新しい枠の数字なので）', r['five'] == 3 and r['week'] == 73 and r['stale'] is False, str(r))
r = P._claude_live_aged(filed, T0 + 3601)
check('1j リセットの時刻がどこにも無ければ、数字は変えない', r['five'] == 90 and r['week'] == 72, str(r))
noted = P._result(ok=True, five=30, week=50, note='⚠上限', t=int(T0 * 1000))
r = P._claude_live_aged(noted, T0 + 60, live)
check('1k ファイルに付いていた ⚠上限 は、枠を戻していないのに外さない', r['note'] == '⚠上限' and r['five'] == 30, str(r))

# ---- ClaudeProvider.read の通し（ファイル無し・画面読み無し・claude.exe はにせ物・時計もにせ物で進める）
real = (P._claude_uia_usage, P._claude_is_running, P._claude_live_usage, time.time)
clock = [time.time()]
calls = []
answer = [None]


def fake_live():
    calls.append(clock[0])
    return answer[0]


def usage(five, week, reset_five, reset_week):
    return {'subscription_type': 'max', 'rate_limits': {
        'five_hour': {'utilization': five, 'resets_at': iso(reset_five)},
        'seven_day': {'utilization': week, 'resets_at': iso(reset_week)}}}


try:
    time.time = lambda: clock[0]
    P._claude_uia_usage = lambda: None
    P._claude_is_running = lambda: True          # Claude アプリは開いている（今までは、これだけで「新しい」扱いだった）
    P._claude_live_usage = fake_live
    prov = P.ClaudeProvider()
    prov._candidates = lambda: []
    start = clock[0]
    answer[0] = usage(40, 70, start + 3600, start + 86400)
    r = prov.read()
    check('2a 読めた直後：数字が出て、更新待ちではない',
          r['ok'] and r['five'] == 40 and r['week'] == 70 and r['stale'] is False and len(calls) == 1, str(r))
    r = prov.read()
    check('2a 間隔が来るまでは問い合わせを増やさない', len(calls) == 1 and r['five'] == 40, str(len(calls)))
    # ここから読み直しが失敗し続ける（claude.exe が答えない）
    answer[0] = None
    seen = []
    for step in range(1, 4):                     # 5分・10分・15分後
        clock[0] = start + P.CLAUDE_LIVE_INTERVAL * step
        r = prov.read()
        seen.append((r['ok'], r['five'], r['stale']))
    check('2b 読み直しに3回失敗するまでは、前の値をそのまま出す', seen == [(True, 40, False)] * 3 and len(calls) == 4, f'{seen} calls={len(calls)}')
    clock[0] = start + P.CLAUDE_LIVE_MAX_AGE + 1
    r = prov.read()
    check('2c 読めないまま上限を超えた：Claude アプリが開いていても「更新待ち」（数字は前のまま）',
          r['ok'] and r['five'] == 40 and r['week'] == 70 and r['stale'] is True, str(r))
    clock[0] = start + 3601
    r = prov.read()
    check('2d 読めないままリセットを過ぎた：残りが戻る（使用 0%）',
          r['five'] == 0 and r['reset_five'] is None and r['week'] == 70 and r['stale'] is True, str(r))
    clock[0] = start + 3700
    r = prov.read()
    check('2d 次に読んでも 0% のまま（前の 40% に戻らない）', r['five'] == 0 and r['stale'] is True, str(r))
    answer[0] = usage(3, 71, clock[0] + 18000, clock[0] + 86000)
    r = prov.read(force=True)
    check('2e また読めたら、新しい数字になり更新待ちが外れる', r['five'] == 3 and r['week'] == 71 and r['stale'] is False, str(r))
    check('2e ↻ で読めたときは refreshed が True', r.get('refreshed') is True, str(r.get('refreshed')))

    # ↻ の読み直しが失敗した（読めた1分後。数字はまだ新しいので印は付かないが、「更新済み」と言ってはいけない）
    answer[0] = None
    clock[0] += 60
    failed_at = clock[0]
    r = prov.read(force=True)
    check('2f 読めた1分後の ↻ が失敗：数字はそのまま・印なし・refreshed は False',
          r['five'] == 3 and r['stale'] is False and r.get('refreshed') is False, str(r))
    check('2f ↻ の答え（refreshed）は覚え込まない', 'refreshed' not in prov.last_good, str(sorted(prov.last_good)))
    r = prov.read()
    check('2f ↻ でない読み取りには refreshed を入れない', 'refreshed' not in r, str(r.get('refreshed')))

    # 読めなかった次は早めに聞き直す（スリープ明けの1回目の失敗で、5分「更新待ち」が出続けないように）
    n = len(calls)
    clock[0] = failed_at + P.CLAUDE_LIVE_RETRY - 1
    prov.read()
    check('2g 読めなかった次も、早めの間隔が来るまでは聞き直さない', len(calls) == n, f'{len(calls) - n}')
    clock[0] = failed_at + P.CLAUDE_LIVE_RETRY
    prov.read()                                  # 2回目の失敗
    check('2g 読めなかった次は、5分待たずに聞き直す', len(calls) == n + 1 and P.CLAUDE_LIVE_RETRY < P.CLAUDE_LIVE_INTERVAL, f'{len(calls) - n}')
    clock[0] = failed_at + P.CLAUDE_LIVE_RETRY * 2
    prov.read()                                  # 3回目の失敗
    clock[0] = failed_at + P.CLAUDE_LIVE_RETRY * 3
    prov.read()
    check('2g 早い聞き直しは続けて2回まで。それでも読めなければ、ふだんの間隔に戻す', len(calls) == n + 2, f'{len(calls) - n}')
    clock[0] = failed_at + P.CLAUDE_LIVE_RETRY * 2 + P.CLAUDE_LIVE_INTERVAL
    answer[0] = usage(5, 72, clock[0] + 18000, clock[0] + 86000)
    r = prov.read()
    check('2g ふだんの間隔で聞き直して読めたら、数字が新しくなる', len(calls) == n + 3 and r['five'] == 5 and r['stale'] is False, f'{len(calls) - n} {r}')
    answer[0] = None
    clock[0] += P.CLAUDE_LIVE_RETRY
    prov.read()
    check('2g 読めたあとは、早い聞き直しをしない（失敗の数を数え直す）', len(calls) == n + 3, f'{len(calls) - n}')

    # ---- 使用量ファイルの値を出しているとき（2027-01-01 まで：Claude アプリが開いていれば、何時間前の値でも印なし）
    prov2 = P.ClaudeProvider()
    sample, keys = [None], [0]
    real_key = P._file_key
    P._file_key = lambda path: (keys[0], 0)
    try:
        prov2._candidates = lambda: ['にせの使用量ファイル']
        prov2._read_file = lambda path: sample[0]
        answer[0] = None                          # get_usage は1度も読めない
        t0 = clock[0]
        sample[0] = P._result(ok=True, five=55, week=66, t=int((t0 - 100) * 1000))
        r = prov2.read()
        check('3a ファイルの値が新しい（100秒前）：そのまま出す', r['ok'] and r['five'] == 55 and r['stale'] is False, str(r))
        clock[0] = t0 - 100 + P.CLAUDE_LIVE_MAX_AGE + 1
        r = prov2.read(force=True)
        check('3b get_usage が1度も読めなくても、ファイルの値が16分より古ければ「更新待ち」（Claude アプリが開いていても）',
              r['five'] == 55 and r['stale'] is True and r.get('refreshed') is False, str(r))
        # get_usage で1度読めて（リセットは1時間後）、そのあと読めなくなり、30分後にファイルだけ新しくなった
        t1 = clock[0]
        answer[0] = usage(40, 70, t1 + 3600, t1 + 86400)
        r = prov2.read(force=True)
        check('3c get_usage で読めたら、古いファイルの値よりそちらを出す', r['five'] == 40 and r['stale'] is False and r.get('refreshed') is True, str(r))
        answer[0] = None
        clock[0] = t1 + 1800
        sample[0] = P._result(ok=True, five=90, week=72, t=int(clock[0] * 1000))
        keys[0] += 1
        r = prov2.read(force=True)
        check('3d get_usage より新しいファイルの値が出る。書かれたばかりなら ↻ は「読めた」扱い',
              r['five'] == 90 and r['week'] == 72 and r['stale'] is False and r.get('refreshed') is True, str(r))
        clock[0] = t1 + 1800 + P.CLAUDE_LIVE_MAX_AGE + 1
        r = prov2.read(force=True)
        check('3e そのファイルの値も、16分より古くなれば「更新待ち」。↻ は「読めなかった」',
              r['five'] == 90 and r['stale'] is True and r.get('refreshed') is False, str(r))
        clock[0] = t1 + 3601
        r = prov2.read()
        check('3f ファイルの値も、リセットを過ぎたら残りが戻る（時刻は最後に読めた get_usage の分）',
              r['five'] == 0 and r['week'] == 72 and r['stale'] is True, str(r))
    finally:
        P._file_key = real_key

    # ---- ↻ で Claude を起こして待つ間の聞き直し
    P._INSTANCES.pop('claude_local', None)
    P.claude_ask_again()                          # 実体がまだ無くても止まらない
    inst = P.get_provider('claude_local')
    inst._live_tried, inst._uia_tried = 123.0, 456.0
    P.claude_ask_again()
    check('4a claude_ask_again：次の読み取りで get_usage だけ聞き直す（画面読みは急がせない）',
          inst._live_tried == 0.0 and inst._uia_tried == 456.0, f'{inst._live_tried} {inst._uia_tried}')
    P._INSTANCES.pop('claude_local', None)
finally:
    P._claude_uia_usage, P._claude_is_running, P._claude_live_usage, time.time = real

print()
print('RESULT:', 'ALL OK' if not fails else f'{len(fails)} failed: {fails}')
sys.exit(1 if fails else 0)
