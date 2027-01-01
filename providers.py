# -*- coding: utf-8 -*-
"""各AIの使用量を「ローカルのファイル」から読むプロバイダ群.
どれも API/トークン不要。アプリ自身が書き出すファイルを読むだけ。
例外は ChatGPT/Codex: 新しい Codex アプリは使用量をファイルに残さないので、
同梱の公式 codex.exe（app-server）に「読むだけ」の問い合わせをする。
Claude も同じ: アプリのファイルは1日に数回しか書かれないので、同梱の
claude.exe に get_usage（使用量だけを聞く問い合わせ）をする。
認証は codex / claude 自身が持つので、このツールはトークンに触れない。

返り値の契約（常に全キーを揃える）:
  ok, five, week, plan, reset_five, reset_week, note, t, stale, url
  さらに Claude では fable_week, fable_t, reset_fable, reset_five_text, reset_week_text,
  reset_fable_text（UIAで読めたときだけ値が入る）。
  five/week/fable_week = 使用率%(0-100)。取れない枠は None。
  残り%への変換は表示側で行う。
  Claude を force=True（↻）で読んだときだけ、refreshed（この回に今の数字を読めたか）も入る。
"""
import os, glob, json, re, time, subprocess, threading, queue
from datetime import datetime

APPDATA = os.environ.get('APPDATA', '')
HOME = os.path.expanduser('~')
CLAUDE_USAGE_URL = 'https://claude.ai/settings/usage'
CLAUDE_APP_ID = r'shell:AppsFolder\Claude_pzs8sxrjxfjjc!Claude'
CLAUDE_STALE_SECONDS = 180
CLAUDE_LIVE_INTERVAL = 300    # 定期更新で claude.exe に get_usage を聞く間隔（秒）
CLAUDE_LIVE_TIMEOUT = 15      # 問い合わせ1回の待ち上限（秒）
CLAUDE_LIVE_RETRY = 60        # 読めなかった次の回は、この秒数で聞き直す（スリープ明けなどで「更新待ち」が長引かないように）
CLAUDE_LIVE_RETRIES = 2       # 早い聞き直しは続けて何回までか（それでも読めなければ、ふだんの間隔に戻す）
CLAUDE_LIVE_MAX_AGE = 960     # 読めた値を「今の値」として出す上限（秒）。ふだんの間隔で3回ぶん読めなければ「更新待ち」にする
CODEX_TAIL_BYTES = 512 * 1024
CODEX_MAX_FILES = 20
CODEX_LIVE_INTERVAL = 300     # 定期更新で codex app-server に問い合わせる間隔（秒）
CODEX_LIVE_TIMEOUT = 15       # 問い合わせ1回の待ち上限（秒）
CREATE_NO_WINDOW = 0x08000000
FABLE_MAX_AGE = 12 * 3600     # UIAで読めたFable週間枠・週間リセットを保持する上限（秒）
RESET_FIVE_MAX_AGE = 3600     # 5時間枠のリセット文字列は1時間で捨てる（すぐ古くなる）
UIA_AUTO_INTERVAL = 300       # 定期更新でUIAを試す間隔（秒）
CLAUDE_RUNNING_TTL = 60       # Claude起動確認（プロセス列挙）のキャッシュ（秒）
CONTRACT_KEYS = ('ok', 'five', 'week', 'plan', 'reset_five', 'reset_week',
                 'note', 't', 'stale', 'url',
                 'fable_week', 'fable_t', 'reset_fable',
                 'reset_five_text', 'reset_week_text', 'reset_fable_text')


def _result(**kw):
    """契約キーを必ず揃えた結果 dict を作る。"""
    base = {'ok': False, 'five': None, 'week': None, 'plan': None,
            'reset_five': None, 'reset_week': None, 'note': '',
            't': 0, 'stale': False, 'url': None,
            'fable_week': None, 'fable_t': None, 'reset_fable': None,
            'reset_five_text': None, 'reset_week_text': None,
            'reset_fable_text': None}
    base.update(kw)
    return base


def _empty(note='未取得', url=None):
    """旧APIとの互換のために残す薄いラッパ。"""
    return _result(note=note, url=url)


def _file_key(path):
    """ファイルの変化を見分ける鍵。読めなければ None。"""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except Exception:
        return None


class Provider:
    """読み取り関数とキャッシュ状態をまとめた基底クラス。"""

    ptype = ''

    def __init__(self, cfg=None):
        self.cfg = cfg
        self.last_good = None
        self._keys = {}      # path -> _file_key
        self._parsed = {}    # path -> 解析結果（None も保持する）

    def read(self, force=False):
        raise NotImplementedError

    def _cached(self, path, key):
        if key is not None and self._keys.get(path) == key:
            return True, self._parsed.get(path)
        return False, None

    def _store(self, path, key, value):
        if key is None:
            self._keys.pop(path, None)
            self._parsed.pop(path, None)
            return
        self._keys[path] = key
        self._parsed[path] = value

    def _prune(self, keep_paths):
        keep = set(keep_paths)
        for path in [p for p in self._keys if p not in keep]:
            self._keys.pop(path, None)
            self._parsed.pop(path, None)


# ---------- Claude (クロ) ----------
def _claude_window_handle():
    try:
        import win32gui
        found = []

        def collect(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).strip() == 'Claude':
                found.append(hwnd)

        win32gui.EnumWindows(collect, None)
        return found[0] if found else None
    except Exception:
        return None


HEAD_MAX_LEN = 24     # 見出しは「週間 · 全モデル」程度。会話本文を拾わないための上限
RESET_MAX_LEN = 30    # 「19:00 (金)にリセット」程度


def _is_five_head(text):
    return text == '5時間制限'


def _is_week_head(text):
    # 「週間 · 全モデル」「週次 · …」の表記ゆれを見る。Fable は別枠なので除く。
    # 1行まとめ（「使用量：… 5時間制限のNN% …」）は見出しではないので除く。
    return (len(text) <= HEAD_MAX_LEN
            and ('週間' in text or '週次' in text)
            and 'Fable' not in text and '5時間制限' not in text)


def _is_fable_head(text):
    # 会話本文にも Fable の語は出るので、見出しの形そのものだけを認める。
    return re.match(r'週[次間]\s*[·・]\s*Fable', text) is not None


def _pct_after(texts, is_head, span=6):
    """見出しの直後 span 個から、単独の「NN%」を拾う。"""
    for i, text in enumerate(texts):
        if not is_head(text):
            continue
        for candidate in texts[i + 1:i + 1 + span]:
            match = re.match(r'^(\d+)\s*[%％]$', candidate.strip())
            if match:
                return int(match.group(1))
    return None


POPUP_MARKER = 'プランの使用量上限'


def _usage_popup_slice(texts):
    """使用量ポップアップの部分だけを切り出す。Claudeの画面には会話本文も
    含まれるため、見出し探しを本文まで広げると誤読する。
    目印が無ければ（ポップアップが閉じていれば）空にする。"""
    for i in range(len(texts) - 1, -1, -1):
        if texts[i] == POPUP_MARKER:
            return texts[i:]
    return []


def _reset_after(texts, is_head, span=6):
    """見出しの直後 span 個から、「リセット」を含む要素をそのまま返す。"""
    for i, text in enumerate(texts):
        if not is_head(text):
            continue
        for candidate in texts[i + 1:i + 1 + span]:
            if 'リセット' in candidate and len(candidate) <= RESET_MAX_LEN:
                return candidate
    return None


def _parse_claude_usage_names(names):
    """使用量ポップアップの要素名から、使用率とリセット文字列を取り出す。
    ポップアップが閉じていると 1 行目の「使用量：… 5時間制限のNN% …」しか無い。
    """
    out = {'five': None, 'week': None, 'fable_week': None,
           'reset_five_text': None, 'reset_week_text': None,
           'reset_fable_text': None}
    texts = [' '.join(str(name).split()) for name in names]
    for text in texts:
        # 現行の Claude Desktop は「使用量：コンテキスト 389k / 1M (39%) 5時間制限の64% …」
        # のように 1 要素にまとまっているので、「5時間制限のNN%」を先に拾う。
        # 会話本文を誤読しないよう、「使用量」で始まる要素だけを見る。
        if not text.startswith('使用量'):
            continue
        match = re.search(r'5時間制限の\s*(\d+)%', text)
        if match:
            out['five'] = int(match.group(1))
        match = re.search(r'5時間制限.*?(\d+)%.*?週間.*?(\d+)%', text)
        if match:
            out['five'], out['week'] = int(match.group(1)), int(match.group(2))
            break
    # 使用量ポップアップでは、見出しと百分率が別要素に分かれている。
    popup = _usage_popup_slice(texts)
    if out['five'] is None:
        out['five'] = _pct_after(popup, _is_five_head)
    if out['week'] is None:
        out['week'] = _pct_after(popup, _is_week_head)
    out['fable_week'] = _pct_after(popup, _is_fable_head)
    out['reset_five_text'] = _reset_after(popup, _is_five_head)
    out['reset_week_text'] = _reset_after(popup, _is_week_head)
    out['reset_fable_text'] = _reset_after(popup, _is_fable_head)
    return out


RPC_E_CHANGED_MODE = -2147417850   # 同じスレッドを別のアパートメントにはできない


def _uia_collect_names(hwnd):
    """COMの操作をこの関数の中だけで完結させ、抜けた時点で参照を手放す。
    （COMポインタが生きたまま CoUninitialize すると落ちることがある）"""
    from comtypes.client import CreateObject, GetModule
    GetModule('UIAutomationCore.dll')
    from comtypes.gen import UIAutomationClient as UIA
    automation = CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
    root = automation.ElementFromHandle(hwnd)
    elements = root.FindAll(UIA.TreeScope_Subtree, automation.CreateTrueCondition())
    names = []
    for index in range(elements.Length):
        try:
            name = elements.GetElement(index).CurrentName
            if name:
                names.append(name)
        except Exception:
            continue
    return names


def _claude_uia_usage():
    """Claude画面に表示されている公式使用率を、読み取り専用で取得する。
    手動更新時にワーカースレッドから呼ばれるので、COMは毎回この場で初期化する。
    （comtypes は import 時に sys.coinit_flags でアパートメントを決めるので、
      呼び出し側は import より前に sys.coinit_flags = 0 を設定しておくこと）
    """
    hwnd = _claude_window_handle()
    if not hwnd:
        return None
    try:
        import comtypes
    except Exception:
        return None
    initialized = False
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        initialized = True
    except OSError as exc:
        # 既に別モードで初期化済みのスレッドなら、そのまま使う（解放もしない）。
        if getattr(exc, 'winerror', None) != RPC_E_CHANGED_MODE:
            return None
    except Exception:
        return None
    try:
        parsed = _parse_claude_usage_names(_uia_collect_names(hwnd))
        if all(parsed[k] is None for k in ('five', 'week', 'fable_week')):
            return None
        parsed['t'] = int(time.time() * 1000)
        return parsed
    except Exception:
        return None
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _merge_claude_ui(result, ui_usage):
    if not ui_usage:
        return result
    result = dict(result)
    if ui_usage.get('five') is not None:
        result['five'] = ui_usage['five']
    if ui_usage.get('week') is not None:
        result['week'] = ui_usage['week']
    result['ok'] = result.get('five') is not None or result.get('week') is not None
    result['t'] = ui_usage.get('t', result.get('t', 0))
    result['stale'] = False
    return result


_CLAUDE_RUNNING_CACHE = [0.0, False]   # [最後に調べた時刻, 結果]


def _claude_is_running():
    """プロセス列挙は重いので、CLAUDE_RUNNING_TTL 秒だけ結果を使い回す。"""
    now = time.time()
    if now - _CLAUDE_RUNNING_CACHE[0] < CLAUDE_RUNNING_TTL:
        return _CLAUDE_RUNNING_CACHE[1]
    value = _claude_is_running_now()
    _CLAUDE_RUNNING_CACHE[0] = now
    _CLAUDE_RUNNING_CACHE[1] = value
    return value


def _claude_is_running_now():
    try:
        import ctypes
        from ctypes import wintypes

        class ProcessEntry(ctypes.Structure):
            _fields_ = [
                ('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
                ('th32ProcessID', wintypes.DWORD),
                ('th32DefaultHeapID', ctypes.c_size_t),
                ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
                ('th32ParentProcessID', wintypes.DWORD),
                ('pcPriClassBase', wintypes.LONG), ('dwFlags', wintypes.DWORD),
                ('szExeFile', wintypes.WCHAR * 260),
            ]

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            return False
        try:
            entry = ProcessEntry()
            entry.dwSize = ctypes.sizeof(entry)
            if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
                return False
            while True:
                if entry.szExeFile.lower() == 'claude.exe':
                    return True
                if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                    return False
        finally:
            kernel.CloseHandle(snapshot)
    except Exception:
        return False


def _claude_freshness(result):
    result = dict(result)
    stamp = result.get('t') or 0
    old = (not stamp or
           (time.time() - stamp / 1000.0) > CLAUDE_STALE_SECONDS)
    result['stale'] = bool(old and not _claude_is_running())
    return result


def launch_claude_desktop():
    """手動更新時に公式Claudeを起動し、使用量ファイルの更新を促す。"""
    try:
        explorer = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'explorer.exe')
        subprocess.Popen([explorer, CLAUDE_APP_ID], close_fds=True)
        _CLAUDE_RUNNING_CACHE[0] = 0.0   # 起動したので次は調べ直す
        return True
    except Exception:
        return False


def _claude_code_exe():
    """Claude アプリに同梱の claude.exe（Claude Code）。新しいもの優先。"""
    local = os.environ.get('LOCALAPPDATA', '')
    found = glob.glob(os.path.join(local, 'Claude-Data', 'claude_*', 'claude-code',
                                   '*', '*', 'claude.exe'))
    found += glob.glob(os.path.join(local, 'Packages', 'Claude_*', 'LocalCache',
                                    'Roaming', 'Claude', 'claude-code',
                                    '*', '*', 'claude.exe'))
    stamped = []
    for path in found:
        try:
            stamped.append((os.path.getmtime(path), path))
        except Exception:
            continue
    return max(stamped)[1] if stamped else None


def _iso_epoch(text):
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def _claude_live_result(usage, epoch, now=None):
    """get_usage の答えを契約の形にする。読めなければ None。
    limits[]（サーバーの行）を kind で見分け、無ければ five_hour/seven_day を使う。"""
    now = time.time() if now is None else now
    rl = (usage or {}).get('rate_limits') or {}
    five = week = fable = None
    for row in rl.get('limits') or []:
        if not isinstance(row, dict):
            continue
        kind = row.get('kind')
        model = ((row.get('scope') or {}).get('model') or {}).get('display_name') or ''
        pair = (row.get('percent'), _iso_epoch(row.get('resets_at')))
        if kind == 'session' and five is None:
            five = pair
        elif kind == 'weekly_all' and week is None:
            week = pair
        elif kind == 'weekly_scoped' and 'fable' in model.lower() and fable is None:
            fable = pair
    for key, cur in (('five_hour', five), ('seven_day', week)):
        win = rl.get(key)
        if cur is None and isinstance(win, dict):
            pair = (win.get('utilization'), _iso_epoch(win.get('resets_at')))
            if key == 'five_hour':
                five = pair
            else:
                week = pair
    values = []
    for pair in (five, week, fable):
        used, reset = pair or (None, None)
        used = round(used) if isinstance(used, (int, float)) else None
        # リセット時刻を過ぎた値は、その時点で使用 0% に戻っている。
        if used is not None and reset is not None and reset <= now:
            used, reset = 0, None
        values += [used, reset]
    if values[0] is None and values[2] is None:
        return None
    reached = any(v is not None and v >= 100 for v in values[0::2])
    stamp = int(epoch * 1000)
    return _result(ok=True, five=values[0], week=values[2],
                   plan=usage.get('subscription_type'),
                   reset_five=values[1], reset_week=values[3],
                   fable_week=values[4],
                   fable_t=(stamp if values[4] is not None else None),
                   reset_fable=values[5],
                   note=('⚠上限' if reached else ''), t=stamp)


def _claude_live_aged(result, now=None, live=None):
    """出す値が古くなったときの手当て（読み直しが続けて失敗しているとき）。値の出どころ（get_usage・使用量ファイル・
    画面）によらず使う。
    2027-01-01 まで：読み直しに失敗し続けても、最後に読めた値を印なしで出し続け、リセットの時刻を過ぎても
    残り%が戻らなかった。
    ・リセットの時刻を過ぎた枠は使用 0% に戻す（_claude_live_result・_codex_result と同じ決まり）。
      時刻は result の分、無ければ live（最後に get_usage で読めた結果）の分を使う。
      値がそのリセットより後に読めた物なら戻さない（リセットの後の新しい数字なので）
    ・読めてから CLAUDE_LIVE_MAX_AGE 秒を超えたら stale にする（小窓は名前に「（更新待ち）」を付ける）"""
    now = time.time() if now is None else now
    result = dict(result)
    zeroed = False
    for used_key, reset_key, stamp_key in (('five', 'reset_five', 't'),
                                           ('week', 'reset_week', 't'),
                                           ('fable_week', 'reset_fable', 'fable_t')):
        if result.get(used_key) is None:
            continue
        reset = result.get(reset_key)
        if not isinstance(reset, (int, float)) and live:
            reset = live.get(reset_key)
        read_at = (result.get(stamp_key) or 0) / 1000.0
        if isinstance(reset, (int, float)) and read_at < reset <= now:
            result[used_key], result[reset_key] = 0, None
            zeroed = True
    # ⚠上限 は、枠を戻した結果どの枠も上限でなくなったときだけ外す（使用量ファイルの ⚠上限 は枠の%と別に付くことがある）
    if zeroed and result.get('note') == '⚠上限' and not any(
            isinstance(result.get(key), (int, float)) and result[key] >= 100
            for key in ('five', 'week', 'fable_week')):
        result['note'] = ''
    if now - (result.get('t') or 0) / 1000.0 > CLAUDE_LIVE_MAX_AGE:
        result['stale'] = True
    return result


def _claude_live_usage():
    """同梱の claude.exe に get_usage を1回だけ聞く（読むだけ・AI には問いかけない）。
    返り値は get_usage の response の dict。取れなければ None。"""
    exe = _claude_code_exe()
    if not exe:
        return None
    # 会話のフォルダの決まり（CLAUDE.md など）を読ませないよう、空のフォルダで動かす。
    cwd = os.path.join(os.environ.get('TEMP', HOME), 'AIUsageOverlay_claude')
    # 利用者の設定（~/.claude/settings.json）は読ませない（--setting-sources project,local。空のフォルダなので何も読まない）。
    # 読ませると、そこに書いたフック（進捗フック）の SessionStart・SessionEnd が5分ごとに走る。終わりのフックは
    # 下の「3秒待って taskkill」で途中で止められ、フックのロックが握られたまま残った（2026-12-21 に分かった。
    # 1日に約290回。残ったロックのせいで、ほかのチャットのフックが時間切れになることがあった）。
    try:
        os.makedirs(cwd, exist_ok=True)
        proc = subprocess.Popen([exe, '-p', '--input-format', 'stream-json',
                                 '--output-format', 'stream-json', '--verbose',
                                 '--setting-sources', 'project,local'],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=cwd,
                                creationflags=CREATE_NO_WINDOW)
    except Exception:
        return None
    lines = queue.Queue()

    def pump():
        try:
            for raw in proc.stdout:
                lines.put(raw)
        except Exception:
            pass
    threading.Thread(target=pump, daemon=True).start()

    def send(msg):
        proc.stdin.write((json.dumps(msg) + '\n').encode('utf-8'))
        proc.stdin.flush()

    def wait_reply(req_id, deadline):
        while True:
            left = deadline - time.time()
            if left <= 0:
                return None
            try:
                raw = lines.get(timeout=left)
            except queue.Empty:
                return None
            try:
                msg = json.loads(raw.decode('utf-8', 'ignore'))
            except Exception:
                continue
            if (isinstance(msg, dict) and msg.get('type') == 'control_response'
                    and (msg.get('response') or {}).get('request_id') == req_id):
                return msg['response']

    try:
        deadline = time.time() + CLAUDE_LIVE_TIMEOUT
        send({'type': 'control_request', 'request_id': 'aiusage-init',
              'request': {'subtype': 'initialize'}})
        if not wait_reply('aiusage-init', deadline):
            return None
        send({'type': 'control_request', 'request_id': 'aiusage-usage',
              'request': {'subtype': 'get_usage', 'skip_behaviors': True}})
        reply = wait_reply('aiusage-usage', deadline) or {}
        if reply.get('subtype') != 'success':
            return None
        usage = reply.get('response')
        return usage if isinstance(usage, dict) else None
    except Exception:
        return None
    finally:
        # stdin を閉じれば claude は自分で終わる。終わらなければ止める。
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except Exception:
            try:
                subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=CREATE_NO_WINDOW, timeout=5)
            except Exception:
                pass


class ClaudeProvider(Provider):
    ptype = 'claude_local'

    def __init__(self, cfg=None):
        Provider.__init__(self, cfg)
        # UIAでしか読めない情報（Fable週間枠・リセット文字列）を覚えておく。
        self.ui_cache = {}
        self._uia_tried = 0.0        # 最後にUIAを試した時刻（成否によらず記録）
        self.live = None             # get_usage で読めた結果（契約の形）
        self._live_tried = 0.0       # 最後に get_usage を試した時刻
        self._live_fails = 0         # get_usage に続けて失敗した回数（読めたら 0 に戻す）

    # リセット文字列ごとの保持時間
    RESET_MAX_AGE = {'reset_five_text': RESET_FIVE_MAX_AGE,
                     'reset_week_text': FABLE_MAX_AGE,
                     'reset_fable_text': FABLE_MAX_AGE}

    def _store_ui(self, ui):
        """読めたものだけ更新する（読めなかった項目は前の値を残す）。"""
        stamp = ui.get('t') or int(time.time() * 1000)
        if ui.get('fable_week') is not None:
            self.ui_cache['fable_week'] = ui['fable_week']
            self.ui_cache['fable_t'] = stamp
        if ui.get('five') is not None or ui.get('week') is not None:
            # 画面で見えている値は、ファイルより新しいことがある。
            if ui.get('five') is not None:
                self.ui_cache['five'] = ui['five']
            if ui.get('week') is not None:
                self.ui_cache['week'] = ui['week']
            self.ui_cache['t'] = stamp
        for key in self.RESET_MAX_AGE:
            if ui.get(key):
                self.ui_cache[key] = ui[key]
                self.ui_cache[key + '_t'] = stamp

    def _merge_ui_cache(self, base):
        """ポップアップが閉じていても、前に読めた値を出し続ける。"""
        now = time.time()
        for key, max_age in self.RESET_MAX_AGE.items():
            text = self.ui_cache.get(key)
            stamp = self.ui_cache.get(key + '_t') or 0
            if text and stamp and (now - stamp / 1000.0) <= max_age:
                base[key] = text
        fable_t = self.ui_cache.get('fable_t') or 0
        base['fable_t'] = fable_t or None
        if fable_t and (now - fable_t / 1000.0) <= FABLE_MAX_AGE:
            base['fable_week'] = self.ui_cache.get('fable_week')
        else:
            base['fable_week'] = None   # 古すぎる値は出さない
        # 画面から読んだ値がファイルより新しいうちは、そちらを出し続ける。
        # （↻ の直後に次の定期更新でファイルの古い値へ戻らないように）
        ui_t = self.ui_cache.get('t') or 0
        if (ui_t > (base.get('t') or 0)
                and (now - ui_t / 1000.0) <= CLAUDE_STALE_SECONDS):
            if self.ui_cache.get('five') is not None:
                base['five'] = self.ui_cache['five']
            if self.ui_cache.get('week') is not None:
                base['week'] = self.ui_cache['week']
            base['t'] = ui_t
            base['stale'] = False
            base['ok'] = base['five'] is not None or base['week'] is not None
        return base

    def _candidates(self):
        # 従来版とMicrosoft Store版では保存場所が異なる。
        paths = [os.path.join(APPDATA, 'Claude', 'plan-usage-history.json')]
        local_appdata = os.environ.get('LOCALAPPDATA', '')
        paths += glob.glob(os.path.join(
            local_appdata, 'Packages', 'Claude_*', 'LocalCache', 'Roaming',
            'Claude', 'plan-usage-history.json'))
        # Claude アプリ 3.1623（10/23）からはここに移った。
        paths += glob.glob(os.path.join(
            local_appdata, 'Claude-Data', 'claude_*',
            'plan-usage-history.json'))
        return [p for p in paths if os.path.isfile(p)]

    def _read_file(self, path):
        """使用量ファイルを読んで結果に変換する。読めなければ None。"""
        for attempt in range(3):
            try:
                with open(path, encoding='utf-8') as f:
                    d = json.load(f)
                samples = d.get('samples', [])
                if not samples:
                    return None
                last = max(samples, key=lambda s: s.get('t', 0))
                u = last.get('u', {})
                return _result(ok=True, five=u.get('fh'), week=u.get('sd'),
                               note=('⚠上限' if u.get('xu') == 100 else ''),
                               t=last.get('t', 0))
            except Exception:
                if attempt < 2:
                    time.sleep(0.08)
        return None

    def read(self, force=False):
        paths = self._candidates()
        base = None
        for path in paths:
            key = _file_key(path)
            hit, value = self._cached(path, key)
            if not hit:
                value = self._read_file(path)
                self._store(path, key, value)
            if value and (base is None or value.get('t', 0) > base.get('t', 0)):
                base = value
        self._prune(paths)

        now = time.time()
        # この回に「今の数字」を読めたか。↻ のボタンが「更新済み」と言ってよいかは、これで決める
        # （使用量ファイルは、書かれてから CLAUDE_STALE_SECONDS 秒以内なら今の数字とみなす）。
        got = bool(base and (now - (base.get('t') or 0) / 1000.0) <= CLAUDE_STALE_SECONDS)
        if base is None:
            if self.last_good:
                base = dict(self.last_good)
            else:
                base = _result(note='Claudeを開いて更新', url=CLAUDE_USAGE_URL,
                               stale=True)
        base = _claude_freshness(base)
        # UIA走査は重いので、手動更新（↻）か、前回から UIA_AUTO_INTERVAL 秒
        # 経ったときだけ試す。ポップアップが閉じていれば何も取れずに終わる。
        if force or (now - self._uia_tried) >= UIA_AUTO_INTERVAL:
            self._uia_tried = now
            ui = _claude_uia_usage()
            if ui:
                base = _merge_claude_ui(base, ui)
                self._store_ui(ui)
                got = got or ui.get('five') is not None or ui.get('week') is not None
        base = self._merge_ui_cache(base)
        # ファイルは1日に数回しか書かれないので、↻ か前回から
        # CLAUDE_LIVE_INTERVAL 秒経ったときに claude.exe へ get_usage を聞く。
        # 読めなかった次の CLAUDE_LIVE_RETRIES 回だけは、CLAUDE_LIVE_RETRY 秒で聞き直す
        # （スリープ明けの1回目はネットワークがまだで失敗しやすい。5分待つと、その間「更新待ち」が出続ける）。
        wait = (CLAUDE_LIVE_RETRY if 0 < self._live_fails <= CLAUDE_LIVE_RETRIES
                else CLAUDE_LIVE_INTERVAL)
        if force or (now - self._live_tried) >= wait:
            self._live_tried = now
            live = _claude_live_result(_claude_live_usage(), now)
            if live:
                self.live = live
                self._live_fails = 0
                got = True
            else:
                self._live_fails += 1
        if self.live and self.live['t'] >= (base.get('t') or 0):
            old = base
            base = dict(self.live)
            for key in self.RESET_MAX_AGE:      # リセットの文字は UIA の分を残す
                if old.get(key):
                    base[key] = old[key]
            if base.get('fable_week') is None:  # Fable の行が無ければ UIA の分
                base['fable_week'] = old.get('fable_week')
                base['fable_t'] = old.get('fable_t')
        # 読み直しに失敗している間は前の値を出すが、古くなったら「更新待ち」にし、リセットを過ぎた枠は戻す。
        # get_usage の値だけでなく、使用量ファイル・画面から読んだ値にも同じ決まりを使う
        # （Claude アプリが開いているだけで、何時間も前のファイルの値を印なしで出し続けないように）。
        base = _claude_live_aged(base, now, self.live)
        # 仕様変更: 名前クリックで使用量ページを開けるよう、ok のときも url を入れる。
        base['url'] = CLAUDE_USAGE_URL
        if base.get('ok'):
            self.last_good = dict(base)
        if force:
            base['refreshed'] = got     # last_good には入れない（その回だけの答え）
        return base


# ---------- ChatGPT / Codex (レイ) ----------
def _rate_limit_dicts(value):
    """JSONの文字列内ではなく、実データの使用率だけを再帰的に探す。"""
    if isinstance(value, dict):
        for key in ('rate_limits', 'rateLimits'):
            limits = value.get(key)
            if isinstance(limits, dict):
                yield limits
        for child in value.values():
            yield from _rate_limit_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _rate_limit_dicts(child)


def _event_epoch(event, fallback):
    stamp = event.get('timestamp') if isinstance(event, dict) else None
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
        except Exception:
            pass
    return fallback


def _limit_value(data, snake, camel):
    value = data.get(snake)
    return data.get(camel) if value is None else value


def _codex_windows(limits):
    """5時間枠と週間枠を、並び順ではなく枠の長さ（分）で見分ける。
    長さが書かれていなければ primary=5時間、secondary=週間とみなす。"""
    five = week = None
    for key in ('primary', 'secondary'):
        win = limits.get(key)
        if not isinstance(win, dict):
            continue
        mins = _limit_value(win, 'window_minutes', 'windowDurationMins')
        if isinstance(mins, (int, float)):
            is_five = mins <= 24 * 60
        else:
            is_five = key == 'primary'
        if is_five and five is None:
            five = win
        elif not is_five and week is None:
            week = win
    return five or {}, week or {}


def _codex_result(limits, epoch, now=None):
    """rate_limits（ファイル）/ rateLimits（app-server）を契約の形にする。"""
    now = time.time() if now is None else now
    five_win, week_win = _codex_windows(limits)
    values = []
    for win in (five_win, week_win):
        used = _limit_value(win, 'used_percent', 'usedPercent')
        used = round(used) if isinstance(used, (int, float)) else None
        reset = _limit_value(win, 'resets_at', 'resetsAt')
        # リセット時刻を過ぎた古い値は、その時点で使用 0% に戻っている。
        # （その後に使った分は、次に新しい値が取れたときに反映される）
        if used is not None and isinstance(reset, (int, float)) and reset <= now:
            used, reset = 0, None
        values += [used, reset]
    reached = _limit_value(limits, 'rate_limit_reached_type', 'rateLimitReachedType')
    return _result(ok=True, five=values[0], week=values[2],
                   plan=_limit_value(limits, 'plan_type', 'planType'),
                   reset_five=values[1], reset_week=values[3],
                   note=('⚠上限' if reached else ''),
                   t=int(epoch * 1000))


def _codex_exe():
    """Codex アプリ（または VS Code 拡張）に同梱の codex.exe。新しいもの優先。"""
    local = os.environ.get('LOCALAPPDATA', '')
    found = glob.glob(os.path.join(local, 'OpenAI', 'Codex', 'bin', '*', 'codex.exe'))
    found += glob.glob(os.path.join(HOME, '.vscode', 'extensions', 'openai.chatgpt-*',
                                    'bin', '*', 'codex.exe'))
    stamped = []
    for path in found:
        try:
            stamped.append((os.path.getmtime(path), path))
        except Exception:
            continue
    return max(stamped)[1] if stamped else None


def _codex_live_limits():
    """公式の codex app-server に使用量を1回だけ問い合わせる（読むだけ）。
    返り値は rateLimits の dict。取れなければ None。"""
    exe = _codex_exe()
    if not exe:
        return None
    try:
        proc = subprocess.Popen([exe, 'app-server'], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=CREATE_NO_WINDOW)
    except Exception:
        return None
    lines = queue.Queue()

    def pump():
        try:
            for raw in proc.stdout:
                lines.put(raw)
        except Exception:
            pass
    threading.Thread(target=pump, daemon=True).start()

    def send(msg):
        proc.stdin.write((json.dumps(msg) + '\n').encode('utf-8'))
        proc.stdin.flush()

    def wait_reply(msg_id, deadline):
        while True:
            left = deadline - time.time()
            if left <= 0:
                return None
            try:
                raw = lines.get(timeout=left)
            except queue.Empty:
                return None
            try:
                msg = json.loads(raw.decode('utf-8', 'ignore'))
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get('id') == msg_id:
                return msg

    try:
        deadline = time.time() + CODEX_LIVE_TIMEOUT
        send({'id': 1, 'method': 'initialize',
              'params': {'clientInfo': {'name': 'ai_usage_overlay',
                                        'title': 'AIUsageOverlay',
                                        'version': '0.9'}}})
        if not wait_reply(1, deadline):
            return None
        send({'method': 'initialized'})
        send({'id': 2, 'method': 'account/rateLimits/read'})
        reply = wait_reply(2, deadline)
        result = (reply or {}).get('result') or {}
        by_id = result.get('rateLimitsByLimitId') or {}
        limits = by_id.get('codex') or result.get('rateLimits')
        return limits if isinstance(limits, dict) else None
    except Exception:
        return None
    finally:
        # stdin を閉じれば app-server は自分で終わる。終わらなければ止める。
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except Exception:
            try:
                subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=CREATE_NO_WINDOW, timeout=5)
            except Exception:
                pass


class CodexProvider(Provider):
    ptype = 'codex_local'

    def __init__(self, cfg=None):
        Provider.__init__(self, cfg)
        self.live = None             # app-server から読めた (limits, epoch)
        self._live_tried = 0.0       # 最後に app-server を試した時刻

    def _list_files(self):
        sess = os.path.join(HOME, '.codex', 'sessions')
        files = glob.glob(os.path.join(sess, '**', 'rollout-*.jsonl'), recursive=True)
        stamped = []
        for path in files:
            try:
                stamped.append((path, os.path.getmtime(path)))
            except Exception:
                continue
        stamped.sort(key=lambda it: it[1], reverse=True)
        return stamped[:CODEX_MAX_FILES]

    def _scan_tail(self, path, fallback_mtime):
        """末尾だけを後ろから走査し、最後の rate_limits を (dict, epoch) で返す。
        生テキスト検索では会話中に引用された古い値を誤認するため、行ごとに
        JSONとして読む。"""
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            start = max(0, size - CODEX_TAIL_BYTES)
            stream.seek(start)
            buf = stream.read()
        if start > 0:
            cut = buf.find(b'\n')
            buf = buf[cut + 1:] if cut >= 0 else b''
        for line in reversed(buf.split(b'\n')):
            if b'"rate_limits"' not in line and b'"rateLimits"' not in line:
                continue
            try:
                event = json.loads(line.decode('utf-8', 'ignore'))
            except Exception:
                continue
            epoch = _event_epoch(event, fallback_mtime)
            for candidate in _rate_limit_dicts(event):
                primary = candidate.get('primary') or {}
                secondary = candidate.get('secondary') or {}
                five = _limit_value(primary, 'used_percent', 'usedPercent')
                week = _limit_value(secondary, 'used_percent', 'usedPercent')
                if isinstance(five, (int, float)) or isinstance(week, (int, float)):
                    return candidate, epoch
        return None

    def read(self, force=False):
        try:
            now = time.time()
            # 新しい Codex アプリは使用量をファイルに書かないので、手動更新（↻）か
            # 前回から CODEX_LIVE_INTERVAL 秒経ったときに app-server へ問い合わせる。
            if force or (now - self._live_tried) >= CODEX_LIVE_INTERVAL:
                self._live_tried = now
                limits = _codex_live_limits()
                if limits:
                    self.live = (limits, now)
            best, best_epoch = self._read_files()
            if self.live and self.live[1] >= best_epoch:
                best, best_epoch = self.live
            if not best:
                return _result(note='レート情報無し')
            result = _codex_result(best, best_epoch, now)
            self.last_good = dict(result)
            return result
        except Exception:
            if self.last_good:
                return dict(self.last_good)
            return _result(note='読取失敗')

    def _read_files(self):
        """従来の rollout-*.jsonl から、いちばん新しい rate_limits を探す。
        （VS Code 拡張など、まだファイルに書く版のため残している）"""
        files = self._list_files()
        best = None
        best_epoch = 0.0
        if files:
            # mtime が古いファイルで打ち切ってはいけない。稼働中のセッションは
            # 追記しても mtime が更新されないことがあり（実データで最終イベントが
            # mtime より最大6.5時間新しい例がある）、あとから始まって終わった
            # 別セッションを誤って採用してしまう。全件見ても、内容が変わって
            # いないファイルは (mtime, size) キャッシュで再解析しないので軽い。
            for path, mtime in files:
                key = _file_key(path)
                hit, value = self._cached(path, key)
                if not hit:
                    try:
                        value = self._scan_tail(path, mtime)
                    except Exception:
                        value = None
                    self._store(path, key, value)
                if value and value[1] > best_epoch:
                    best, best_epoch = value
        self._prune([p for p, _ in files])
        return best, best_epoch


# ---------- 未対応 (ジェミ 等) ----------
class NoneProvider(Provider):
    ptype = 'none'

    def read(self, force=False):
        return _result(note='未対応')


REGISTRY = {
    'claude_local': ClaudeProvider,
    'codex_local': CodexProvider,
    'none': NoneProvider,
}

_INSTANCES = {}


def get_provider(ptype, cfg=None):
    """種類ごとに1つだけ実体を持ち、キャッシュを引き継ぐ。"""
    inst = _INSTANCES.get(ptype)
    if inst is None:
        inst = REGISTRY.get(ptype, NoneProvider)(cfg)
        _INSTANCES[ptype] = inst
    else:
        inst.cfg = cfg if cfg is not None else inst.cfg
    return inst


def read_provider(ptype, cfg=None, force=False):
    return get_provider(ptype, cfg).read(force=force)


def claude_ask_again():
    """次の read で、間隔を待たずに claude.exe へ get_usage を聞き直させる（画面読み・ほかの AI は急がせない）。
    ↻ で Claude を起こして待っている間に使う。待ちの間に1度も聞き直さないと、読めるようになっても気づけない"""
    inst = _INSTANCES.get('claude_local')
    if inst is not None:
        inst._live_tried = 0.0
    # 「Claude は閉じている」の控え（60秒）も捨てる。起こしたばかりの Claude を、待ちの間ずっと閉じている扱いにしない
    _CLAUDE_RUNNING_CACHE[0] = 0.0


if __name__ == '__main__':
    import sys
    # 単体実行のときは、ここで comtypes のアパートメントを決める。
    # （badge.py から使うときは badge.py 側の設定に従う）
    sys.coinit_flags = 0   # COINIT_MULTITHREADED
    force = '--force' in sys.argv
    for name in ('claude_local', 'codex_local'):
        for i in range(3):
            t0 = time.perf_counter()
            r = read_provider(name, force=force and i == 0)
            print('%-12s #%d %.1fms %s' % (name, i, (time.perf_counter() - t0) * 1000, r))
