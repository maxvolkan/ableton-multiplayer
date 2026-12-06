# Ableton Multiplayer - helper app.
# Host: runs a tiny relay on this computer and opens a free Cloudflare quick tunnel to it; the tunnel name is the code.
# Both: bridge the Remote Script inside Ableton (localhost) to the friend, ship project files, draw the friend's cursor.
import asyncio
import base64
import collections
import glob
import gzip
import hashlib
import html
import json
import math
import os
import platform
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from tkinter import filedialog, ttk

import certifi
import ssl
from websockets.sync.client import connect

import relay

try:
    import layout  # where tracks/panes are inside Ableton (screen-reader tree); without it cursors use window fractions
except Exception:
    layout = None

WIN = sys.platform == 'win32'
PORT = 39217        # Remote Script <-> this app
RELAY_PORT = 39218  # host's built-in relay
SCRIPT_VERSION = 15  # must match VERSION in the Remote Script
APP_VERSION = 30    # bump on every push; shown in the app so both sides can tell they're current
CHUNK = 512 * 1024
HOME = os.path.expanduser('~')
APPDIR = os.path.join(HOME, 'AbletonMultiplayer')
CFG = os.path.join(APPDIR, 'settings.json')
HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
LIBS = [os.path.join(HOME, *p, 'Ableton', 'User Library') for p in
        (('Documents',), ('OneDrive', 'Documents'), ('Music',))]

# micrographic palette: black field, hairlines, white label boxes, one yellow accent
BG, FG, DIM, LINE, ACC = '#0c0c0c', '#e9e9e9', '#6d6d6d', '#2e2e2e', '#ffe600'
MONO = 'Consolas' if WIN else 'Menlo'
COLORS = [ACC, '#5ad1ff', '#ff6ad5', '#9dff6a']
KEY = '#010203'                   # transparent colour for cursor windows
CW, CH, TIPX, TIPY = 560, 230, 150, 70  # cursor window size and where the arrow tip sits in it
SSL_CTX = ssl.create_default_context(cafile=certifi.where())
RELEASE = 'https://github.com/maxvolkan/ableton-multiplayer/releases/download/latest/'
NTFY = 'https://ntfy.sh/'  # friends' lobby: free public pub/sub; each app posts to 'amp-<its random friend code>'
CODE_RE = r'^[a-z0-9]+(?:-[a-z0-9]+)+$'
ARROW = [0, 0, 0, 18, 4.6, 13.8, 7.8, 20.6, 10.6, 19.4, 7.6, 12.8, 13.4, 12.8]

try:
    import Quartz  # macOS only (pip install pyobjc-framework-Quartz): lets us find Ableton's window + mouse buttons
except ImportError:
    Quartz = None

if WIN:
    import ctypes
    from ctypes import wintypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels, so cursor maths matches window positions
    except Exception:
        pass
    user32 = ctypes.windll.user32


def ableton_window():
    """(hwnd, title) of Ableton's main window, or (None, None). Windows only."""
    if not WIN:
        return None, None
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n and user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if ' - Ableton Live' in buf.value:
                found.append((hwnd, buf.value))
                return False
        return True
    user32.EnumWindows(cb, 0)
    return found[0] if found else (None, None)


def window_pid(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def set_name(title):
    name = title.split(' - Ableton Live')[0].rstrip('*').strip()
    return re.sub(r'\s*\[.*\]$', '', name)


def find_open_set(name):
    """Guess the open set's .als from Ableton's own log and recent-files list."""
    logs = glob.glob(os.path.join(os.environ.get('APPDATA', ''), 'Ableton', 'Live *', 'Preferences', 'Log.txt'))
    logs += glob.glob(os.path.join(HOME, 'Library', 'Preferences', 'Ableton', 'Live *', 'Log.txt'))
    if not logs:
        return None
    log = max(logs, key=os.path.getmtime)
    with open(log, 'rb') as fh:
        fh.seek(max(0, os.path.getsize(log) - 4_000_000))
        text = fh.read().decode('utf-8', 'replace')
    cands = re.findall(r'Loading document "([^"]+\.als)"', text)[::-1]
    if name is None:  # no window title to check against: trust only the latest load
        cands = cands[:1]
    else:
        try:
            prefs = open(os.path.join(os.path.dirname(log), 'Preferences.cfg'), 'rb').read()
            cands += [p.decode('utf-8', 'replace') for p in
                      re.findall(rb'(?:[A-Za-z]:|/Users)/[^\x00-\x1f"<>|]*?\.als', prefs)]
        except OSError:
            pass
    for p in cands:
        p = os.path.normpath(p)
        if not os.path.isfile(p) and '&&' in p:  # Live's log doubles '&' ("Samples && Sounds")
            p = p.replace('&&', '&')
        if '/Templates/' in p.replace('\\', '/') or 'Defaults' in p or not os.path.isfile(p):
            if name is None:
                return None
            continue
        if name is None or os.path.splitext(os.path.basename(p))[0] == name:
            return p
    if name is None:
        return None
    # Not in the log (crash recovery, "Save As" to a new place...): look for <name>.als near the sets Ableton
    # knows about and in the usual folders; the newest one wins.
    roots = {os.path.dirname(os.path.dirname(os.path.normpath(p.replace('&&', '&')))) for p in cands}
    roots |= {os.path.join(HOME, d) for d in ('Documents', 'Music', 'Desktop', 'Downloads',
                                               os.path.join('OneDrive', 'Documents'))}
    found, deadline = [], time.time() + 4
    for root in roots:
        for dirpath, dirs, files in os.walk(root):
            if time.time() > deadline:
                break
            if dirpath[len(root):].count(os.sep) >= 4 or os.path.basename(dirpath) in ('Backup', 'node_modules'):
                dirs[:] = []
            if name + '.als' in files and not re.search(r'[\\/](BaseFiles|Crash|Preferences)[\\/]', dirpath + os.sep):
                found.append(os.path.join(dirpath, name + '.als'))
    return max(found, key=os.path.getmtime) if found else None


def safe_rel(rel):
    """Turn a path from the friend into a local relative path, refusing anything that escapes the project."""
    parts = rel.replace('\\', '/').split('/')
    if rel.startswith(('/', '\\')) or any(p in ('', '.', '..') for p in parts):
        raise ValueError('refusing path %r' % rel)
    # Mac names can hold characters Windows refuses ("Invalid argument"): swap them, the same way on both sides
    parts = [re.sub(r'[\x00-\x1f<>:"|?*]', '_', p).rstrip(' .') or '_' for p in parts]
    return os.path.join(*parts)


TRANSPORT = ('s.play', 's.pos', 's.loop', 's.lstart', 's.llen')


def pretty_id(fid):
    return '-'.join(fid[i:i + 4] for i in range(0, len(fid), 4)).upper()


def parse_presence(text):
    """ntfy poll lines -> {friend id: newest {'code', 'set', 'name'}}. Anyone who knows a friend code can post to
    its topic, so keep only well-formed tunnel codes (never a ws:// address pointing somewhere else)."""
    out = {}
    for line in text.splitlines():
        try:
            ev = json.loads(line)
            p = json.loads(ev['message']) if ev.get('event') == 'message' else None
            if not (isinstance(p, dict) and ev['topic'].startswith('amp-')):
                continue
            code = p.get('code')
            out[ev['topic'][4:]] = {'code': code if isinstance(code, str) and re.match(CODE_RE, code) else None,
                                    'set': str(p.get('set') or '')[:60], 'name': str(p.get('name') or '')[:30]}
        except (ValueError, KeyError, TypeError):
            pass
    return out


def mix(a, b, t):
    """Colour between hex a and b."""
    ca, cb = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return '#%02x%02x%02x' % tuple(round(x + (y - x) * t) for x, y in zip(ca, cb))


def walk(obj, fn):
    if isinstance(obj, list):
        return [walk(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: walk(v, fn) for k, v in obj.items()}
    return fn(obj) if isinstance(obj, str) else obj


_hashes = {}


def file_hash(path):
    """sha1 of a file, cached by size and modified time; None if it isn't there."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (os.path.normpath(path), st.st_size, st.st_mtime)
    if key not in _hashes:
        h = hashlib.sha1()
        with open(path, 'rb') as fh:
            for block in iter(lambda: fh.read(1 << 20), b''):
                h.update(block)
        _hashes[key] = h.hexdigest()
    return _hashes[key]


def open_file(path):
    if WIN:
        os.startfile(path)
    else:
        subprocess.Popen(['open', path])


def install_script():
    """Copy the Remote Script into Ableton's User Library. Returns a message, or None if already up to date."""
    src = os.path.join(HERE, 'remote_script', 'AbletonMultiplayer', '__init__.py')
    for lib in LIBS:
        if os.path.isdir(lib):
            dst_dir = os.path.join(lib, 'Remote Scripts', 'AbletonMultiplayer')
            dst = os.path.join(dst_dir, '__init__.py')
            if os.path.isfile(dst) and open(dst, 'rb').read() == open(src, 'rb').read():
                return None
            os.makedirs(dst_dir, exist_ok=True)
            shutil.copy(src, dst)
            return 'Installed the Ableton script. If Ableton is open, restart it.'
    return 'Could not find your Ableton User Library. Is Ableton installed?'


def download(url, path):
    with urllib.request.urlopen(url, context=SSL_CTX) as r, open(path, 'wb') as fh:
        shutil.copyfileobj(r, fh)


def cloudflared():
    exe = os.path.join(APPDIR, 'bin', 'cloudflared.exe' if WIN else 'cloudflared')
    if os.path.isfile(exe):
        return exe
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    base = 'https://github.com/cloudflare/cloudflared/releases/latest/download/'
    if WIN:
        download(base + 'cloudflared-windows-amd64.exe', exe + '.part')
        os.replace(exe + '.part', exe)
    else:
        arch = 'arm64' if platform.machine() == 'arm64' else 'amd64'
        tgz = exe + '.tgz'
        download(base + 'cloudflared-darwin-%s.tgz' % arch, tgz)
        with tarfile.open(tgz) as tf:
            tf.extract('cloudflared', os.path.dirname(exe), filter='data')
        os.remove(tgz)
        os.chmod(exe, 0o755)
    return exe


def resolve(host):
    """Normal DNS first; if that says "no such name" (brand-new tunnel names take a while to reach every ISP),
    ask Cloudflare's DNS directly over HTTPS."""
    try:
        return socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)[0][4][0]
    except socket.gaierror:
        req = urllib.request.Request('https://1.1.1.1/dns-query?name=%s&type=A' % urllib.parse.quote(host),
                                     headers={'accept': 'application/dns-json'})
        ips = [a['data'] for a in json.load(urllib.request.urlopen(req, timeout=10, context=SSL_CTX)).get('Answer', [])
               if a.get('type') == 1]
        if not ips:
            raise
        return ips[0]


def open_ws(url, **kw):
    u = urllib.parse.urlsplit(url)
    if u.scheme == 'wss':  # connect to the resolved address ourselves; TLS still checks the real hostname
        sock = socket.create_connection((resolve(u.hostname), u.port or 443), timeout=30)
        return connect(url, sock=sock, ssl=SSL_CTX, **kw)
    return connect(url, **kw)


class App:
    def __init__(self, root):
        self.root = root
        os.makedirs(APPDIR, exist_ok=True)
        try:
            self.cfg = json.load(open(CFG))
        except Exception:
            self.cfg = {}
        self.q = queue.Queue()           # callables to run on the tk thread
        self.ws = None
        self.wslock = threading.Lock()
        self.local = None
        self.conns = []                  # every open connection from a Remote Script
        self.local_t = 0
        self.script_ver = None
        self.llock = threading.Lock()
        self.sending = threading.Lock()  # one project transfer at a time
        self.role = None
        self.code = ''
        self.me = self.cfg.get('name') or os.environ.get('USERNAME') or os.environ.get('USER') or 'me'
        self.als = None
        self.projdir = None
        self.rels = {}                   # local abs path -> project-relative name the friend knows it by
        self.shared = set()              # project-relative files both sides have
        self.ready = False               # safe to apply friend's changes to the open set?
        self.wait_reload = None
        self.got_project = False
        self.recv_total = self.recv_done = 0
        self.recv_t0 = self.recv_shown = 0
        self.chunks = {}                 # joiner: rel -> chunk indexes received so far
        self.done_files = set()          # joiner: files fully received
        self.pending_proj = None         # joiner: 'open the project' message, waiting for the last file
        self.peer_files = set()          # host: files the friend already has (they tell us)
        self.have_evt = threading.Event()  # host: friend answered which offered files they already have
        self.vals = {}                   # key -> last value either of us set (wire form), for undo
        self.key_t = {}                  # key -> edit number of the friend's last change to it
        self.seq = 0                     # counts edits (both of us): orders them where clock ticks can't
        self.last_author = None          # 'me' / 'friend': whose edit is on top of Ableton's (shared) undo list
        self.my_undo = []                # my edits, oldest first: {'t', 'old': {key: value}, 'what': [..], 'ops': bool}
        self.undo_quiet = 0              # until then, changes are Ableton undoing mine: not new edits
        self.live_pid = None             # Ableton's process, for the undo shortcut
        self.dirty_mt = None             # .als modified time when the set was first edited after its last save
        self.alias = {}                  # joiner: rel -> other local name, when Ableton holds the real one open
        self.again = False               # host: friend reconnected mid-transfer, do another pass for the gaps
        self.tunnel = None
        self.mine = self.theirs = None   # (digest, names) of each side's set
        self.benign = set()              # (my hash, their hash) pairs that differ only by knobs one Live version lacks
        self.theirs_t = 0
        self.prev_diff = set()
        self.missing = {'You': [], 'Friend': []}
        self.peer, self.peer_t = None, 0
        self.feed_rows = {}
        self.cursors = {}
        self.last_sent = (None, 0)
        self.ab_cache = (0, None, None)
        self.frame_t = time.time()
        self.ab_front = False
        self.trace = collections.deque(maxlen=300)
        self.ab_text = None
        self.lay = None                  # Ableton layout (layout.read), refreshed by layout_loop
        self.als_mtime = None            # last seen save time of our set: a new one means "you saved"
        self.pending_save = None         # friend's save, waiting for LOAD
        self.bounce_vars = []
        self.play_sync = tk.BooleanVar(value=bool(self.cfg.get('play_sync', False)))
        self.presence = {}               # friend id -> {'code', 'set', 'name'} while they share a set
        self.friend_w = {}               # friend id -> that row's widgets
        self.tweens = {}                 # animation key -> its current run (a newer one cancels the older)
        self._ui()
        if sys.platform == 'darwin':  # give run_mac.command the app icon in Finder (redone each start; git drops it)
            try:
                from AppKit import NSImage, NSWorkspace
                NSWorkspace.sharedWorkspace().setIcon_forFile_options_(
                    NSImage.alloc().initWithContentsOfFile_(os.path.join(HERE, 'icon.png')),
                    os.path.join(HERE, 'run_mac.command'), 0)
            except Exception:
                pass
        if layout:
            self._bg(self.layout_loop)
            if Quartz and hasattr(layout, 'trusted'):
                layout.trusted(True)  # macOS asks once: lets us see where tracks are in Ableton
        msg = install_script()
        if msg:
            self.log(msg)
        self._bg(self.local_server)
        if getattr(sys, 'frozen', False) and not os.environ.get('AMP_LOCAL'):
            self._bg(self.self_update)
        if not os.environ.get('AMP_LOCAL'):
            self._bg(self.undo_keys)
            self._bg(self.friends_loop)
        self.root.protocol('WM_DELETE_WINDOW', self.quit)
        root.after(16, self.tick)
        root.after(4000, self.check_sync)

    # ---------- undo: Ctrl/Cmd+Z only ever undoes my own edits ----------
    @staticmethod
    def edits(st):
        return [k for k in st if k not in TRANSPORT and not k.startswith('v.')]

    def record_mine(self, m, wire):
        keys = self.edits(wire)
        now = time.time()
        if not (keys or m.get('ops')):
            return
        if now < self.undo_quiet:  # Ableton undoing my last edit: the values change, but it's not a new edit
            self.vals.update({k: wire[k] for k in keys})
            self.last_author = 'me'
            return
        last = self.my_undo[-1] if self.my_undo else None
        if not (last and self.last_author == 'me' and now - last['t'] < 1.5):  # a knob drag is one edit
            last = {'t': now, 'old': {}, 'what': [], 'ops': False}
            self.my_undo = self.my_undo[-199:] + [last]
        self.seq += 1
        last['t'], last['n'] = now, self.seq
        last['ops'] = last['ops'] or bool(m.get('ops'))
        for k in keys:
            if k not in last['old'] and k in self.vals:
                last['old'][k] = self.vals[k]
            self.vals[k] = wire[k]
        last['what'] = (last['what'] + [v for k, v in m.get('info', {}).items() if k in keys])[-3:]
        self.last_author = 'me'

    def record_theirs(self, m):
        keys = self.edits(m['set'])
        self.vals.update({k: m['set'][k] for k in keys})
        if not m.get('full') and (keys or m.get('ops')):
            self.seq += 1
            self.key_t.update({k: self.seq for k in keys})
            self.last_author = 'friend'

    def on_undo_key(self):
        """Called by the keyboard hook for Ctrl/Cmd+Z in Ableton. True = we handle it (Ableton never sees it)."""
        if not (self.ws and self.ready and self.peer and time.time() - self.peer_t < 30):
            return False  # alone: Ableton's own undo is right
        if self.last_author == 'friend':
            self.ui(self.undo_mine)
            return True
        # my edit is on top of Ableton's list: let Ableton undo it (it knows how to undo everything)
        if self.my_undo:
            self.my_undo.pop()
        self.undo_quiet = time.time() + 1.5
        return False

    def undo_mine(self):
        if not self.my_undo:
            return self.say("Nothing of yours to undo. (Ctrl+Z never undoes your friend's edits.)")
        e = self.my_undo.pop()
        back = {k: v for k, v in e['old'].items() if self.key_t.get(k, 0) < e['n']}
        kept = len(e['old']) - len(back)
        if back:
            self.to_local({'ops': [], 'set': walk(back, self.path_in)})
            self.send({'t': 'live', 'name': self.me, 'ops': [], 'set': back,
                       'info': {k: 'Undo' for k in back}})
            self.vals.update(back)
            self.mark_dirty()
        what = '; '.join(e['what']) or '%d setting(s)' % len(back)
        note = 'Undid: ' + what
        if kept:
            note += '. (%d setting(s) your friend changed since were left alone.)' % kept
        if e['ops']:
            note += " Added/removed tracks or devices can't be undone after your friend edited: do that by hand."
        self.say(note)

    def undo_keys(self):
        """Catch Ctrl+Z (Windows) / Cmd+Z (Mac) on its way to Ableton."""
        try:
            (self._undo_hook_win if WIN else self._undo_tap_mac)()
        except Exception as e:
            self.log('Own-undo shortcut unavailable (%s). Ctrl/Cmd+Z works as usual.' % e)

    def _undo_hook_win(self):
        WM_KEYDOWN, WM_SYSKEYDOWN, VK_Z, VK_CONTROL, VK_SHIFT, VK_MENU = 0x100, 0x104, 0x5A, 0x11, 0x10, 0x12

        class KB(ctypes.Structure):
            _fields_ = [('vk', wintypes.DWORD), ('scan', wintypes.DWORD), ('flags', wintypes.DWORD),
                        ('time', wintypes.DWORD), ('extra', ctypes.c_size_t)]
        LRESULT = ctypes.c_ssize_t
        PROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = LRESULT
        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, PROC, wintypes.HINSTANCE, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        down = lambda vk: user32.GetAsyncKeyState(vk) & 0x8000

        def proc(n, w, l):
            try:
                if n == 0 and w in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    k = ctypes.cast(l, ctypes.POINTER(KB)).contents
                    if (k.vk == VK_Z and down(VK_CONTROL) and not down(VK_SHIFT) and not down(VK_MENU)
                            and self.ab_cache[2] and window_pid(user32.GetForegroundWindow()) == self.ab_cache[2]
                            and self.on_undo_key()):
                        return 1  # swallowed: Ableton doesn't undo the friend's edit
            except Exception:
                pass
            return user32.CallNextHookEx(None, n, w, l)
        self._hook_proc = PROC(proc)  # keep a reference, or Windows calls freed memory
        if not user32.SetWindowsHookExW(13, self._hook_proc, None, 0):  # WH_KEYBOARD_LL
            raise OSError('no keyboard hook')
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass

    def _undo_tap_mac(self):
        Q = Quartz

        def cb(proxy, kind, event, refcon):
            if kind in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                Q.CGEventTapEnable(self._tap, True)
                return event
            try:
                flags = Q.CGEventGetFlags(event)
                code = Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
                n, ch = Q.CGEventKeyboardGetUnicodeString(event, 4, None, None)
                is_z = (ch or '').lower() == 'z' if n else code == 6
                pid = Q.CGEventGetIntegerValueField(event, Q.kCGEventTargetUnixProcessID)
                if (is_z and flags & Q.kCGEventFlagMaskCommand and not flags & Q.kCGEventFlagMaskShift
                        and not flags & Q.kCGEventFlagMaskAlternate and pid and pid == self.live_pid
                        and self.on_undo_key()):
                    return None  # swallowed
            except Exception:
                pass
            return event
        self._tap_cb = cb
        self._tap = Q.CGEventTapCreate(Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionDefault,
                                       1 << Q.kCGEventKeyDown, cb, None)
        if not self._tap:
            raise OSError('allow Ableton Multiplayer under Privacy & Security > Accessibility')
        src = Q.CFMachPortCreateRunLoopSource(None, self._tap, 0)
        Q.CFRunLoopAddSource(Q.CFRunLoopGetCurrent(), src, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(self._tap, True)
        Q.CFRunLoopRun()

    # ---------- updates: the built app replaces itself with the newest GitHub build at startup ----------
    def self_update(self):
        exe = sys.executable
        if WIN:
            try:
                os.remove(exe + '.old')  # left over from the last update
            except OSError:
                pass
        plat = 'win' if WIN else 'mac'
        try:
            with urllib.request.urlopen(RELEASE + 'version-%s.txt' % plat, timeout=10, context=SSL_CTX) as r:
                newest = int(r.read().decode().strip())
        except Exception:
            return  # offline or GitHub down: run this version
        tried = os.path.join(APPDIR, 'update_tried.txt')
        if newest <= APP_VERSION or (os.path.isfile(tried) and open(tried).read() == str(newest)):
            return  # current, or that update already failed once: don't loop
        open(tried, 'w').write(str(newest))
        app_dir = os.path.abspath(os.path.join(exe, '..', '..', '..'))  # Mac: .../Ableton Multiplayer.app
        if not WIN and '/AppTranslocation/' in app_dir:
            return self.say('v%d is out. To update automatically, drag Ableton Multiplayer into Applications '
                            'and open it from there.' % newest)
        self.say('Updating to v%d...' % newest)
        try:
            if WIN:
                download(RELEASE + 'Ableton.Multiplayer.exe', exe + '.new')
                os.replace(exe, exe + '.old')  # Windows lets a running exe be renamed, not overwritten
                os.replace(exe + '.new', exe)
                # a fresh start, not a child of this one (whose unpacked files vanish when it exits)
                subprocess.Popen([exe], env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1'))
            else:
                tmp = tempfile.mkdtemp()
                download(RELEASE + 'Ableton-Multiplayer-mac.zip', os.path.join(tmp, 'a.zip'))
                subprocess.run(['ditto', '-x', '-k', os.path.join(tmp, 'a.zip'), tmp], check=True)
                shutil.rmtree(app_dir)
                shutil.move(os.path.join(tmp, 'Ableton Multiplayer.app'), app_dir)
                subprocess.Popen(['open', '-n', app_dir])
        except Exception as e:
            return self.say('Could not update to v%d (%s). This version still works.' % (newest, e))
        os._exit(0)

    # ---------- window ----------
    def _ui(self):
        r = self.root
        r.title('Ableton Multiplayer')
        try:
            r.iconphoto(True, tk.PhotoImage(file=os.path.join(HERE, 'icon.png')))
        except tk.TclError:
            pass
        r.geometry('640x720')
        r.minsize(520, 460)
        r.configure(bg=BG)
        if WIN:
            try:  # dark title bar
                r.update_idletasks()
                ctypes.windll.dwmapi.DwmSetWindowAttribute(user32.GetParent(r.winfo_id()), 20,
                                                           ctypes.byref(ctypes.c_int(1)), 4)
            except Exception:
                pass
        st = ttk.Style()
        st.theme_use('clam')
        st.configure('Treeview', background=BG, fieldbackground=BG, foreground=FG, font=(MONO, 9),
                     rowheight=20, borderwidth=0)
        st.map('Treeview', background=[('selected', '#1e1e1e')], foreground=[('selected', FG)])
        st.layout('Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])
        st.configure('bar.Horizontal.TProgressbar', troughcolor=LINE, background=FG, bordercolor=BG,
                     lightcolor=FG, darkcolor=FG, thickness=3)

        f = tk.Frame(r, bg=BG, padx=28, pady=22)
        f.pack(fill='both', expand=True)
        tk.Label(f, text='Ableton Multiplayer', font=('Arial', 22), fg=ACC, bg=BG).pack(anchor='w')
        self.ab_lbl = tk.Label(f, font=(MONO, 9), fg=DIM, bg=BG, wraplength=580, justify='left')
        self.ab_lbl.pack(anchor='w', pady=(2, 16))

        self.start_box = tk.Frame(f, bg=BG)
        self.start_box.pack(fill='x')
        top = tk.Frame(self.start_box, bg=BG)
        top.pack(fill='x', pady=(0, 10))
        tk.Label(top, text='NAME', font=(MONO, 8, 'bold'), fg=DIM, bg=BG, width=6, anchor='w').pack(side='left')
        self.name_e = self.entry(top, 16)
        self.name_e.insert(0, self.me)
        self.name_e.pack(side='left', ipady=3)
        bottom = tk.Frame(self.start_box, bg=BG)
        bottom.pack(fill='x')
        self.btn(bottom, 'SHARE MY OPEN SET', self.start_host).pack(side='left')
        tk.Label(bottom, text='  or  ', font=(MONO, 9), fg=DIM, bg=BG).pack(side='left')
        self.code_e = self.entry(bottom, 28)
        self.code_e.pack(side='left', ipady=3, fill='x', expand=True)
        self.code_e.bind('<Return>', lambda e: self.start_join())
        tk.Label(bottom, text=' ', bg=BG).pack(side='left')
        self.btn(bottom, 'PASTE', self.paste_code).pack(side='left')
        tk.Label(bottom, text=' ', bg=BG).pack(side='left')
        self.btn(bottom, 'JOIN', self.start_join).pack(side='left')

        fb = tk.Frame(self.start_box, bg=BG)
        fb.pack(fill='x', pady=(22, 0))
        head = tk.Frame(fb, bg=BG)
        head.pack(fill='x')
        tk.Label(head, text='FRIENDS', font=(MONO, 8, 'bold'), fg=DIM, bg=BG).pack(side='left')
        tk.Label(head, text='   YOUR CODE ', font=(MONO, 8), fg=DIM, bg=BG).pack(side='left')
        self.id_lbl = tk.Label(head, text=pretty_id(self.my_id()), font=(MONO, 9, 'bold'), fg=ACC, bg=BG,
                               cursor='hand2')
        self.id_lbl.pack(side='left')
        self.id_lbl.bind('<Button-1>', lambda e: self.copy_id())
        self.btn(head, 'ADD', self.add_friend).pack(side='right')
        self.friend_e = self.entry(head, 16)
        self.friend_e.pack(side='right', ipady=2, padx=(0, 6))
        self.friend_e.bind('<Return>', lambda e: self.add_friend())
        tk.Label(head, text="FRIEND'S CODE", font=(MONO, 8), fg=DIM, bg=BG).pack(side='right', padx=(0, 6))
        tk.Frame(fb, height=1, bg=LINE).pack(fill='x', pady=(8, 2))
        self.friend_list = tk.Frame(fb, bg=BG)
        self.friend_list.pack(fill='x')
        self.friend_none = tk.Label(fb, font=(MONO, 9), fg=DIM, bg=BG, anchor='w', justify='left',
                                    text="Swap codes with a friend and add theirs. Whenever they share a set, "
                                         "it lights up here: one click and you're in.", wraplength=560)
        for fid in self.cfg.get('friends', {}):
            self.friend_row(fid)
        self.show_friends()

        self.say_lbl = tk.Label(f, text='Share the set you have open, or paste a code and join.', font=(MONO, 11), fg=FG, bg=BG, wraplength=580, justify='left', anchor='w')
        self.say_lbl.pack(fill='x', pady=(14, 0))
        self.code_row = tk.Frame(f, bg=BG)
        self.code_lbl = tk.Label(self.code_row, font=(MONO, 15, 'bold'), fg=ACC, bg=BG)
        self.code_lbl.pack(side='left')
        self.btn(self.code_row, 'COPY', self.copy_code).pack(side='left', padx=12)
        self.prog = ttk.Progressbar(f, maximum=100, style='bar.Horizontal.TProgressbar')

        self.sync_row = tk.Frame(f, bg=BG)
        self.sync_lbl = tk.Label(self.sync_row, font=(MONO, 10), fg=DIM, bg=BG)
        self.sync_lbl.pack(side='left')
        self.fix_btn = self.btn(self.sync_row, 'FIX', self.fix_sync)
        self.resend_btn = self.btn(self.sync_row, 'RE-SEND PROJECT', self.resend)
        self.warn_lbl = tk.Label(f, font=(MONO, 9), fg=ACC, bg=BG, wraplength=580, justify='left')
        self.load_row = tk.Frame(f, bg=BG)
        self.load_lbl = tk.Label(self.load_row, font=(MONO, 9), fg=ACC, bg=BG, wraplength=380, justify='left')
        self.load_lbl.pack(side='left')
        self.btn(self.load_row, 'LOAD THEIR SAVE', self.load_save).pack(side='right')
        self.bounce_box = tk.Frame(f, bg=BG)
        tk.Checkbutton(f, text='Play / stop / playhead together', variable=self.play_sync, command=self.save_play_sync,
                       font=(MONO, 9), fg=DIM, bg=BG, activebackground=BG, activeforeground=FG,
                       selectcolor=BG, highlightthickness=0, bd=0).pack(side='bottom', anchor='w', pady=(8, 0))

        self.feed = ttk.Treeview(f, columns=('who', 'what'), show='', height=8)
        self.feed.column('who', width=110, stretch=False)
        self.feed.column('what', width=440)
        self.feed.tag_configure('you', foreground=FG)
        self.feed.tag_configure('friend', foreground=ACC)
        self.feed.tag_configure('sys', foreground=DIM)
        self.feed.pack(side='bottom', fill='both', expand=True, pady=(16, 0))
        tk.Frame(f, height=1, bg=LINE).pack(side='bottom', fill='x')

    def btn(self, parent, text, cmd):
        b = tk.Label(parent, text=text, bg=FG, fg=BG, font=(MONO, 9, 'bold'), padx=12, pady=5, cursor='hand2')
        b.bind('<Button-1>', lambda e: (self.press(b), cmd()))
        b.bind('<Enter>', lambda e: self.fade(b, 'bg', ACC, 140))
        b.bind('<Leave>', lambda e: self.fade(b, 'bg', FG, 260))
        return b

    # ---------- animation: ease-out tweens on the tk clock ----------
    def tween(self, ms, step, done=None, key=None):
        """Call step(eased 0..1) every frame for ms milliseconds. A newer tween with the same key cancels this one."""
        run, t0 = object(), time.time()
        self.tweens[key] = run

        def f():
            if self.tweens.get(key) is not run:
                return
            t = min(1.0, (time.time() - t0) * 1000 / ms)
            try:
                step(1 - (1 - t) ** 3)  # ease-out cubic: fast start, soft landing
            except tk.TclError:
                return  # widget gone
            if t < 1:
                self.root.after(15, f)
            else:
                self.tweens.pop(key, None)
                if done:
                    done()
        f()

    def fade(self, w, opt, to, ms=200):
        start = w.cget(opt)
        if not start.startswith('#'):
            start = FG
        self.tween(ms, lambda t: w.config(**{opt: mix(start, to, t)}), key=(str(w), opt))

    def press(self, b):
        self.tween(220, lambda t: b.config(bg=mix(BG, ACC, 0.35 + 0.65 * t)), key=(str(b), 'bg'))

    def slide(self, w, h0, h1, ms=280, done=None):
        """Grow/shrink a frame's height (its children stay put; the frame clips them)."""
        w.pack_propagate(False)
        self.tween(ms, lambda t: w.config(height=max(1, round(h0 + (h1 - h0) * t))), done, key=(str(w), 'h'))

    def entry(self, parent, width):
        return tk.Entry(parent, width=width, bg=FG, fg=BG, relief='flat', font=(MONO, 10, 'bold'),
                        insertbackground=BG, selectbackground=ACC, selectforeground=BG)

    def ui(self, fn, *a, **kw):
        """Run fn on the tk thread (background threads must never touch widgets)."""
        self.q.put(lambda: fn(*a, **kw))

    def _bg(self, fn, *a):
        threading.Thread(target=fn, args=a, daemon=True).start()

    def log(self, msg):
        self.ui(self.add_feed, '', None, msg)

    def say(self, msg):
        self.ui(self._say, msg)
        self.log(msg)

    def _say(self, msg):
        if self.say_lbl.cget('text') != msg:
            self.say_lbl.config(text=msg, fg=BG)
            self.fade(self.say_lbl, 'fg', FG, 320)

    def add_feed(self, who, key, text):
        """New row at the top; repeated changes to the same knob within 4s update one row instead of spamming."""
        now = time.time()
        vals = (who, text)
        tag = 'sys' if not who else ('you' if who == 'You' else 'friend')
        row = self.feed_rows.get((who, key)) if key else None
        if row and now - row[1] < 4 and self.feed.exists(row[0]):
            self.feed.item(row[0], values=vals)
            self.feed.move(row[0], '', 0)
            iid = row[0]
        else:
            iid = self.feed.insert('', 0, values=vals, tags=(tag,))
            kids = self.feed.get_children()
            if len(kids) > 500:
                self.feed.delete(*kids[500:])
        if key:
            self.feed_rows[(who, key)] = (iid, now)

    def paste_code(self):
        try:
            text = self.root.clipboard_get().strip()
        except tk.TclError:
            return
        self.code_e.delete(0, 'end')
        self.code_e.insert(0, text)

    def report(self, e):
        """An error: once on screen, every time into errors.log, and to the friend's friend_errors.log."""
        import traceback
        if 'application has been destroyed' in str(e):
            return  # just closing the app
        tb = traceback.format_exc()
        print(tb)
        key = tb.strip().splitlines()[-2:]
        first = key != getattr(self, 'last_err', None)
        self.last_err = key
        if first:
            self.log('Error (v%d): %r' % (APP_VERSION, e))
            stamp = time.strftime('%Y-%m-%d %H:%M:%S')
            try:
                with open(os.path.join(APPDIR, 'errors.log'), 'a', encoding='utf-8') as fh:
                    fh.write('%s v%d %s\n%s\n' % (stamp, APP_VERSION, platform.system(), tb))
            except OSError:
                pass
            self.send({'t': 'err', 'name': self.me, 'v': APP_VERSION, 'os': platform.system(), 'tb': tb[-3000:]},
                      block=False)

    def dump(self, name, obj):
        try:
            with open(os.path.join(APPDIR, name), 'w', encoding='utf-8') as fh:
                json.dump(obj, fh, default=str)
        except (OSError, TypeError, ValueError):
            pass

    @staticmethod
    def return_names(vals):
        """Send/apply return names without Live's letter ('A-Reverb' -> 'Reverb'); Live adds the letter back.
        ponytail: a return the user really named like 'B-Side' loses its 'B-' too."""
        for k in list(vals):
            if re.match(r'^r\d+\.name$', k) and isinstance(vals[k], str):
                vals[k] = re.sub(r'^([A-L]-)+', '', vals[k]) or vals[k]

    def drop_play(self, m):
        """Private to each computer: solo always, play/stop unless 'Play / stop together' is ticked."""
        for k in [k for k in m['set'] if self.private(k)]:
            m['set'].pop(k, None)
            m.get('info', {}).pop(k, None)

    def private(self, k):
        if k in TRANSPORT:  # transport, playhead and loop: only with 'Play / stop together'
            return not self.cfg.get('play_sync')  # plain dict: read from network threads, tk vars can't be
        return k.endswith('.solo')

    def save_play_sync(self):
        self.cfg['play_sync'] = self.play_sync.get()
        json.dump(self.cfg, open(CFG, 'w'))

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.code)
        self.log('Code copied. Paste it to your friend.')

    def quit(self):
        if self.role == 'host' and self.code:
            try:
                self.announce(False)  # friends see us go offline now, not in 2 minutes
            except Exception:
                pass
        if self.tunnel:  # (also killed at exit below, in case the window dies some other way)
            self.tunnel.terminate()
        self.root.destroy()

    def lock_start(self):
        self.me = self.name_e.get().strip() or 'me'
        self.cfg['name'] = self.me
        json.dump(self.cfg, open(CFG, 'w'))
        self.slide(self.start_box, self.start_box.winfo_height(), 1, 320, self.start_box.pack_forget)
        self.sync_row.pack(fill='x', pady=(12, 0), after=self.say_lbl)

    # ---------- friends: see when they share a set, join with one click ----------
    def save_cfg(self):
        with open(CFG, 'w') as fh:
            json.dump(self.cfg, fh)

    def my_id(self):
        if not self.cfg.get('id'):
            self.cfg['id'] = secrets.token_hex(6)  # unguessable: it's the only key to your lobby
            self.save_cfg()
        return self.cfg['id']

    def copy_id(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(pretty_id(self.my_id()))
        self.id_lbl.config(text='COPIED', fg=FG)
        self.root.after(900, lambda: (self.id_lbl.config(text=pretty_id(self.my_id()), fg=BG),
                                      self.fade(self.id_lbl, 'fg', ACC, 300)))

    def add_friend(self):
        fid = re.sub(r'[^0-9a-f]', '', self.friend_e.get().lower())
        if len(fid) != 12:
            return self.say("A friend code looks like %s (theirs is at the top of their FRIENDS list)."
                            % pretty_id(self.my_id()))
        if fid == self.my_id():
            return self.say("That's your own code. Send it to your friend and add theirs.")
        self.friend_e.delete(0, 'end')
        if fid in self.cfg.setdefault('friends', {}):
            return self.say('Already in your friends list.')
        self.cfg['friends'][fid] = {'name': ''}
        self.save_cfg()
        self.friend_row(fid, grow=True)
        self.show_friends()
        self.say('Added. When they share a set, it shows up in your list.')

    def remove_friend(self, fid):
        self.cfg.get('friends', {}).pop(fid, None)
        self.save_cfg()
        w = self.friend_w.pop(fid, None)
        if w:
            self.slide(w['row'], w['row'].winfo_height(), 1, 220, lambda: (w['row'].destroy(), self.show_friends()))

    def friend_row(self, fid, grow=False):
        row = tk.Frame(self.friend_list, bg=BG, height=1 if grow else 36)
        row.pack_propagate(False)
        row.pack(fill='x')
        dot = tk.Canvas(row, width=10, height=10, bg=BG, highlightthickness=0)
        dot.pack(side='left', padx=(2, 10))
        oval = dot.create_oval(1, 1, 9, 9, fill=LINE, outline='')
        name = tk.Label(row, font=(MONO, 10, 'bold'), fg=FG, bg=BG)
        name.pack(side='left')
        status = tk.Label(row, font=(MONO, 9), fg=DIM, bg=BG)
        status.pack(side='left', padx=10)
        x = tk.Label(row, text='×', font=(MONO, 12), fg=LINE, bg=BG, cursor='hand2')
        x.pack(side='right', padx=(8, 0))
        x.bind('<Button-1>', lambda e: self.remove_friend(fid))
        x.bind('<Enter>', lambda e: self.fade(x, 'fg', FG, 120))
        x.bind('<Leave>', lambda e: self.fade(x, 'fg', LINE, 250))
        join = self.btn(row, 'JOIN', lambda: self.join_friend(fid))
        self.friend_w[fid] = {'row': row, 'dot': dot, 'oval': oval, 'name': name, 'status': status,
                              'join': join, 'live': None}
        if grow:
            self.slide(row, 1, 36, 320)

    def show_friends(self):
        """Refresh every row from the latest presence; a friend going live fades in."""
        self.friend_none.pack_forget() if self.friend_w else self.friend_none.pack(fill='x', pady=(6, 0))
        for fid, w in self.friend_w.items():
            p = self.presence.get(fid) or {}
            live = bool(p.get('code'))
            saved = self.cfg.get('friends', {}).get(fid, {})
            if p.get('name') and saved.get('name') != p['name']:  # they renamed themselves (or we just met)
                saved['name'] = p['name']
                self.save_cfg()
            w['name'].config(text=saved.get('name') or pretty_id(fid))
            if live == w['live'] and (not live or w['status'].cget('text') == 'sharing  %s' % p['set']):
                continue
            w['live'] = live
            if live:
                w['status'].config(text='sharing  %s' % p['set'], fg=BG)
                self.fade(w['status'], 'fg', ACC, 500)
                w['join'].pack(side='right')
            else:
                w['status'].config(text='offline', fg=DIM)
                w['join'].pack_forget()
                w['dot'].itemconfig(w['oval'], fill=LINE)

    def pulse(self, now):
        """Live friends' dots breathe."""
        glow = mix('#4d4500', ACC, 0.5 + 0.5 * math.sin(now * 3.2))
        for w in self.friend_w.values():
            if w['live']:
                w['dot'].itemconfig(w['oval'], fill=glow)

    def join_friend(self, fid):
        p = self.presence.get(fid)
        if not (p and p.get('code')):
            return self.say("They aren't sharing right now.")
        self.code_e.delete(0, 'end')
        self.code_e.insert(0, p['code'])
        self.start_join()

    def friends_loop(self):
        """While on the start screen: who of my friends is sharing a set? (One small request every 8 s.)"""
        while self.role is None:
            ids = list(self.cfg.get('friends', {}))
            if ids:
                try:
                    url = NTFY + ','.join('amp-' + i for i in ids) + '/json?poll=1&since=100s'
                    with urllib.request.urlopen(url, timeout=10, context=SSL_CTX) as r:
                        self.presence = parse_presence(r.read().decode('utf-8', 'replace'))
                    self.ui(self.show_friends)
                except Exception:
                    pass  # offline: keep what we had
            time.sleep(8)

    def announce(self, live=True):
        body = json.dumps({'code': self.code if live else None, 'name': self.me,
                           'set': os.path.splitext(os.path.basename(self.als or ''))[0]})
        req = urllib.request.Request(NTFY + 'amp-' + self.my_id(), data=body.encode())
        urllib.request.urlopen(req, timeout=4, context=SSL_CTX).close()

    def announce_loop(self):
        if os.environ.get('AMP_LOCAL'):
            return
        while self.tunnel and self.tunnel.poll() is None:
            try:
                self.announce()
            except Exception:
                pass
            time.sleep(30)  # friends' lists count anything from the last 100 s as live

    # ---------- host ----------
    def start_host(self):
        hwnd, title = ableton_window()
        doc = None
        if not WIN and layout and hasattr(layout, 'live_window'):
            try:
                doc, title = layout.live_window()  # the Mac tells us the open set's file outright
            except Exception:
                pass
        name = set_name(title) if title else None
        if WIN and not title:
            return self.say('Open Ableton with the set you want to share, then press the button again.')
        if name and name.lower().startswith('untitled'):
            return self.say('Save your set first (File > Save Live Set As...), then press the button again.')
        doc = doc if doc and doc.endswith('.als') and os.path.isfile(doc) else None
        als = doc or find_open_set(name) or filedialog.askopenfilename(
            title='Which set are you sharing?', filetypes=[('Ableton set', '*.als')])
        if not als:
            return
        self.als, self.projdir = os.path.abspath(als), os.path.dirname(os.path.abspath(als))
        self.role, self.ready = 'host', True
        self.lock_start()
        self.resend_btn.pack(side='right')
        self.log('Sharing ' + self.als)
        self.when_saved(lambda: self._bg(self.host_thread))

    def changed_since_save(self):
        """The set has edits that aren't in the .als on disk (so a friend downloading it now would miss them)."""
        hwnd, title = ableton_window()
        if title and '*' in title.split(' - Ableton Live')[0]:
            return True
        try:
            if self.dirty_mt is not None and os.path.getmtime(self.als) != self.dirty_mt:
                self.dirty_mt = None  # saved since
        except (OSError, TypeError):
            self.dirty_mt = None
        return self.dirty_mt is not None

    def mark_dirty(self):
        if self.als and os.path.isfile(self.als):  # unsaved while the file still has this time
            self.dirty_mt = os.path.getmtime(self.als)

    def when_saved(self, then):
        if self.changed_since_save():
            self.say_lbl.config(text='PRESS %s IN ABLETON TO SAVE YOUR SET. WAITING...' % ('CTRL+S' if WIN else 'CMD+S'))
            return self.root.after(1000, self.when_saved, then)
        then()

    def host_thread(self):
        threading.Thread(target=lambda: asyncio.run(relay.main('127.0.0.1', RELAY_PORT)), daemon=True).start()
        if os.environ.get('AMP_LOCAL'):  # tests: skip the internet tunnel
            code = 'ws://127.0.0.1:%d/s' % RELAY_PORT
        else:
            try:
                if not os.path.isfile(os.path.join(APPDIR, 'bin', 'cloudflared.exe' if WIN else 'cloudflared')):
                    self.say('One-time setup: downloading the connection helper (about 50 MB)...')
                else:
                    self.say('Opening a connection...')
                code = self.open_tunnel()
            except Exception as e:
                return self.say('Could not open a connection to the internet: %s. Try again in a minute.' % e)
        self.code = code
        self.ui(self.code_lbl.config, text=code)
        self.ui(self.code_row.pack, fill='x', pady=(6, 0), after=self.say_lbl)
        self.say('Send this code to your friend, or they click JOIN next to your name in their friends list.')
        self._bg(self.announce_loop)
        self.ws_loop('ws://127.0.0.1:%d/s' % RELAY_PORT)

    def open_tunnel(self):
        p = subprocess.Popen([cloudflared(), 'tunnel', '--no-autoupdate', '--url', 'http://127.0.0.1:%d' % RELAY_PORT],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             creationflags=0x08000000 if WIN else 0)  # no console window
        self.tunnel = p
        code = None
        for line in p.stderr:
            m = re.search(r'https://([a-z0-9]+(?:-[a-z0-9]+)+)\.trycloudflare\.com', line)
            if m:
                code = m.group(1)
            if code and 'Registered tunnel connection' in line:  # only hand out the code once it actually works
                self._bg(lambda: [None for _ in p.stderr])  # keep draining so it never blocks
                return code
        raise RuntimeError('the free tunnel service did not answer')

    def resend(self):
        self.when_saved(lambda: self._bg(self.send_project))

    # ---------- join ----------
    def start_join(self):
        code = self.code_e.get().strip()
        if not code:
            return self.say('Paste the code your friend sent you first.')
        if code.startswith(('ws://', 'wss://')):
            url = code
        else:
            m = re.search(r'([a-z0-9]+(?:-[a-z0-9]+)+)', code.lower().replace(' ', '-'))
            if not m:
                return self.say("That doesn't look like a code. It's a few words joined by dashes.")
            url = 'wss://%s.trycloudflare.com/s' % m.group(1)
        self.role = 'join'
        self.code = code
        self.lock_start()
        self.say('Connecting...')
        self._bg(self.ws_loop, url)

    # ---------- relay ----------
    def send(self, msg, block=True, data=None):
        if data is None:
            payload = json.dumps(msg)
        else:  # file chunk: raw bytes after a small json header (base64 would add a third)
            head = json.dumps(msg).encode()
            payload = len(head).to_bytes(4, 'big') + head + data
        if not self.wslock.acquire(blocking=block):
            return False
        try:
            if self.ws:
                self.ws.send(payload)
                return True
        except Exception:
            pass
        finally:
            self.wslock.release()
        return False

    def hello(self, kind):
        self.send({'t': kind, 'role': self.role, 'name': self.me, 'have': self.got_project or self.role == 'host',
                   'files': sorted(self.done_files), 'v': APP_VERSION})
        if self.missing['You']:
            self.send({'t': 'missing', 'list': self.missing['You']})

    def ws_loop(self, url):
        fails = 0
        while True:
            try:
                with open_ws(url, max_size=None, open_timeout=30, ping_timeout=None) as ws:
                    self.ws, fails = ws, 0
                    if self.role == 'join' and not self.got_project:
                        self.say('Connected. Waiting for the host...')
                    self.hello('hello')
                    for raw in ws:
                        try:
                            if isinstance(raw, bytes):
                                n = int.from_bytes(raw[:4], 'big')
                                m = json.loads(raw[4:4 + n])
                                m['data'] = raw[4 + n:]
                            else:
                                m = json.loads(raw)
                            self.on_remote(m)
                        except Exception as e:
                            self.log('Skipped a message: %s' % e)
            except Exception as e:
                fails += 1
                if fails in (1, 5) and self.role == 'join':
                    self.say("Can't reach the host yet (%s). Check the code; still trying..." % type(e).__name__)
            self.ws = None
            time.sleep(2)

    def cursor(self, name):
        if name not in self.cursors:
            self.cursors[name] = {'x': .5, 'y': .5, 'sel': '', 'down': False, 'rdown': False, 'ripple': 0,
                                  'rripple': 0, 'win': None, 'seen': 0, 'press': None, 'drag': False,
                                  'moved_t': time.time(), 'value': '', 'value_t': 0, 'shown': False,
                                  'sx': None, 'sy': None, 'edge': None}
        return self.cursors[name]

    def on_remote(self, m):
        t = m['t']
        now = time.time()
        if 'name' in m:
            self.peer, self.peer_t = m['name'], now
        if t in ('hello', 'hi'):
            self.log('%s is here (v%s).' % (m['name'], m.get('v', '?')))
            if m.get('v') != APP_VERSION:
                self.say('%s has v%s, you have v%d. Both need the newest: close and reopen '
                         'the app (it updates itself).' % (m['name'], m.get('v', '?'), APP_VERSION))
            if t == 'hello':
                self.hello('hi')
            if self.role == 'host':
                self.say('%s joined. Send the code to anyone else who wants in.' % m['name'])
                if m['role'] == 'join' and not m['have']:
                    self.peer_files = set(m.get('files', []))
                    self.ui(self.when_saved, lambda: self._bg(self.send_project))  # with every edit in the file
        elif t == 'cur':
            c = self.cursor(m['name'])
            if m.get('hide'):
                c['seen'] = 0
                return
            if 'tx' not in c:
                c['x'], c['y'] = m['x'], m['y']
            elif abs(m['x'] - c['tx']) + abs(m['y'] - c['ty']) > 0.001:
                c['moved_t'] = now
            c['tx'], c['ty'], c['seen'], c['m'] = m['x'], m['y'], now, m
            down = m.get('down', False)
            if down and not c['down']:
                c['ripple'], c['press'] = now, (m['x'], m['y'])
            if down and c['press'] and abs(m['x'] - c['press'][0]) + abs(m['y'] - c['press'][1]) > 0.006:
                c['drag'] = True
            if not down:
                c['drag'], c['press'] = False, None
            c['down'] = down
            if m.get('rdown') and not c['rdown']:
                c['rripple'] = now
            c['rdown'] = m.get('rdown', False)
        elif t in ('begin', 'proj') and self.role != 'join':
            return
        elif t == 'begin':
            self.projdir = os.path.join(APPDIR, 'Sessions', safe_rel(m['name']))
            self.recv_total, self.recv_done, self.recv_t0 = m['total'], 0, now
            self.say('Downloading the project from %s (%d MB)...' % (m['from'], m['total'] // 1_000_000))
            self.ui(self.prog.pack, fill='x', pady=6, after=self.say_lbl)
        elif t == 'offer':
            self.projdir = os.path.join(APPDIR, 'Sessions', safe_rel(m['name']))
            have = [r for r, h in m['files'].items()
                    if file_hash(os.path.join(self.projdir, safe_rel(r))) == h]
            for r in have:  # already on disk from an earlier session: no need to download it again
                self.done_files.add(r)
                self.shared.add(r)
                self.rels[os.path.normpath(os.path.join(self.projdir, safe_rel(r)))] = r
            self.send({'t': 'have', 'files': have})
        elif t == 'have' and self.role == 'host':
            self.peer_files |= set(m['files'])
            self.shared |= set(m['files'])  # live sync mustn't send these again either
            self.have_evt.set()
        elif t == 'file':
            self.receive_chunk(m, now)
        elif t == 'got' and self.role == 'host':
            self.peer_files.add(m['rel'])
        elif t == 'proj':
            self.pending_proj = m
            self.check_proj()
        elif t == 'live':
            self.drop_play(m)
            self.return_names(m['set'])
            c = self.cursor(m['name'])
            sel = m['set'].pop('v.sel', None)
            if sel:
                c['sel'] = sel
            self.record_theirs(m)
            if m.get('full'):
                self.ui(self.add_feed, m['name'], None, 'Sent their whole set state (%d settings)' % len(m['set']))
            else:
                self.show_changes(m['name'], m)
                infos = [v for k, v in m.get('info', {}).items() if k != 'v.sel']
                if infos:  # little value bubble next to their cursor
                    c['value'], c['value_t'] = infos[-1].split(' › ')[-1], now
            if self.ready and (m['ops'] or m['set']):
                self.mark_dirty()
                self.to_local({'ops': m['ops'], 'set': walk(m['set'], self.path_in)})
        elif t == 'need_full' and self.role == 'host':
            self.to_local({'full': 'push'})
        elif t == 'err':
            with open(os.path.join(APPDIR, 'friend_errors.log'), 'a', encoding='utf-8') as fh:
                fh.write('%s from %s (v%s, %s)\n%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), m['name'],
                                                         m.get('v'), m.get('os'), m['tb']))
        elif t == 'mapped':
            self.ui(self.add_feed, m['name'], None, '%s. You get it when they save.' % m['text'])
        elif t == 'saved':
            self.ui(self.show_save, m)
        elif t == 'note':
            self.say(m['text'])
        elif t == 'lay':
            self.dump('friend_layout.json', dict(m['L'], os=m.get('os'), got=now))
        elif t == 'vals?':
            mine = getattr(self, 'mine_vals', {})
            self.send({'t': 'vals', 'v': {g: mine.get(g, {}) for g in m['g']}})
        elif t == 'vals':
            self.ui(self.explain, m['v'])
        elif t == 'digest':
            self.theirs, self.theirs_t = (m['d'], m['names']), now
            self.compare()
        elif t == 'missing':
            self.missing['Friend'] = m['list']
            if m['list']:
                self.to_local({'candidates': m['list']})
            self.ui(self.show_warn)

    def receive_chunk(self, m, now):
        rel = m['rel']
        if not self.projdir:
            return  # a sample sent before we have the project: the project download brings it
        path = self.alias.get(rel) or os.path.join(self.projdir, safe_rel(rel))
        data = m['data'] if isinstance(m['data'], bytes) else base64.b64decode(m['data'])
        self.recv_done += len(data)
        if m['i'] == 0:
            self.chunks[rel] = set()
        got = self.chunks.setdefault(rel, set())
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                with open(path, 'r+b' if os.path.exists(path) and m['i'] else 'wb') as fh:
                    fh.seek(m['i'] * CHUNK)  # at its own offset, so a gap from a dropped connection can't shift data
                    fh.write(data)
            except PermissionError:  # Ableton has the old file open: save the new one next to it
                if m['i']:
                    return self.log('Could not update %s (Ableton is using it).' % rel)
                base, ext = os.path.splitext(path)
                path = self.alias[rel] = '%s %s%s' % (base, time.strftime('%Y%m%d-%H%M%S'), ext)
                with open(path, 'wb') as fh:
                    fh.write(data)
        except OSError as e:  # one file this computer can't write must not keep the whole project from opening
            if rel not in self.done_files:
                self.log('Skipped %s (%s).' % (rel, e.strerror or e))
                self.done_files.add(rel)
                self.check_proj()
            return
        got.add(m['i'])
        if self.recv_total and now - self.recv_shown > 0.5:
            self.recv_shown = now
            mb, total = self.recv_done / 1e6, max(self.recv_total, self.recv_done) / 1e6
            rate = mb / max(now - self.recv_t0, 0.1)
            left = (total - mb) / rate if rate else 0
            self.ui(self.prog.config, value=100 * self.recv_done / self.recv_total)
            self.ui(self.say_lbl.config, text='Downloading the project: %d / %d MB   %.1f MB/s   about %s left'
                    % (mb, total, rate, '%d min' % (left // 60 + 1) if left > 60 else '%d s' % left))
        if len(got) == m['n']:
            self.done_files.add(rel)
            self.shared.add(rel)
            self.rels[os.path.normpath(path)] = rel
            self.send({'t': 'got', 'rel': rel})
            self.check_proj()

    def check_proj(self):
        p = self.pending_proj
        if p and not self.got_project and all(r in self.done_files for r in p.get('files', [])):
            self.pending_proj = None
            self.open_project(p)

    def show_changes(self, who, m):
        for op in m.get('ops', []):
            inside = ' (in a rack)' if '.c' in op.get('t', '') else ''
            text = {'track+': 'Added a track', 'track-': 'Deleted track %d' % (op.get('i', 0) + 1),
                    'dev+': 'Added %s%s' % (op.get('name'), (' to ' + op['track']) if op.get('track') else inside),
                    'dev-': 'Removed a device' + inside, 'chain+': 'Added a rack chain',
                    'chain-': 'Removed a rack chain'}.get(op['op'], op['op'])
            self.ui(self.add_feed, who, None, text)
        for k, text in m.get('info', {}).items():
            if k != 'v.sel':
                self.ui(self.add_feed, who, k, text)

    # ---------- project files ----------
    def rel_for(self, path):
        path = os.path.normpath(path)
        if path in self.rels:
            return self.rels[path]
        try:
            rel = os.path.relpath(path, self.projdir)
        except ValueError:  # other drive
            rel = '..'
        if rel.startswith('..'):
            rel = os.path.join('Samples', 'Imported', os.path.basename(path))
            n = 1
            while rel.replace(os.sep, '/') in self.rels.values():
                n += 1
                rel = os.path.join('Samples', 'Imported', '%d-%s' % (n, os.path.basename(path)))
        self.rels[path] = rel.replace(os.sep, '/')
        return self.rels[path]

    def send_file(self, path, rel, progress=None):
        size = os.path.getsize(path)
        n = max(1, -(-size // CHUNK))
        with open(path, 'rb') as fh:
            for i in range(n):
                self.send({'t': 'file', 'rel': rel, 'i': i, 'n': n}, data=fh.read(CHUNK))
                if progress:
                    progress(min(CHUNK, size - i * CHUNK))
        self.shared.add(rel)

    def send_project(self):
        if not self.sending.acquire(blocking=False):
            self.again = True  # friend came back mid-transfer: fill in what they missed when this pass ends
            return
        try:
            while True:
                self.again = False
                self._send_project()
                if not self.again:
                    break
        except Exception as e:
            self.say('Sending the project failed: %s' % e)
        finally:
            self.sending.release()

    def _send_project(self):
        # Only what the set actually uses (wherever it lives on disk), so no "Collect All and Save" needed.
        xml = gzip.open(self.als).read().decode('utf-8', 'replace')
        files, remap = {}, {}
        for raw in set(re.findall(r'<Path Value="([^"]*)"', xml)):
            p = html.unescape(raw)
            if p and os.path.isfile(p):
                files[os.path.normpath(p)] = remap[raw] = self.rel_for(p)
        files[self.als] = os.path.basename(self.als)
        if os.path.isdir(os.path.join(self.projdir, 'Ableton Project Info')):  # a real Live project folder:
            for d, dirs, names in os.walk(self.projdir):  # all of it, so the friend has the same project
                dirs[:] = [x for x in dirs if x not in ('Backup', '_saves') and not x.startswith('.')]
                for n in names:
                    p = os.path.normpath(os.path.join(d, n))
                    if not (n.startswith('.') or n in ('Icon\r', 'desktop.ini', 'Thumbs.db')) and p not in files:
                        files[p] = self.rel_for(p)
        self.have_evt.clear()  # ask what they already have from an earlier session, so only what's new is sent
        self.send({'t': 'offer', 'name': os.path.basename(self.projdir),
                   'files': {r: file_hash(p) for p, r in files.items() if p != self.als}})
        self.have_evt.wait(15)  # an older friend app never answers: then send everything
        todo = {p: r for p, r in files.items() if r not in self.peer_files}
        total = sum(os.path.getsize(f) for f in todo)
        self.send({'t': 'begin', 'name': os.path.basename(self.projdir), 'total': total, 'from': self.me})
        self.say('Sending the project (%d files, %d MB)...' % (len(todo), total // 1_000_000))
        self.ui(self.prog.pack, fill='x', pady=6, after=self.say_lbl)
        done = [0]

        def progress(n):
            done[0] += n
            self.ui(self.prog.config, value=100 * done[0] / max(total, 1))
        for path, rel in sorted(todo.items(), key=lambda kv: kv[0] == self.als):  # the set itself goes last
            if rel not in self.peer_files:
                self.send_file(path, rel, progress)
        self.send({'t': 'proj', 'als': os.path.basename(self.als), 'map': remap, 'files': sorted(files.values())})
        self.say('Project sent. Your friend opens it as soon as the last file lands.')
        self.ui(self.prog.pack_forget)

    # ---------- sync on save: automation, LFO/macro mappings, anything Live can't sync live ----------
    def watch_save(self):
        if not (self.als and self.ws and self.ready and os.path.isfile(self.als)):
            return
        mt = os.path.getmtime(self.als)
        if self.als_mtime is None:
            self.als_mtime = mt
        elif mt != self.als_mtime:
            self.als_mtime = mt
            self._bg(self.send_save)

    def send_save(self):
        xml = gzip.open(self.als).read().decode('utf-8', 'replace')
        remap = {}
        for raw in set(re.findall(r'<Path Value="([^"]*)"', xml)):
            p = html.unescape(raw)
            if p and os.path.isfile(p):
                remap[raw] = rel = self.rel_for(p)
                if rel not in self.shared and rel not in self.peer_files:
                    self.send_file(p, rel)  # a sample they don't have yet
        rel = '_saves/' + os.path.basename(self.als)
        self.send_file(self.als, rel)
        self.send({'t': 'saved', 'name': self.me, 'als': rel, 'map': remap})
        self.log('Sent your save to %s (automation, mappings and all).' % (self.peer or 'your friend'))

    def show_save(self, m):
        self.pending_save = m
        self.load_lbl.config(text="%s saved. Load it to get their automation, LFO mappings and the rest. "
                                  "It reloads the set." % m['name'])
        self.load_row.pack(fill='x', pady=(8, 0), after=self.say_lbl)

    def load_save(self):
        m, self.pending_save = self.pending_save, None
        self.load_row.pack_forget()
        if not (m and self.als):
            return
        xml = gzip.open(os.path.join(self.projdir, safe_rel(m['als']))).read().decode('utf-8')
        for raw, rel in m['map'].items():  # their sample paths -> ours (our originals, or our copies)
            local = self.path_in('@proj/' + rel).replace('\\', '/')
            xml = xml.replace('<Path Value="%s"' % raw, '<Path Value="%s"' % html.escape(local))
        backup = os.path.join(os.path.dirname(self.als), 'Backup')
        os.makedirs(backup, exist_ok=True)
        stem = os.path.splitext(os.path.basename(self.als))[0]
        shutil.copy2(self.als, os.path.join(backup, '%s [before %s %s].als' % (
            stem, safe_rel(m['name']).replace(os.sep, '_'), time.strftime('%Y-%m-%d %H%M%S'))))
        with gzip.open(self.als, 'wb') as fh:
            fh.write(xml.encode('utf-8'))
        self.als_mtime = os.path.getmtime(self.als)  # our write, not a save of yours
        self.ready, self.wait_reload = False, time.time()
        self.say("Loading %s's save. If Ableton asks about your current set, choose Don't Save "
                 "(your version is in the project's Backup folder)." % m['name'])
        open_file(self.als)

    # ---------- bounce tracks whose plugins the friend doesn't have ----------
    def show_bounce(self, cands):
        for w in self.bounce_box.winfo_children():
            w.destroy()
        self.bounce_vars = []
        if not cands:
            return self.bounce_box.pack_forget()
        tk.Label(self.bounce_box, text='BOUNCE FOR %s' % (self.peer or 'YOUR FRIEND').upper(), font=(MONO, 8, 'bold'),
                 fg=DIM, bg=BG).pack(anchor='w')
        for i, name, plugins in cands:
            v = tk.BooleanVar(value=True)
            self.bounce_vars.append((i, v))
            tk.Checkbutton(self.bounce_box, text='%s  (%s)' % (name, ', '.join(plugins)), variable=v,
                           font=(MONO, 9), fg=FG, bg=BG, activebackground=BG, activeforeground=FG,
                           selectcolor=BG, highlightthickness=0, bd=0).pack(anchor='w')
        row = tk.Frame(self.bounce_box, bg=BG)
        row.pack(fill='x', pady=(4, 0))
        self.bounce_loop = tk.BooleanVar(value=False)
        tk.Checkbutton(row, text='Loop region only', variable=self.bounce_loop, font=(MONO, 9), fg=DIM, bg=BG,
                       activebackground=BG, selectcolor=BG, highlightthickness=0, bd=0).pack(side='left')
        self.btn(row, 'BOUNCE', self.do_bounce).pack(side='right')
        self.bounce_box.pack(fill='x', pady=(8, 0), after=self.warn_lbl if self.warn_lbl.winfo_manager()
                             else self.say_lbl)

    def do_bounce(self):
        tracks = [i for i, v in self.bounce_vars if v.get()]
        if tracks:
            self.to_local({'bounce': {'tracks': tracks, 'range': 'loop' if self.bounce_loop.get() else 'song'}})

    def bounce_state(self, m):
        st = m['bounce']
        if st == 'recording':
            self.say('Bouncing %d track(s): Ableton plays for about %d s. Leave play/stop alone until it stops.'
                     % (m['n'], m['secs'] + 1))
            self.send({'t': 'note', 'text': '%s is bouncing %d track(s) for you (about %d s).'
                       % (self.me, m['n'], m['secs'] + 1)})
            self.bounce_box.pack_forget()
        elif st == 'done':
            self.say("Bounce done. Your friend hears the audio as soon as it arrives; you keep hearing the plugin.")
            self.send({'t': 'note', 'text': "%s's bounce is on its way." % self.me})
        else:
            self.say('Bounce ' + st)

    def open_project(self, m):
        als = os.path.join(self.projdir, safe_rel(m['als']))
        if not als.endswith('.als'):
            raise ValueError('not an .als')
        xml = gzip.open(als).read().decode('utf-8')
        for raw, rel in m['map'].items():  # point sample paths at our downloaded copies
            local = (self.alias.get(rel) or os.path.join(self.projdir, safe_rel(rel))).replace('\\', '/')
            xml = xml.replace('<Path Value="%s"' % raw, '<Path Value="%s"' % html.escape(local))
        with gzip.open(als, 'wb') as fh:
            fh.write(xml.encode('utf-8'))
        self.als = als  # our copy of the set: watched for saves from here on
        self.got_project, self.ready, self.wait_reload = True, False, time.time()
        self.ui(self.prog.pack_forget)
        self.say('Opening the project in Ableton. If it asks about saving your old set, pick whatever you like.')
        open_file(als)

    def path_out(self, s):
        """Local absolute sample path -> '@proj/rel', shipping the file to the friend if they lack it."""
        if not (os.path.isabs(s) and os.path.isfile(s)):
            return s
        rel = self.rel_for(s)
        if rel not in self.shared:
            self.log('Sending sample ' + rel)
            self.send_file(s, rel)
        return '@proj/' + rel

    def path_key(self, s):
        return '@proj/' + self.rel_for(s) if os.path.isabs(s) and os.path.isfile(s) else s

    def path_in(self, s):
        if not s.startswith('@proj/'):
            return s
        rel = s[6:]
        for local, r in self.rels.items():  # a sample I sent them: use my original, wherever it lives
            if r == rel and os.path.isfile(local):
                return local
        return os.path.join(self.projdir, safe_rel(rel))

    # ---------- Ableton side ----------
    def local_server(self):
        srv = socket.socket()
        for tries in range(10):  # right after an update the old copy may still be closing
            try:
                srv.bind(('127.0.0.1', PORT))
                break
            except OSError:
                time.sleep(0.5)
        else:
            self.say('Ableton Multiplayer is already open. Closing this second copy...')
            if getattr(sys, 'frozen', False):
                self.ui(self.root.after, 3000, self.quit)
            return
        srv.listen(1)
        while True:
            conn, _ = srv.accept()
            self.conns.append(conn)
            self.local, self.local_t, self.script_ver = conn, time.time(), None
            self.my_undo, self.last_author = [], None  # a (re)loaded set starts with an empty undo list in Ableton
            if self.wait_reload:
                self.ready, self.wait_reload = True, None
                self.say("You're in! Everything you both change now syncs.")
                self.send({'t': 'need_full'})  # pick up the host's unsaved tweaks
            self._bg(self.local_reader, conn)

    def local_reader(self, conn):
        try:
            for line in conn.makefile('rb'):
                try:
                    self.from_ableton(json.loads(line))
                except Exception as e:  # one odd message must not cut Ableton off
                    self.log('Skipped a message from Ableton: %r' % e)
        except Exception as e:
            self.log('Lost Ableton: %s' % e)
        if conn in self.conns:
            self.conns.remove(conn)
        if self.local is conn:  # another Ableton connection may still be open (script reconnects): use it
            self.local = self.conns[-1] if self.conns else None

    def from_ableton(self, m):
        if isinstance(m.get('set'), dict) and m.get('tag') != 'digest':
            self.return_names(m['set'])
        if 'hello' in m:
            self.script_ver = m['hello']
            self.dump('live_caps.json', m.get('caps'))
            if self.missing['Friend']:
                self.to_local({'candidates': self.missing['Friend']})
            return
        if 'missing' in m:
            self.missing['You'] = m['missing']
            self.send({'t': 'missing', 'list': m['missing']})
            return self.ui(self.show_warn)
        if 'candidates' in m:
            return self.ui(self.show_bounce, m['candidates'])
        if 'mapped' in m:  # mappings/automation travel with a save, so say so on both sides
            self.mark_dirty()
            self.ui(self.add_feed, 'You', None, '%s. Save (%s) to send it.' % (m['mapped'], 'Ctrl+S' if WIN else 'Cmd+S'))
            return self.send({'t': 'mapped', 'name': self.me, 'text': m['mapped']})
        if 'bounce' in m:
            return self.ui(self.bounce_state, m)
        if 'failed' in m:
            text = m['failed']
            if 'not installed here' in text:
                self.log('%s added %s. You don\'t have it, so a placeholder holds its spot. They can BOUNCE it for you.'
                         % (self.peer or 'Your friend', text.split(':')[0]))
            else:
                self.log("Couldn't copy a change from your friend: " + text)
            line = '%s v%d %s Ableton refused: %s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), APP_VERSION,
                                                       platform.system(), text, json.dumps(m.get('op')))
            try:
                with open(os.path.join(APPDIR, 'errors.log'), 'a', encoding='utf-8') as fh:
                    fh.write(line + '\n')
            except OSError:
                pass
            return self.send({'t': 'err', 'name': self.me, 'v': APP_VERSION, 'os': platform.system(), 'tb': line},
                             block=False)
        if m.get('tag') == 'digest':
            return self.make_digest(m['set'])
        if not (self.ws and self.ready and self.projdir):
            return
        if m.get('tag') == 'push':
            self.vals.update(walk(m['set'], self.path_key))
            self.send({'t': 'live', 'name': self.me, 'full': True, 'ops': [], 'set': walk(m['set'], self.path_out),
                       'info': m.get('info', {}), 'ranges': m.get('ranges', {})})
            return self.log('Sent your whole set state to everyone.')
        self.drop_play(m)
        if not (m.get('ops') or m['set']):
            return
        if m.get('ops') or any(k not in TRANSPORT and not k.startswith('v.') for k in m['set']):
            self.mark_dirty()
        self.show_changes('You', m)
        wire = walk(m['set'], self.path_out)
        self.record_mine(m, wire)
        self.send({'t': 'live', 'name': self.me, 'ops': m.get('ops', []), 'set': wire, 'info': m.get('info', {})})

    def to_local(self, msg):
        with self.llock:
            try:
                self.local.sendall((json.dumps(msg) + '\n').encode())
            except Exception:
                pass

    # ---------- are we in sync? ----------
    def check_sync(self):
        if self.ready and self.local and self.ws:
            self.to_local({'full': 'digest', 'skip': self.missing['You'] + self.missing['Friend']})
        try:
            self.watch_save()
        except OSError:
            pass
        self.root.after(4000, self.check_sync)

    def comparable(self, k, v):
        """A value as both sides can agree on it: our sample names, rounded numbers, and no audio clip
        lengths (a clip the other side creates gets the sample's own length; that can't be set)."""
        v = walk(v, self.path_key)
        if re.match(r'^r\d+\.name$', k) and isinstance(v, str):
            v = re.sub(r'^([A-L]-)+', '', v)
        if re.match(r'^t\d+\.name$', k) and isinstance(v, str):
            v = re.sub(r'^\d+[- ]', '', v)  # Live renumbers '5-Bass' by position
        if k.endswith('.arr') and isinstance(v, list):
            v = [[c[0], None if c[2] else c[1]] + c[2:] for c in v]
        elif re.search(r'\.c\d+$', k) and isinstance(v, list) and v[1]:
            v = [None] + v[1:]

        def r(x):
            if isinstance(x, float):
                return round(x, 4)
            if isinstance(x, dict):
                return {a: r(b) for a, b in x.items()}
            return [r(y) for y in x] if isinstance(x, list) else x
        return r(v)

    def make_digest(self, vals):
        for k, v in vals.items():  # so undo knows what each setting was before my next edit
            if k not in self.vals:
                self.vals[k] = walk(v, self.path_key)
        groups = {}
        for k, v in vals.items():
            if not k.startswith('v.') and k not in TRANSPORT and not k.endswith('.solo'):
                if re.search(r'\.p\d+$', k) and isinstance(v, list):  # knobs by name: Live versions order them differently
                    k = re.sub(r'p\d+$', 'p:' + str(v[0]), k)
                groups.setdefault(k.split('.')[0], []).append([k, self.comparable(k, v)])
        self.mine_vals = {g: dict(items) for g, items in groups.items()}
        dig = {g: hashlib.md5(json.dumps(sorted(items)).encode()).hexdigest()[:12] for g, items in groups.items()}
        names = {g: vals.get(g + '.name', {'s': 'Tempo/transport', 'm': 'Main'}.get(g, g)) for g in groups}
        self.mine = (dig, names)
        self.send({'t': 'digest', 'd': dig, 'names': names})
        self.compare()

    def compare(self):
        if not (self.mine and self.theirs):
            return
        a, b = self.mine[0], self.theirs[0]
        diff = set(g for g in set(a) | set(b) if a.get(g) != b.get(g))
        sure = diff & self.prev_diff  # ignore mismatches that only exist mid-edit
        sure = set(g for g in sure if (a.get(g), b.get(g)) not in self.benign)
        self.prev_diff = diff
        names = dict(self.theirs[1], **self.mine[1])
        tracks = lambda d: len([g for g in d if g[0] == 't'])
        if not sure:
            text = '✓ In sync'
        elif tracks(a) != tracks(b):
            text = '✕ Different tracks. Host: re-send the project.'
        else:
            text = '✕ Out of sync: ' + ', '.join(sorted(str(names.get(g, g)) for g in sure)[:4])
            if time.time() - getattr(self, 'asked_t', 0) > 20:  # what exactly? (at most every 20 s)
                self.asked_t = time.time()
                self.send({'t': 'vals?', 'g': sorted(sure)[:4]})
        self.ui(self.show_sync, text, bool(sure))

    def explain(self, theirs):
        mine = getattr(self, 'mine_vals', {})
        self.dump('sync_diff.json', {g: {k: [mine.get(g, {}).get(k), tv.get(k)] for k in set(mine.get(g, {})) | set(tv)
                                         if mine.get(g, {}).get(k) != tv.get(k)} for g, tv in theirs.items()})
        names = self.mine[1] if self.mine else {}
        for g, tv in list(theirs.items()):
            mv = mine.get(g, {})
            keys = sorted(k for k in set(mv) | set(tv) if mv.get(k) != tv.get(k))
            if keys and all(mv.get(k) is None or tv.get(k) is None for k in keys) and self.mine and self.theirs:
                self.benign.add((self.mine[0].get(g), self.theirs[0].get(g)))  # only one side has those knobs
                continue
            for k in keys[:3]:
                short = lambda v: (json.dumps(v)[:40] + '…') if len(json.dumps(v)) > 40 else json.dumps(v)
                self.log('Differs on %s: %s  you %s  friend %s' % (names.get(g, g), k, short(mv.get(k)),
                                                                    short(tv.get(k))))
            if len(keys) > 3:
                self.log('...and %d more on %s' % (len(keys) - 3, names.get(g, g)))

    def show_sync(self, text, bad):
        self.sync_lbl.config(text=text, fg=ACC if bad else FG)
        if bad:
            self.fix_btn.pack(side='left', padx=10)
        else:
            self.fix_btn.pack_forget()

    def fix_sync(self):
        if self.role == 'host':
            self.to_local({'full': 'push'})
        else:
            self.send({'t': 'need_full'})
        self.prev_diff = set()
        self.log("Copying the host's set state to everyone...")

    def show_warn(self):
        lines = []
        if self.missing['You']:
            lines.append("Missing on your computer (won't sync): " + ', '.join(self.missing['You']))
        if self.missing['Friend']:
            lines.append("Missing on your friend's computer: " + ', '.join(self.missing['Friend']))
        self.warn_lbl.config(text='\n'.join(lines))
        if lines:
            self.warn_lbl.pack(anchor='w', pady=(8, 0),
                               after=self.sync_row if self.sync_row.winfo_manager() else self.say_lbl)
        else:
            self.warn_lbl.pack_forget()

    # ---------- the frame loop: queued UI work, my cursor out, friend cursors in ----------
    def ableton_rect(self):
        """Ableton's window rect while Ableton (or one of its plugin windows) is in front, else None."""
        if Quartz:
            return self.mac_ableton_rect()
        if not WIN:  # ponytail: no way to see other apps' windows here, so use the whole screen
            return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        t, hwnd, pid = self.ab_cache
        if time.time() - t > 1:
            hwnd, _ = ableton_window()
            pid = window_pid(hwnd) if hwnd else None
            self.ab_cache = (time.time(), hwnd, pid)
        if not hwnd or window_pid(user32.GetForegroundWindow()) != pid:
            return None
        r = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def mac_ableton_rect(self):
        t, rect = self.ab_cache[0], self.ab_cache[1]
        if time.time() - t < 0.25:  # the window list is slowish to fetch; 4x a second is plenty
            return rect
        rect = None
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, Quartz.kCGNullWindowID)
        me = os.getpid()  # our own windows (cursors are always open now) never count as "in front"
        normal = [w for w in wins if w.get('kCGWindowLayer') == 0 and w.get('kCGWindowOwnerPID') != me]
        pid = None
        if normal and normal[0].get('kCGWindowOwnerName') == 'Live':  # Ableton is the app in front
            pid = normal[0].get('kCGWindowOwnerPID')
            b = max((w['kCGWindowBounds'] for w in normal if w.get('kCGWindowOwnerName') == 'Live'),
                    key=lambda b: b['Width'] * b['Height'])  # its main window, not a plugin window
            rect = (b['X'], b['Y'], b['X'] + b['Width'], b['Y'] + b['Height'])
        self.ab_cache = (time.time(), rect, pid)
        if pid:
            self.live_pid = pid
        return rect

    def layout_loop(self):
        """Keep self.lay fresh (~8x a second) while Ableton is in front and we're in a session."""
        while True:
            t0 = time.time()
            try:
                target = self.ab_cache[1] if WIN else self.ab_cache[2]
                lay = layout.read(target) if self.ws and self.ab_front and target else None
                if lay:
                    lay['t'] = time.time()
                    if time.time() - getattr(self, 'lay_sent', 0) > 3:  # for debugging alignment from one side
                        self.lay_sent = time.time()
                        self.send({'t': 'lay', 'L': lay, 'os': platform.system()}, block=False)
                        self.dump('my_layout.json', lay)
                        self.dump('cursor_trace.json', list(self.trace))
                self.lay = lay
            except Exception:
                self.lay = None
                time.sleep(1)
            time.sleep(max(0.12, 2 * (time.time() - t0)))

    def to_space(self, px, py, rect):
        """My pointer -> a place both sets share: track lane + position in it, else a pane + offset, else window %."""
        m = {'x': (px - rect[0]) / (rect[2] - rect[0]), 'y': (py - rect[1]) / (rect[3] - rect[1])}
        L = self.lay
        if not L:
            return m
        sc, tl, arr = L['scale'], L['tl'], L['arr']
        fresh = time.time() - L.get('t', 0) < 0.6
        if fresh and tl and arr and arr[0] <= px < arr[2] and tl[1] <= py < tl[3]:
            pinned = py >= L['pinned_top']
            hits = [ln for ln in L['lanes'] if ln['pinned'] == pinned and ln['top'] <= py < ln['top'] + ln['h']]
            if hits:
                ln = max(hits, key=lambda ln: len(ln['p']))  # innermost: a track, not the group around it
                m['lane'] = [ln['p'], ln['o'], ln['lo']]
                m['fy'] = (py - ln['top']) / max(layout.head_h(L['lanes'], ln), 1)  # fraction of its own row
                hd = L.get('heads')
                if px < tl[2]:
                    m['xf'] = (px - tl[0]) / (tl[2] - tl[0])
                elif hd and px < hd[2]:  # track name column (its width differs per computer)
                    m['xh'] = (px - hd[0]) / max(hd[2] - hd[0], 1)
                else:      # mixer strip on the right: measured from the right edge
                    m['xr'] = (arr[2] - px) / sc
        if fresh and tl and L.get('beat') and tl[0] <= px < tl[2] and arr and arr[1] <= py < arr[3]:
            x0, b0, ppb = L['beat']  # the beat under the cursor (lanes and the bar ruler): right at any zoom/scroll
            m['xb'] = b0 + (px - x0) / ppb
        for i, (name, r) in enumerate(L.get('devs', [])):
            if r[0] <= px < r[2] and r[1] <= py < r[3]:
                m.update(dev=[i, name], ddx=(px - r[0]) / sc, ddy=(py - r[1]) / sc)
                break
        for name, r in L['panes'].items():  # also sent with a lane: fallback if their side can't find it
            if name not in ('', 'Application') and r[0] <= px < r[2] and r[1] <= py < r[3]:
                m.update(pane=name, dx=(px - r[0]) / sc, dy=(py - r[1]) / sc)
                break
        return m

    def from_space(self, m, rect):
        """Friend's place -> my screen. Returns x, y, edge ('up'/'down' when their track is scrolled out of my view)."""
        L = self.lay
        if L:
            sc, tl, arr = L['scale'], L['tl'], L['arr']
            if 'lane' in m and tl and arr:
                ln = None
                for i, part in enumerate(reversed(m['lane'][0])):
                    name, lo = layout.norm(part), (m['lane'][2] if i == 0 else 0)
                    ln = next((l for l in L['lanes'] if layout.norm(l['p'][-1]) == name and l['lo'] == lo
                               and l['h'] > 4), None)
                    if ln:
                        if i:  # their track is folded away here: aim at its group's header row
                            m = dict(m, ly=10)
                            m.pop('fy', None)
                        break
                if ln:
                    hh = layout.head_h(L['lanes'], ln)
                    y = ln['top'] + (m['fy'] * hh if 'fy' in m else min(m.get('ly', 0) * sc, hh - 1))
                    hd = L.get('heads')
                    edge = None
                    if 'xb' in m and L.get('beat'):
                        x, edge = self.beat_x(m['xb'], L)
                    elif 'xf' in m:
                        x = tl[0] + m['xf'] * (tl[2] - tl[0])
                    elif 'xh' in m and hd:
                        x = hd[0] + m['xh'] * (hd[2] - hd[0])
                    else:
                        x = arr[2] - m.get('xr', 0) * sc
                    if not ln['pinned']:
                        top, bottom = tl[1] + 14, L['pinned_top'] - 14
                        if y < top:
                            y, edge = top, 'up'
                        elif y > bottom:
                            y, edge = bottom, 'down'
                    return x, y, edge
            devs = L.get('devs', [])
            if 'dev' in m and devs:
                i, name = m['dev']
                hit = (next((d for j, d in enumerate(devs) if j == i and d[0] == name), None) or
                       next((d for d in devs if d[0] == name), None) or (devs[i] if i < len(devs) else None))
                if hit:
                    r = hit[1]
                    return min(r[0] + m['ddx'] * sc, r[2] - 2), min(r[1] + m['ddy'] * sc, r[3] - 2), None
            r = L['panes'].get(m.get('pane'))
            if r and m.get('pane') == 'Arrangement' and 'xb' in m and L.get('beat') and tl:  # over the bar ruler
                x, edge = self.beat_x(m['xb'], L)
                return x, min(r[1] + m['dy'] * sc, r[3] - 2), edge
            if r:
                return min(r[0] + m['dx'] * sc, r[2] - 2), min(r[1] + m['dy'] * sc, r[3] - 2), None
        return rect[0] + m['x'] * (rect[2] - rect[0]), rect[1] + m['y'] * (rect[3] - rect[1]), None

    @staticmethod
    def beat_x(beat, L):
        """A beat -> x on my screen, held at the timeline's edge (with which side) when it's scrolled out of view."""
        x0, b0, ppb = L['beat']
        tl = L['tl']
        x = x0 + (beat - b0) * ppb
        if x < tl[0]:
            return tl[0] + 4, 'left'
        if x > tl[2] - 4:
            return tl[2] - 4, 'right'
        return x, None

    def show_cursor(self, c, on):
        # Never hide/show the window itself: re-showing it every frame made macOS pull our app to the front
        # (and Windows replay its fade-in). The window stays up, fully see-through; only its drawing hides.
        if c['shown'] != on:
            c['shown'] = on
            c['canvas'].itemconfigure('all', state='normal' if on else 'hidden')

    def mouse_buttons(self):
        if WIN:
            return bool(user32.GetAsyncKeyState(1) & 0x8000), bool(user32.GetAsyncKeyState(2) & 0x8000)
        if Quartz:
            st = Quartz.kCGEventSourceStateCombinedSessionState
            return (bool(Quartz.CGEventSourceButtonState(st, Quartz.kCGMouseButtonLeft)),
                    bool(Quartz.CGEventSourceButtonState(st, Quartz.kCGMouseButtonRight)))
        return False, False

    def tick(self):
        try:
            self.frame()
        except Exception as e:
            self.report(e)
        self.root.after(16, self.tick)

    def frame(self):
        while not self.q.empty():
            try:
                self.q.get()()
            except Exception as e:
                self.report(e)
        now = time.time()
        dt, self.frame_t = min(now - self.frame_t, 0.1), now
        if self.role is None:
            self.pulse(now)
        if self.local is None:
            ab = ('○ Ableton not connected. In Ableton: Settings › Link, Tempo & MIDI › Control Surface › '
                  'AbletonMultiplayer', DIM)
        elif self.script_ver != SCRIPT_VERSION and now - self.local_t > 3:
            ab = ('○ Restart Ableton to finish updating.', ACC)
        else:
            peer = self.peer if self.peer and now - self.peer_t < 15 else None
            ab = ('● Ableton connected' + ('  with ' + peer if peer else '') + '   v%d' % APP_VERSION, FG)
        if ab != self.ab_text:
            self.ab_text = ab
            self.ab_lbl.config(text=ab[0], fg=ab[1])
        if self.wait_reload and now - self.wait_reload > 90:
            self.ready, self.wait_reload = True, None  # Ableton never reconnected; assume the set is open
            self.say('Live sync is on.')

        rect = self.ableton_rect()
        self.ab_front = rect is not None
        if self.ws:
            px, py = self.root.winfo_pointerxy()
            msg = {'t': 'cur', 'name': self.me, 'hide': True}
            if rect and rect[0] <= px < rect[2] and rect[1] <= py < rect[3]:
                down, rdown = self.mouse_buttons()
                msg = {'t': 'cur', 'name': self.me, 'down': down, 'rdown': rdown}
                msg.update(self.to_space(px, py, rect))
            if ((msg != self.last_sent[0] or now - self.last_sent[1] > 2) and now - self.last_sent[1] > 0.03
                    and self.send(msg, block=False)):
                self.last_sent = (msg, now)

        ease = 1 - math.exp(-dt * 20)  # glide toward where the friend's mouse is; hides network jitter
        for name, c in list(self.cursors.items()):
            if c['win'] is None:
                self.make_cursor(c)
            if not rect or now - c['seen'] > 10 or 'm' not in c:
                self.show_cursor(c, False)
                continue
            tx, ty, c['edge'] = self.from_space(c['m'], rect)
            if c['m'] is not c.get('traced'):  # one line per received position
                c['traced'] = c['m']
                self.trace.append([round(now, 2), {k: v for k, v in c['m'].items() if k not in ('t', 'name')},
                                   round(tx), round(ty), c['edge']])
            if c['sx'] is None or not c['shown']:
                c['sx'], c['sy'] = tx, ty
            c['sx'] += (tx - c['sx']) * ease
            c['sy'] += (ty - c['sy']) * ease
            sx, sy = c['sx'], c['sy']
            self.show_cursor(c, True)  # before drawing: hidden canvas items have no size to measure
            self.draw_cursor(name, c, now, dt, sx, sy)
            c['win'].geometry('+%d+%d' % (sx - TIPX, sy - TIPY))

    # ---------- friend cursor: arrow, click ripple, drag trail + chevrons, lagging label, value bubble, idle ----------
    def make_cursor(self, c):
        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes('-topmost', True)
        cv = tk.Canvas(w, width=CW, height=CH, highlightthickness=0, bg=KEY)
        cv.pack()
        try:
            if WIN:
                w.attributes('-transparentcolor', KEY)
            else:
                w.attributes('-transparent', True)
                w.config(bg='systemTransparent')
                cv.config(bg='systemTransparent')
        except tk.TclError:
            pass
        color = COLORS[len([x for x in self.cursors.values() if x['win']]) % len(COLORS)]
        for i in range(14):
            cv.create_rectangle(0, 0, 0, 0, fill=color, outline='', tags=('trail', 'trail%d' % i))
        cv.create_oval(0, 0, 0, 0, outline=color, width=2, tags='ripple')
        cv.create_oval(0, 0, 0, 0, outline=color, width=1, tags='ripple2')
        cv.create_rectangle(0, 0, 0, 0, outline=color, width=1.5, tags='rripple')
        cv.create_line(0, 0, 0, 0, fill=color, tags='lead')
        cv.create_rectangle(0, 0, 0, 0, fill=color, outline='', tags='tagbg')
        cv.create_text(0, 0, anchor='nw', fill=BG, font=(MONO, 9, 'bold'), tags='tag')
        cv.create_rectangle(0, 0, 0, 0, fill=BG, outline=LINE, tags='subbg')
        cv.create_text(0, 0, anchor='nw', fill=FG, font=(MONO, 8), tags='sub')
        cv.create_rectangle(0, 0, 0, 0, fill=FG, outline='', tags='valbg')
        cv.create_text(0, 0, anchor='nw', fill=BG, font=(MONO, 9, 'bold'), tags='val')
        cv.create_polygon(0, 0, 0, 0, 0, 0, fill=color, outline=BG, tags='chev')
        cv.create_polygon(0, 0, 0, 0, 0, 0, fill=color, outline=BG, tags='chev2')
        cv.create_polygon([v + TIPX for v in ARROW], fill=FG, outline=BG, width=1.2, tags='arrow')
        cv.create_polygon(0, 0, 0, 0, 0, 0, fill=color, outline=BG, width=1.5, tags='edge')
        cv.itemconfigure('all', state='hidden')
        c.update(win=w, canvas=cv, color=color, lx=None, ly=None, trail=collections.deque(maxlen=14))
        if Quartz:
            self.mac_float(w)
        if WIN:  # clicks go straight through to Ableton
            w.update_idletasks()
            hwnd = user32.GetParent(w.winfo_id())
            # layered | click-through | never activated | no taskbar button
            user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | 0x80000 | 0x20 | 0x08000000 | 0x80)

    def mac_float(self, w):
        """Tk's topmost only holds while our app is active; once you click into Ableton the cursor slid behind it."""
        try:
            from AppKit import NSApplication
            tag = 'amp-cursor-%d' % id(w)
            w.title(tag)
            w.update_idletasks()
            for nw in NSApplication.sharedApplication().windows():
                if nw.title() == tag:
                    nw.setLevel_(25)                  # status-bar level: above normal and floating windows
                    nw.setHidesOnDeactivate_(False)
                    nw.setIgnoresMouseEvents_(True)   # clicks go to Ableton
                    nw.setCollectionBehavior_((1 << 0) | (1 << 4) | (1 << 8))  # all spaces, stationary, full screen
        except Exception as e:
            self.log('Cursor window setup: %r' % e)

    def draw_cursor(self, name, c, now, dt, sx, sy):
        cv = c['canvas']
        ox, oy = sx - TIPX, sy - TIPY  # canvas origin on screen
        idle = now - c['moved_t'] > 6 and not c['down']

        # trail while dragging or moving fast
        prev = c['trail'][-1] if c['trail'] else (sx, sy)
        fast = math.hypot(sx - prev[0], sy - prev[1]) > 6
        if c['drag'] or fast:
            c['trail'].append((sx, sy))
        elif c['trail']:
            c['trail'].popleft()
        pts = list(c['trail'])
        for i in range(14):
            item = 'trail%d' % i
            if i < len(pts):
                px, py = pts[i][0] - ox, pts[i][1] - oy
                s = 1 + 2.5 * (i + 1) / len(pts)
                cv.coords(item, px - s, py - s, px + s, py + s)
                cv.itemconfig(item, fill=c['color'] if c['drag'] else DIM)
            else:
                cv.coords(item, 0, 0, 0, 0)

        # left click: double ring; right click: square
        for tag, start, grow, dur in (('ripple', c['ripple'], 16, .45), ('ripple2', c['ripple'] + .08, 26, .5)):
            p = (now - start) / dur
            if 0 <= p < 1:
                r = 3 + grow * p
                cv.coords(tag, TIPX - r, TIPY - r, TIPX + r, TIPY + r)
            else:
                cv.coords(tag, 0, 0, 0, 0)
        p = (now - c['rripple']) / .45
        r = 3 + 14 * p
        cv.coords('rripple', *((TIPX - r, TIPY - r, TIPX + r, TIPY + r) if 0 <= p < 1 else (0, 0, 0, 0)))

        # dragging: little up/down chevrons that bob, like grabbing a knob
        if c['drag']:
            b = 2 * math.sin(now * 14)
            cx = TIPX + 20
            cv.coords('chev', cx - 4, TIPY - 4 - b, cx + 4, TIPY - 4 - b, cx, TIPY - 10 - b)
            cv.coords('chev2', cx - 4, TIPY + 8 + b, cx + 4, TIPY + 8 + b, cx, TIPY + 14 + b)
        else:
            cv.coords('chev', 0, 0, 0, 0, 0, 0)
            cv.coords('chev2', 0, 0, 0, 0, 0, 0)

        # arrow: squishes while pressed, goes grey when idle
        s = 0.82 if c['down'] else 1.0
        if c['edge'] in ('left', 'right'):  # they're earlier/later in the song than I'm looking
            d = -1 if c['edge'] == 'left' else 1
            b = 2 * math.sin(now * 5)
            cv.coords('edge', TIPX - 6 * d + b * d, TIPY - 10, TIPX - 6 * d + b * d, TIPY + 10, TIPX + 8 * d + b * d, TIPY)
            cv.coords('arrow', *[0] * len(ARROW))
        elif c['edge']:  # their track is above/below what I can see: a fat arrow on the edge pointing at it
            d = -1 if c['edge'] == 'up' else 1
            b = 2 * math.sin(now * 5)
            cv.coords('edge', TIPX - 10, TIPY - 6 * d + b * d, TIPX + 10, TIPY - 6 * d + b * d, TIPX, TIPY + 8 * d + b * d)
            cv.coords('arrow', *[0] * len(ARROW))
        else:
            cv.coords('edge', 0, 0, 0, 0, 0, 0)
            cv.coords('arrow', *[v * s + (TIPX if i % 2 == 0 else TIPY) for i, v in enumerate(ARROW)])
        cv.itemconfig('arrow', fill=DIM if idle else (c['color'] if c['down'] else FG))

        # name label hangs off a leader line and lags behind on a spring
        tx, ty = sx + 26, sy + 28
        if c['lx'] is None:
            c['lx'], c['ly'] = tx, ty
        k = 1 - math.exp(-dt * 9)
        c['lx'] += (tx - c['lx']) * k
        c['ly'] += (ty - c['ly']) * k
        lx = min(max(c['lx'] - ox, 4), CW - 260)
        ly = min(max(c['ly'] - oy, 4), CH - 70)
        cv.coords('lead', TIPX + 7, TIPY + 12, lx, ly + 8)
        where = {'up': '  ↑ ABOVE', 'down': '  ↓ BELOW', 'left': '  ← EARLIER', 'right': '  LATER →'}.get(c['edge'], '')
        cv.itemconfig('tag', text=name.upper() + (where or ('  IDLE' if idle else ('  DRAG' if c['drag'] else ''))))
        cv.coords('tag', lx + 5, ly + 2)
        x1, y1, x2, y2 = cv.bbox('tag') or (0, 0, 0, 0)
        cv.coords('tagbg', lx, ly, x2 + 5, y2 + 2)
        cv.itemconfig('tagbg', fill=DIM if idle else c['color'])
        sel = c['sel'] if len(c['sel']) < 54 else c['sel'][:52] + '…'
        cv.itemconfig('sub', text=sel.upper())
        cv.coords('sub', lx + 5, y2 + 6)
        if sel:
            a1, b1, a2, b2 = cv.bbox('sub') or (0, 0, 0, y2)
            cv.coords('subbg', lx, b1 - 2, a2 + 5, b2 + 2)
        else:
            cv.coords('subbg', 0, 0, 0, 0)
            b2 = y2
        if c['value'] and now - c['value_t'] < 2.5:  # what they just changed
            cv.itemconfig('val', text=c['value'].upper())
            cv.coords('val', lx + 5, b2 + 6)
            a1, b1, a2, b3 = cv.bbox('val') or (0, 0, 0, 0)
            cv.coords('valbg', lx, b1 - 2, a2 + 5, b3 + 2)
        else:
            cv.itemconfig('val', text='')
            cv.coords('valbg', 0, 0, 0, 0)


if __name__ == '__main__':
    import atexit
    root = tk.Tk()
    a = App(root)
    atexit.register(lambda: a.tunnel and a.tunnel.terminate())
    root.mainloop()
